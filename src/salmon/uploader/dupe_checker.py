import asyncio
import html
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any
from urllib import parse

import anyio
import asyncclick as click
import humanfriendly

from salmon import cfg, interaction
from salmon.common import RE_FEAT, make_searchstrs, normalize_accents, re_strip
from salmon.common.strings import (
    artist_keys,
    classical_artist_matches,
    comparable,
    composer_title_forms,
    numeric_id,
    split_type_marker,
)
from salmon.errors import AbortAndDeleteFolder, RequestError, SkipTracker, UploadOnlyMissing
from salmon.trackers.base import TagRules, hold_request_messages, tag_rules
from salmon.uploader.given_files import with_our_files_settled
from salmon.uploader.log_dupe_check import RipLogCheck, held_ids, rip_log_answer
from salmon.uploader.rate_places import Place, our_place, rate_note, read_place, shown_rate
from salmon.uploader.shown_group import ShownGroup, note_shown, shown_group
from salmon.uploader.upload import generate_catno

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi


LOG_DUPE_WORD_OVERLAP_THRESHOLD = 0.5
NO_DUPE_SEARCH = "No dupe search is possible for this title: check the tracker yourself."


def can_check_site_log(gazelle_site: "BaseGazelleApi") -> bool:
    """Whether the site log can be read for recent uploads, saying why not when it cannot.

    log.php is a site page, not an API endpoint, so an API key does not open it. Without a
    session cookie every request to it is bounced to login.php (#432).

    Args:
        gazelle_site: The tracker API instance.

    Returns:
        True if a session cookie is configured.
    """
    if gazelle_site.has_session_cookie:
        return True
    click.secho(
        f"Skipping the {gazelle_site.site_string} log check for recent uploads: it needs a session cookie "
        f"(tracker.{gazelle_site.site_code.lower()}.session), and none is set.",
        fg="yellow",
    )
    return False


async def dupe_check_recent_torrents(
    gazelle_site: "BaseGazelleApi", searchstrs: list[str], our_title: str | None = None
) -> list[tuple]:
    """Check site log for recent uploads similar to ours.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings to match against.
        our_title: Our release's title, used to require actual title overlap on top of the
            search string comparison (see _recent_upload_matches). None skips that extra check,
            for callers that cannot supply a title.

    Returns:
        List of matching upload tuples (id, artist, title).
    """
    recent_uploads = await gazelle_site.get_uploads_from_log()
    # Each upload in this list is best guess at (id,artist,title) from log
    our_title_words = _title_words(our_title) if our_title is not None else None
    hits = []
    seen = []
    for upload in recent_uploads:
        # We don't care about different torrents from the same release.
        torrent_str = upload[1] + upload[2]
        if torrent_str in seen:
            continue
        seen.append(torrent_str)
        artist = upload[1]
        title = upload[2]
        artist = [[artist, "main"]]
        possible_comparisons = generate_dupe_check_searchstrs(artist, title)
        if _recent_upload_matches(
            searchstrs, possible_comparisons, cfg.upload.log_dupe_tolerance, our_title_words, _title_words(title)
        ):
            hits.append(upload)
    return hits


def _title_words(title: str | None) -> set[str]:
    """Normalized words of a title, cleaned up as make_searchstrs cleans the album, but for the release type.

    Two releases can share every artist word and still be unrelated if their titles have nothing
    in common: comparing the full search strings alone lets a shared multi-word artist outweigh a
    completely different one-word title, since SequenceMatcher and the word-overlap ratio both
    look at artist and title text together. Comparing title words on their own closes that gap.

    Args:
        title: A release title, our own or a logged upload's.

    Returns:
        The set of normalized words in the title, empty if there is no title.
    """
    album = split_type_marker(_sanitize_album_for_dupe_check(title)).title
    # And a bare type wherever it follows a space, so it is seldom the one word two different titles share. These words
    # are only compared, never searched.
    album = re.sub(r" ?(- )? (EP|Single)\b", "", album)
    album = re.sub(r"\(?[Ff]eat(\.|uring)? [^\)]+\)?", "", album)
    normalized = re_strip(album, filter_nonscrape=False)
    accented = normalize_accents(normalized)
    # Split on punctuation too: "Rock'n'Roll" and "Rock 'n' Roll", "Lovin'" and "Lovin’" share their words.
    return {comparable(word) for word in re.split(r"\W+", accented)} - {""} if isinstance(accented, str) else set()


def _recent_upload_matches(
    searchstrs: list[str],
    possible_comparisons: list[str],
    tolerance: float,
    our_title_words: set[str] | None = None,
    candidate_title_words: set[str] | None = None,
) -> bool:
    """Return True when a logged upload is genuinely similar enough to be a likely dupe.

    Comparing against only the first search string, and on SequenceMatcher's ratio alone,
    overweights a shared artist prefix between two otherwise unrelated releases (#509). Every
    generated search string is checked, and a high ratio is also required to share enough words
    with the candidate to suggest actual title overlap, not just a shared artist.

    A shared artist can still carry a high ratio and word-overlap fraction on its own when the
    artist has more words than the title (#518): "A B C song" vs "A B C other" shares 3 of 4
    words. Requiring the titles themselves to share at least one word, checked separately from the
    artist, closes that gap while still matching same-title collab releases.

    Args:
        searchstrs: Search strings generated for our release.
        possible_comparisons: Search strings generated for the logged upload.
        tolerance: The configured similarity tolerance (cfg.upload.log_dupe_tolerance).
        our_title_words: Normalized words of our release's title, or None to skip the title check.
        candidate_title_words: Normalized words of the logged upload's title.

    Returns:
        True if any pair of strings is similar enough, shares enough words, and (when title words
        are given) shares at least one title word.
    """
    if our_title_words and candidate_title_words and not (our_title_words & candidate_title_words):
        return False
    for searchstr in searchstrs:
        for comparison_string in possible_comparisons:
            ratio = SequenceMatcher(None, searchstr, comparison_string).ratio()
            if ratio <= tolerance:
                continue
            if _word_overlap_ratio(searchstr, comparison_string) < LOG_DUPE_WORD_OVERLAP_THRESHOLD:
                continue
            return True
    return False


def _word_overlap_ratio(left: str, right: str) -> float:
    """Fraction of words shared between two normalized search strings, relative to the larger side.

    Args:
        left: A normalized search string.
        right: Another normalized search string.

    Returns:
        The overlap ratio, 0.0 if either side has no words.
    """
    left_words = set(left.split())
    right_words = set(right.split())
    if not left_words or not right_words:
        return 0.0
    return len(left_words & right_words) / max(len(left_words), len(right_words))


def print_recent_upload_results(gazelle_site: "BaseGazelleApi", recent_uploads: list[tuple], searchstr: str) -> None:
    """Prints any recent uploads.
    Currently hard limited to 5.
    Realistically we are probably only interested in 1.
    These results can't be used for group selection because the log doesn't give us a group id"""
    if recent_uploads:
        click.secho(
            f"\nFound similar recent uploads in the {gazelle_site.site_string} log: ",
            fg="red",
            nl=False,
        )
        click.secho(f" (searchstrs: {searchstr})", bold=True)
        for u in recent_uploads[:5]:
            click.secho(
                f"{u[1]} - {u[2]} | {gazelle_site.base_url}/torrents.php?torrentid={u[0]}",
                fg="cyan",
            )


def _group_actions(offer_deletion: bool, offer_skip: bool) -> list[interaction.Option]:
    """New group, Skip this tracker, Abort and Delete music folder, as the group questions offer them."""
    return [
        interaction.Option("n", "New group", action=True, empty=True),
        *((interaction.Option("s", "Skip this tracker", action=True),) if offer_skip else ()),
        interaction.Option("a", "Abort", action=True),
        *((interaction.Option("d", "Delete music folder", action=True, danger=True),) if offer_deletion else ()),
    ]


def _search_result_options(gazelle_site: "BaseGazelleApi", results: list[dict]) -> list[interaction.Option]:
    """Every search result as a card for salmon web, numbered as print_search_results numbers them.

    The CLI reads each of these numbers as its row, printed or not, so each is listed: a row that cannot be described
    (print_search_results skips it) shows its number, and its link when it has a group ID.
    """
    group = f"Search results on {gazelle_site.site_string}"
    described = []
    for number, r in enumerate(results, 1):
        try:
            link: str | None = f"{gazelle_site.base_url}/torrents.php?id={r['groupId']}"
        except (KeyError, TypeError):
            link = None
        try:
            label = html.unescape(f"{r['artist']} - {r['groupName']}")
            fields = (
                ("Year", html.unescape(str(r["groupYear"]))),
                ("Release type", html.unescape(str(r["releaseType"]))),
                ("Tags", html.unescape(", ".join(r["tags"]))),
            )
            card: interaction.Card | None = interaction.Card(fields, link=link)
        except (KeyError, TypeError):
            label, card = f"Result {number}", interaction.Card(link=link) if link else None
        described.append(interaction.Option(str(number), label, group=group, card=card))
    return described


def _recent_upload_options(gazelle_site: "BaseGazelleApi", recent_uploads: list[tuple]) -> list[interaction.Option]:
    """Every recent upload as a card for salmon web: the first five are printed, the CLI reads any of them as its row.

    The rows past the fifth show their number and link only, so a typed number is never read as one of them.
    """
    group = f"Recent uploads on {gazelle_site.site_string}"
    return [
        interaction.Option(
            str(number),
            html.unescape(f"{u[1]} - {u[2]}") if number <= 5 else f"Recent upload {number}",
            group=group,
            card=interaction.Card(
                link=f"{gazelle_site.base_url}/torrents.php?torrentid={u[0]}",
                note="Not an exact group match" if number <= 5 else None,
            ),
        )
        for number, u in enumerate(recent_uploads, 1)
    ]


async def _group_id_of_url(gazelle_site: "BaseGazelleApi", url: str) -> int | None:
    """The group a pasted torrents.php URL names: its id, or with no id, its torrentid's group, asked of the tracker.

    None, having said why, if it names none. An ID of 0 names none: a group ID of 0 would read as a new group.
    """
    query = parse.parse_qs(parse.urlparse(url).query)
    if "torrentid" in query and "id" not in query:
        torrent_id = numeric_id(query["torrentid"][0].strip())
        if torrent_id and (group_id := await gazelle_site.torrent_group_id(torrent_id)):
            return group_id
        click.echo("Could not get group ID from torrent ID.")
        return None
    if group_id := numeric_id(query.get("id", [""])[0].strip()):
        return group_id
    click.echo("Could not find group ID in URL.")
    return None


async def _prompt_for_recent_upload_results(
    gazelle_site: "BaseGazelleApi",
    recent_uploads: list[tuple],
    searchstr: str,
    offer_deletion: bool,
    offer_skip: bool = False,
) -> int | None:
    """Print recent uploads and prompt user to choose a group ID.

    Args:
        gazelle_site: The tracker API instance.
        recent_uploads: List of recent upload tuples.
        searchstr: Search string used.
        offer_deletion: Whether to offer folder deletion option.
        offer_skip: Whether to offer skipping this tracker, which raises SkipTracker.

    Returns:
        Group ID or None for new group.
    """
    shown = recent_uploads[:5]
    # First, print the recent uploads if any
    if shown:
        click.secho(
            f"\nFound similar recent uploads in the {gazelle_site.site_string} log: ",
            fg="red",
            nl=False,
        )
        click.secho(f" (searchstrs: {searchstr})", bold=True)
        for u_index, u in enumerate(shown):
            click.echo(f" {u_index + 1:02d} >> ", nl=False)  # torrent_id
            click.secho(f"{u[1]} - {u[2]} ", fg="cyan", nl=False)  # artist - title
            click.echo(f"| {gazelle_site.base_url}/torrents.php?torrentid={u[0]}")

    # Now prompt for user action
    while True:
        prompt_header = (
            "\nThese are similar recent uploads from the site log, not exact group matches.\n"
            "Pick one only if it is actually the same group.\n"
            if shown
            else "\nWould you like to upload to an existing group?\n"
        )
        prompt_text = (
            prompt_header + f"{'Pick from recent uploads found, p' if shown else 'P'}aste a URL"
            f" or [N]ew group / {'[s]kip this tracker / ' if offer_skip else ''}[a]bort "
            f"{'/ [d]elete music folder ' if offer_deletion else ''}"
        )

        group_id = await interaction.prompt(
            click.style(prompt_text, fg="magenta"),
            default="",
            options=interaction.Options(
                (*_recent_upload_options(gazelle_site, recent_uploads), *_group_actions(offer_deletion, offer_skip)),
                free_text=interaction.FreeText("Group URL or ID", ids=True),
            ),
        )

        # Handle numeric input (selecting from recent uploads or direct group ID)
        group_id_num = numeric_id(group_id.strip())
        if group_id_num is not None:
            if group_id_num == 0:
                if not shown:
                    continue  # No group has the ID 0, and there is no first choice to give.
                group_id_num = 1  # If the user types 0 give them the first choice.

            # If user picks from recent uploads list
            if recent_uploads and 1 <= group_id_num <= len(recent_uploads):
                torrent_id = recent_uploads[group_id_num - 1][0]
                # Need to convert torrent ID to group ID
                try:
                    result_group_id = await gazelle_site.torrent_group_id(torrent_id)
                    if result_group_id is not None:
                        return result_group_id
                    click.echo("Could not get group ID from torrent ID.")
                    continue
                except Exception:
                    click.echo("Could not get group ID from torrent ID.")
                    continue
            else:
                # Direct group ID input
                click.echo(f"Interpreting {group_id_num} as a group ID")
                return group_id_num

        # Handle URL input
        elif group_id.strip().lower().startswith(gazelle_site.base_url + "/torrents.php"):
            url_group_id = await _group_id_of_url(gazelle_site, group_id)
            if url_group_id is not None:
                return url_group_id

        # Handle action commands
        elif group_id.lower().startswith("a"):
            raise click.Abort
        elif group_id.lower().startswith("s") and offer_skip:
            raise SkipTracker
        elif group_id.lower() == "d" and offer_deletion:
            raise AbortAndDeleteFolder(ask_again=True)
        elif group_id.lower().startswith("n") or not group_id.strip():
            click.echo("Uploading to a new torrent group.")
            return None


async def fetch_existing_group_candidates(
    gazelle_site: "BaseGazelleApi",
    searchstrs: list[str],
    our_title: str | None = None,
) -> tuple[list[dict], list[tuple] | None]:
    """Search the tracker for an existing group, without printing or prompting anything.

    This is the part of check_existing_group that talks to the tracker, so it can run in the
    background: see fetch_existing_group_candidates_in_background.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings for dupe checking.
        our_title: Our release's title, passed through to dupe_check_recent_torrents.

    Returns:
        Tuple of (search results, recent uploads from the site log, or None if it was not read).
    """
    results = await get_search_results(gazelle_site, searchstrs)
    recent_uploads = None
    # The test resolve_existing_group makes, with has_session_cookie for can_check_site_log: the notice
    # that one prints when the log cannot be read is for resolve_existing_group to show.
    if searchstrs and not results and cfg.upload.requests.check_recent_uploads and gazelle_site.has_session_cookie:
        recent_uploads = await dupe_check_recent_torrents(gazelle_site, searchstrs, our_title)
    return results, recent_uploads


async def resolve_existing_group(
    gazelle_site: "BaseGazelleApi",
    searchstrs: list[str],
    results: list[dict],
    recent_uploads: list[tuple] | None,
    offer_deletion: bool = True,
    release: dict[str, Any] | None = None,
    offer_skip: bool = False,
    *,
    offer_missing: bool = False,
    rip_logs: RipLogCheck | None = None,
) -> int | None:
    """Show the candidates fetch_existing_group_candidates found, and prompt the user for a group.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings for dupe checking.
        results: Search results from fetch_existing_group_candidates.
        recent_uploads: Recent uploads from fetch_existing_group_candidates, or None.
        offer_deletion: Whether to offer folder deletion option.
        release: Our release (artists, title, year, source, format, encoding, edition), for the answers
            the prompts offer: the one result it matches, and abort when the group already holds it.
        offer_skip: Whether the prompts offer skipping this tracker, which raises SkipTracker: once a torrent
            is up, so that a tracker which already has the release can be passed over without aborting the run.
        offer_missing: Whether the group question offers uploading only the formats the edition is missing, which
            raises UploadOnlyMissing (see _confirm_group_id).
        rip_logs: The run's rip log comparison, shown at the group question (see _confirm_group_id).

    Returns:
        Group ID or None for new group.
    """
    if not searchstrs:
        # The title gave no search string (#931): nothing was searched, and nothing is shown as found.
        click.secho(f"\n{NO_DUPE_SEARCH}", fg="yellow", bold=True)
        group_id = await _prompt_for_group_id(gazelle_site, [], offer_deletion, offer_skip=offer_skip)
    elif not results and cfg.upload.requests.check_recent_uploads and can_check_site_log(gazelle_site):
        if recent_uploads == [] and not cfg.upload.requests.confirm_new_group:
            # The search ran and found nothing, and so did the log (None would be a log not read).
            click.echo(f"No group found on {gazelle_site.site_code}: new group")
            return None
        group_id = await _prompt_for_recent_upload_results(
            gazelle_site, recent_uploads or [], " / ".join(searchstrs), offer_deletion, offer_skip
        )
    else:
        print_search_results(gazelle_site, results, " / ".join(searchstrs))
        group_id = await _prompt_for_group_id(
            gazelle_site, results, offer_deletion, default=suggest_group(results, release), offer_skip=offer_skip
        )
    if group_id:
        confirmation = await _confirm_group_id(
            gazelle_site,
            group_id,
            results,
            offer_deletion,
            release,
            offer_skip,
            offer_missing=offer_missing,
            rip_logs=rip_logs,
        )
        if confirmation is True:
            return group_id
        return None
    return group_id


async def check_existing_group(
    gazelle_site: "BaseGazelleApi",
    searchstrs: list[str],
    offer_deletion: bool = True,
    our_title: str | None = None,
    release: dict[str, Any] | None = None,
    offer_skip: bool = False,
    *,
    offer_missing: bool = False,
    rip_logs: RipLogCheck | None = None,
) -> int | None:
    """Check for existing group and prompt user for selection.

    fetch_existing_group_candidates, then resolve_existing_group.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings for dupe checking.
        offer_deletion: Whether to offer folder deletion option.
        our_title: Our release's title, passed through to fetch_existing_group_candidates.
        release: Our release, passed through to resolve_existing_group.
        offer_skip: Whether to offer skipping this tracker, passed through to resolve_existing_group.
        offer_missing: Passed through to resolve_existing_group.
        rip_logs: Passed through to resolve_existing_group.

    Returns:
        Group ID or None for new group.
    """
    results, recent_uploads = await fetch_existing_group_candidates(gazelle_site, searchstrs, our_title)
    return await resolve_existing_group(
        gazelle_site,
        searchstrs,
        results,
        recent_uploads,
        offer_deletion,
        release,
        offer_skip,
        offer_missing=offer_missing,
        rip_logs=rip_logs,
    )


class GroupCandidatesFetch:
    """fetch_existing_group_candidates, running in the background: see fetch_existing_group_candidates_in_background."""

    def __init__(self, gazelle_site: "BaseGazelleApi", searchstrs: list[str], our_title: str | None = None) -> None:
        self._gazelle_site = gazelle_site
        self._searchstrs = searchstrs
        self._our_title = our_title
        self._done = anyio.Event()
        self._candidates: tuple[list[dict], list[tuple] | None] | None = None
        self._error: Exception | None = None
        self._messages: list[tuple[str, dict[str, Any]]] = []

    async def _run(self) -> None:
        with hold_request_messages() as messages:
            self._messages = messages
            try:
                self._candidates = await fetch_existing_group_candidates(
                    self._gazelle_site, self._searchstrs, self._our_title
                )
            except Exception as e:
                # Kept for result() to raise: raised here, it would cancel whatever the user is doing.
                self._error = e
        self._done.set()

    async def result(self) -> tuple[list[dict], list[tuple] | None]:
        """Wait for the fetch, print what it held back, then return what it found or raise its error.

        Returns:
            As fetch_existing_group_candidates.
        """
        await self._done.wait()
        for message, styles in self._messages:
            click.secho(message, **styles)
        self._messages = []
        if self._error is not None:
            raise self._error
        assert self._candidates is not None
        return self._candidates


@asynccontextmanager
async def fetch_existing_group_candidates_in_background(
    gazelle_site: "BaseGazelleApi",
    searchstrs: list[str],
    our_title: str | None = None,
) -> AsyncIterator[GroupCandidatesFetch | None]:
    """Run fetch_existing_group_candidates in the background while the block runs.

    The fetch only reads from the tracker, through the site's own client, so it shares the rate
    limiter and connections of every other request. What its requests print is held back until the
    block calls result(), so none of it lands in the middle of a prompt the block is showing.

    Leaving the block, whichever way, cancels the fetch if it is still running: it never outlives
    the block, and an error it had is dropped with it if result() was never called.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings for dupe checking. If empty, nothing is fetched.
        our_title: Our release's title, passed through to fetch_existing_group_candidates.

    Yields:
        The running fetch, or None if there are no search strings.
    """
    if not searchstrs:
        yield None
        return
    fetch = GroupCandidatesFetch(gazelle_site, searchstrs, our_title)
    raised: BaseException | None = None
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(fetch._run)
            try:
                yield fetch
            finally:
                tg.cancel_scope.cancel()
    except BaseExceptionGroup as group:
        # The fetch keeps its own error for result(), so the group only holds what the block raised.
        # Raise that as it is, as the block would have without a task group around it.
        if len(group.exceptions) != 1:
            raise
        raised = group.exceptions[0]
    if raised is not None:
        raise raised


async def get_search_results(gazelle_site: "BaseGazelleApi", searchstrs: list[str]) -> list[dict]:
    """Search for existing releases on tracker.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings to query.

    Returns:
        List of matching release dicts.
    """
    results: list[dict] = []
    tasks = [gazelle_site.api_call("browse", {"searchstr": searchstr}) for searchstr in searchstrs]
    for releases in await asyncio.gather(*tasks):
        for release in releases["results"]:
            if release not in results:
                results.append(release)
    return results


def generate_dupe_check_searchstrs(artists, album, catno=None):
    searchstrs = []
    album = _sanitize_album_for_dupe_check(album)
    searchstrs += make_searchstrs(artists, album, normalize=True)
    if album is not None and re.search(r"vol[^u]", album.lower()):
        extra_alb_search = re.sub(r"vol[^ ]+", "volume", album, flags=re.IGNORECASE)
        searchstrs += make_searchstrs(artists, extra_alb_search, normalize=True)
    if album is not None and "untitled" in album.lower():  # Filthy catno untitled rlses
        searchstrs += make_searchstrs(artists, catno or "", normalize=True)
    if album is not None and "/" in album:  # Filthy singles
        searchstrs += make_searchstrs(artists, album.split("/")[0], normalize=True)
    elif catno and album is not None and catno.lower() in album.lower():
        searchstrs += make_searchstrs(artists, "untitled", normalize=True)
    # A string with no words, say the catalogue number search with no number, would cover every other one (#931).
    return filter_unnecessary_searchstrs([s for s in searchstrs if s.split()])


def _sanitize_album_for_dupe_check(album):
    if not album:  # Handle None or empty string
        return ""
    album = RE_FEAT.sub("", album)
    album = re.sub(
        r"[\(\[][^\)\]]*\b(Edition|Version|Deluxe|Original|Reissue|Remaster|Vol|Mix|Edit)"
        r"[^\)\]]*[\)\]]",
        "",
        album,
        flags=re.IGNORECASE,
    )
    album = re.sub(r"[\(\[][^\)\]]*Remixes[^\)\]]*[\)\]]", "remixes", album, flags=re.IGNORECASE)
    album = re.sub(r"[\(\[][^\)\]]*Remix[^\)\]]*[\)\]]", "remix", album, flags=re.IGNORECASE)
    return album


def filter_unnecessary_searchstrs(searchstrs):
    past_strs = []
    new_strs = []
    for stri in sorted(searchstrs, key=len):
        word_set = set(stri.split())
        for prev_word_set in past_strs:
            if all(p in word_set for p in prev_word_set):
                break
        else:
            new_strs.append(stri)
            past_strs.append(word_set)
    return new_strs


def print_search_results(gazelle_site: "BaseGazelleApi", results: list[dict], searchstr: str) -> None:
    """Print all the site search results."""
    if not results:
        click.secho(
            f"\nNo groups found on {gazelle_site.site_string} matching this release.",
            fg="green",
            nl=False,
        )
    else:
        click.secho(
            f"\nResults matching this release were found on {gazelle_site.site_string}: ",
            fg="red",
            nl=False,
        )
        click.secho(f" (searchstrs: {searchstr})", bold=True)
        for r_index, r in enumerate(results):
            # Every field read first: a malformed result keeps its number, which the prompt reads, on one line.
            try:
                group_id, artist, name = r["groupId"], r["artist"], r["groupName"]
                year, release_type, tags = r["groupYear"], r["releaseType"], ", ".join(r["tags"])
            except (KeyError, TypeError):
                group_id = numeric_id(r.get("groupId")) if isinstance(r, dict) else None
                link = f" | {gazelle_site.base_url}/torrents.php?id={group_id}" if group_id is not None else ""
                click.secho(f" {r_index + 1:02d} >> This result could not be read{link}", fg="yellow")
                continue
            url = f"{gazelle_site.base_url}/torrents.php?id={group_id}"
            # User doesn't get to pick a zero index
            click.echo(f" {r_index + 1:02d} >> {group_id} | ", nl=False)
            click.secho(f"{artist} - {name} ", fg="cyan", nl=False)
            click.secho(f"({year}) [{release_type}] ", fg="yellow", nl=False)
            click.echo(f"[Tags: {tags}] | {url}")


def suggest_group(results: list[dict], release: dict[str, Any] | None) -> str:
    """The group prompt's default: the number of the one search result with our artist, title and year.

    No result, or several, leaves the default empty (a new group). Names are compared loosely (case,
    accents and punctuation aside); the year must be the same on both sides, and present. A group is keyed on the
    original year, so our group year is compared when we have one, and our (edition) year otherwise.

    A classical group is credited "<composers> performed by <performers> under <conductors>" and its name may
    start with a composer ("Haydn: "): the prefix is dropped from either title when it names one of our
    composers, and the credit matches when its composer and its performers part name ours.

    Args:
        results: The tracker's search results, in the order printed.
        release: Our release, with its artists, title, and group year or year.

    Returns:
        The result's number as printed (1-based), or "" for none.
    """
    if not results or not release:
        return ""
    pairs = list(release.get("artists") or [])
    composers = [name for name, role in pairs if role == "composer"]
    performers = [name for name, role in pairs if role == "main"]
    # A type set apart ("Album - EP") is no part of either title; a bare one may be.
    titles = composer_title_forms(split_type_marker(release.get("title"), bare=False).title, composers)
    artists = artist_keys(pairs)
    year = str(release.get("group_year") or release.get("year") or "").strip()
    if not titles or not artists or not year:
        return ""
    matches = [
        str(number)
        for number, result in enumerate(results, 1)
        if result.get("groupId") is not None
        and titles & composer_title_forms(split_type_marker(result.get("groupName"), bare=False).title, composers)
        and (
            comparable(html.unescape(str(result.get("artist") or ""))) in artists
            or classical_artist_matches(result.get("artist"), composers, performers)
        )
        and str(result.get("groupYear") or "").strip() == year
    ]
    return matches[0] if len(matches) == 1 else ""


async def _prompt_for_group_id(
    gazelle_site: "BaseGazelleApi",
    results: list[dict],
    offer_deletion: bool,
    default: str = "",
    offer_skip: bool = False,
) -> int | None:
    """Prompt user to choose a group ID.

    Args:
        gazelle_site: The tracker API instance.
        results: Search results to choose from.
        offer_deletion: Whether to offer folder deletion option.
        default: The answer an empty reply gives: a result's number, or "" for a new group.
        offer_skip: Whether to offer skipping this tracker, which raises SkipTracker.

    Returns:
        Group ID or None for new group.
    """
    while True:
        group_id = await interaction.prompt(
            click.style(
                "\nWould you like to upload to an existing group?\n"
                f"Paste a URL{', pick from groups found ' if results else ' '}"
                f"or [N]ew group / {'[s]kip this tracker / ' if offer_skip else ''}[a]bort "
                f"{'/ [d]elete music folder ' if offer_deletion else ''}",
                fg="magenta",
            ),
            default=default,
            options=interaction.Options(
                (*_search_result_options(gazelle_site, results), *_group_actions(offer_deletion, offer_skip)),
                free_text=interaction.FreeText("Group URL or ID", ids=True),
            ),
        )
        raw_input = numeric_id(group_id.strip())
        if raw_input is not None:
            if raw_input == 0 and not results:
                continue  # No group has the ID 0, and there is no first result to give.
            list_index = max(0, raw_input - 1)  # 1-based → 0-based, clamp to 0
            if list_index < len(results):
                group_number = numeric_id(results[list_index].get("groupId"))
                if group_number is None:
                    click.secho(
                        f"Result {list_index + 1} has no group ID: pick another, or paste a group URL.", fg="red"
                    )
                    continue
                return group_number
            else:
                click.echo(f"Interpreting {raw_input} as a group Id")
                return raw_input

        elif group_id.strip().lower().startswith(gazelle_site.base_url + "/torrents.php"):
            url_group_id = await _group_id_of_url(gazelle_site, group_id)
            if url_group_id is not None:
                return url_group_id
        elif group_id.lower().startswith("a"):
            raise click.Abort
        elif group_id.lower().startswith("s") and offer_skip:
            raise SkipTracker
        elif group_id.lower() == "d" and offer_deletion:
            raise AbortAndDeleteFolder(ask_again=True)
        elif group_id.lower().startswith("n") or not group_id.strip():
            click.echo("Uploading to a new torrent group.")
            return None


def _group_as_result(group: dict) -> dict:
    """A group as the torrentgroup API returns it, with the fields of a search result that print_torrents reads."""
    info = group["group"]
    artist = "".join(a["name"] + " " for a in info["musicInfo"]["artists"])
    return {**group, "groupName": info["name"], "artist": artist, "groupId": info["id"], "groupYear": info["year"]}


async def recheck_edition(
    gazelle_site: "BaseGazelleApi",
    group_id: int,
    release: dict[str, Any],
    weighed_against: dict[str, Any] | None,
    *,
    only_missing: bool = False,
    rip_logs: RipLogCheck | None = None,
) -> tuple[int | None, dict | None]:
    """Weigh a group picked or given before the review against the reviewed edition.

    Fetched once. Only a reviewed-edition torrent the pick did not name for weighed_against asks again (abort default).

    Args:
        gazelle_site: The tracker API instance.
        group_id: The group picked before the review, or given with --group-id.
        release: The reviewed release.
        weighed_against: The release the group was picked for, as it was then; None for a group given with
            --group-id, which nothing weighed.
        only_missing: Whether the user chose, when the group was picked, to upload only the formats its edition is
            missing. That choice stands unless the question is asked again, which offers it too.
        rip_logs: The run's rip log comparison. A group no question showed yet (one given with --group-id) is
            compared here; a no to "Upload anyway?" asks the group question, with abort its default.

    Returns:
        The group to upload to (None: a new group), and that group as fetched ({} if the fetch failed: do not refetch).

    Raises:
        click.Abort: If the user aborts.
        AbortAndDeleteFolder: If the user chooses to delete the music folder.
        UploadOnlyMissing: The user chose, now or when the group was picked, to upload only what the edition is
            missing; it carries the group as fetched here.
        RequestError: The fetch failed, and the user went on because a torrent's edition title put it at another
            sample rate than ours, which only the group read in full can bear out: as a failed search after the review.
    """
    rules = tag_rules(gazelle_site)
    shown = shown_group(gazelle_site, group_id)
    try:
        group = _group_as_result(await gazelle_site.torrentgroup(group_id))
    except RequestError as err:
        # With only_missing, the group was read in full for that answer, and its rates are read there.
        if not only_missing and beside_ours(shown.row, release, rules):
            raise
        click.secho(
            f"\nCould not re-check group {group_id} on {gazelle_site.site_string} against the reviewed edition "
            f"({err}): check it holds no torrent like this one, and that the upload is not filed as a second "
            "edition.",
            fg="red",
            bold=True,
        )
        return group_id, {}
    group = with_our_files_settled(group, release, rules)
    held = held_in_group(group, release, rules=rules)
    if our_place(release, rules) is None:
        weighed = [torrent.get("id") for torrent in held_in_group(group, weighed_against, rules=rules)]
        all_named = all(torrent.get("id") in weighed for torrent in held)
    else:
        # A search row may say another rate of a torrent than the group does: only what the question named counts.
        all_named = shown.named_all(held)
    # The fetched group's own id, so the row is found and not fetched again.
    group_id_fetched = group["groupId"]
    if all_named:
        if only_missing:
            raise UploadOnlyMissing(group_id, group)
        flagged = held_ids(held)
        if not await rip_log_answer(
            rip_logs, gazelle_site, group_id_fetched, group, flagged=flagged, describe=describe_torrent, only_new=True
        ):
            return group_id, group
        # Just printed above it: the group question need not show it again.
        confirmed = await _confirm_group_id(
            gazelle_site, group_id_fetched, [group], release=release, offer_missing=True, abort_by_default=True
        )
        return (group_id, group) if confirmed else (None, None)
    click.secho(f"\nThe reviewed edition is already in group {group_id}:", fg="red", bold=True)
    confirmed = await _confirm_group_id(
        gazelle_site, group_id_fetched, [group], release=release, offer_missing=True, rip_logs=rip_logs
    )
    return (group_id, group) if confirmed else (None, None)


async def print_torrents(
    gazelle_site: "BaseGazelleApi",
    group_id: int,
    rset: dict | None = None,
    highlight_torrent_id: int | None = None,
) -> dict:
    """Print torrents in a torrent group.

    Args:
        gazelle_site: The tracker API instance.
        group_id: The group ID.
        rset: Optional pre-fetched group data.
        highlight_torrent_id: Torrent ID to highlight.

    Returns:
        The group data printed: rset, or what was fetched.
    """
    # If rset is not provided, fetch it from the API
    if rset is None:
        try:
            rset = _group_as_result(await gazelle_site.torrentgroup(group_id))
        except RequestError as err:
            # Never "does not exist": a redirect, an oversized answer or any failure raises RequestFailedError too.
            click.secho(f"Could not fetch group {group_id} from {gazelle_site.site_string}: {err}", fg="red")
            raise click.Abort from None

    # At this point rset is guaranteed to be non-None
    assert rset is not None

    click.secho(f"\nSelected ID: {rset['groupId']} ", nl=False)
    click.secho(f"| {rset['artist']} - {rset['groupName']} ", fg="cyan", nl=False)
    click.secho(f"({rset['groupYear']})", fg="yellow")
    click.secho("Torrents in this group:", fg="yellow", bold=True)
    # Pull group-level info once (optional fallback only)
    group_info = rset.get("group", {}) or {}

    for t in rset["torrents"]:
        color = "yellow" if highlight_torrent_id and t.get("id") == highlight_torrent_id else None
        click.secho(f"> {describe_torrent(t, group_info)}", fg=color)
    return rset


def describe_torrent(t: dict, group_info: dict) -> str:
    """Describe a torrent of a group in one line: edition, media, format and encoding.

    Args:
        t: The torrent, from a search result or a torrentgroup response.
        group_info: The group's own info, used for an original release's label and catalogue number.

    Returns:
        The description, e.g. "2020 / Label / CAT1 / WEB / FLAC / Lossless".
    """
    is_remaster = _is_remaster(t)

    group_label = (group_info.get("recordLabel") or "").strip()
    group_catno = (group_info.get("catalogueNumber") or "").strip()
    label = ((t.get("remasterRecordLabel") or "").strip() if is_remaster else "") or group_label
    catno = ((t.get("remasterCatalogueNumber") or "").strip() if is_remaster else "") or group_catno

    prefix_parts = []
    if is_remaster:
        if t.get("remasterYear"):
            prefix_parts.append(str(t["remasterYear"]))
        title = (t.get("remasterTitle") or "").strip()
        if title:
            prefix_parts.append(title)
    else:
        prefix_parts.append("OR")

    if label:
        prefix_parts.append(label)
    if catno:
        prefix_parts.append(catno)

    prefix = " / ".join(prefix_parts)
    if prefix:
        prefix += " / "

    return f"{prefix}{t['media']} / {t['format']} / {t['encoding']}"


def _is_remaster(torrent: dict) -> bool:
    """Robust across RED/OPS: `remastered` is not always sent, so any edition field counts."""
    return bool(torrent.get("remastered")) or any(
        (
            torrent.get("remasterYear"),
            (torrent.get("remasterTitle") or "").strip(),
            (torrent.get("remasterRecordLabel") or "").strip(),
            (torrent.get("remasterCatalogueNumber") or "").strip(),
        )
    )


def remaster_text(torrent: dict) -> tuple[str, str, str, str] | None:
    """A remaster's year, title, label and catalogue number as the site sent them; None for an original release."""
    if not _is_remaster(torrent):
        return None
    year, title, label, catno = (
        str(torrent.get(key) or "")
        for key in ("remasterYear", "remasterTitle", "remasterRecordLabel", "remasterCatalogueNumber")
    )
    return year, title, label, catno


def _edition_catno(torrent: dict, group: dict) -> str:
    """Catalogue number of the torrent's edition; only an original release falls back to the group's."""
    if _is_remaster(torrent):
        return (torrent.get("remasterCatalogueNumber") or "").strip()
    return ((group.get("group") or {}).get("catalogueNumber") or "").strip()


def filed_edition(torrent: dict, group: dict) -> tuple[str, str, str, str]:
    """A torrent's edition as the site files it: year, title, label and catalogue number, each comparable().

    An original release has no edition fields of its own and takes the group's year, label and catalogue number.
    """
    fields = remaster_text(torrent)
    if fields is None:
        info = group.get("group") or {}
        fields = (info.get("year"), "", info.get("recordLabel"), info.get("catalogueNumber"))
    # comparable(): "CAT-2" and "CAT2" name one release, however each was typed.
    year, title, label, catno = (comparable(str(field or "")) for field in fields)
    return year, title, label, catno


def matching_torrents(group: dict, release: dict) -> list[dict]:
    """Find the group's torrents in the release's edition with its media, format and encoding.

    The edition is the year and edition title. Either missing on either side still matches. The catalogue
    number is not compared: trackers and uploaders write it in different conventions (the label's number,
    a UPC, a store id), so the same release often carries a different one on each side.

    Args:
        group: The group, as the tracker's torrentgroup API returns it.
        release: The release metadata, with its source, format and encoding.

    Returns:
        The matching torrents, in the group's order.
    """
    wanted = (release.get("source"), release.get("format"), release.get("encoding"))
    if not all(wanted):
        return []
    year = str(release.get("year") or "")
    edition_title = comparable(release.get("edition_title"))
    matches = []
    for torrent in group.get("torrents") or []:
        if (torrent.get("media"), torrent.get("format"), torrent.get("encoding")) != wanted:
            continue
        edition_year = _held_edition_year(torrent, group)
        if year and edition_year and edition_year != year:
            continue
        held_title = comparable(torrent.get("remasterTitle"))
        if edition_title and held_title and held_title != edition_title:
            continue
        matches.append(torrent)
    return matches


def _held_edition_year(torrent: dict, group: dict) -> str:
    """The year of a torrent's edition, "" for none. Only an original release takes the group's year."""
    group_year = (group.get("group") or {}).get("year")
    return str((torrent.get("remasterYear") if _is_remaster(torrent) else group_year) or "")


def year_unsure(torrents: list[dict], group: dict, release: dict) -> bool:
    """Whether our release has no year while one of these matching torrents' editions has one.

    A release with no year matches an edition of any year, so such a match may be another edition.
    """
    return not release.get("year") and any(_held_edition_year(torrent, group) for torrent in torrents)


def _catno_note(torrent: dict, group: dict, release: dict) -> str:
    """Say when a matching torrent's catalogue number differs from ours, naming ours, or give ""."""
    ours = generate_catno(release)
    held = comparable(_edition_catno(torrent, group))
    if comparable(ours) and held and held != comparable(ours):
        return f" (catalogue number differs: ours {ours})"
    return ""


def shown_size(torrent: dict) -> str | None:
    """The torrent's size as shown to the user; None when the site gave none."""
    # Past 64 bits it is no file size, and format_size overflows on a big enough one.
    if (size := numeric_id(torrent.get("size"))) and size < 2**64:
        return humanfriendly.format_size(size, binary=True)
    return None


async def choose_source_flac(group: dict, release: dict, base_url: str, rules: TagRules | None = None) -> dict | None:
    """Choose the FLAC in the release's edition of an existing group that the transcodes are made from.

    With several matching FLACs, or a release with no year matching a FLAC of an edition with one, the user picks
    one; -yyy stops instead of guessing. Those known to be at another rate than ours, where rates are told apart, are
    only offered when there is no other: the transcodes are then filed beside it, and never cite it (same_rip).

    Args:
        group: The group, as the tracker's torrentgroup API returns it.
        release: The reviewed release metadata.
        base_url: The tracker's address, for the link to each FLAC.
        rules: The tracker's rules, for whether it tells 24-bit FLACs apart by sample rate.

    Returns:
        The chosen torrent, or None to stop.
    """
    group_id = (group.get("group") or {}).get("id")
    flacs = held_in_group(group, release, rules=rules) or matching_torrents(group, release)
    wanted = f"{release.get('source')} FLAC {release.get('encoding')}"
    if not flacs:
        click.secho(
            f"\nGroup {group_id} has no {wanted} in this release's edition (year, edition title) to transcode from.",
            fg="red",
            bold=True,
        )
        return None
    if len(flacs) == 1 and not year_unsure(flacs, group, release):
        return flacs[0]

    group_info = group.get("group") or {}
    options = []
    if year_unsure(flacs, group, release):
        # With no year of ours, a FLAC of any year matches: it may be another edition, so the user says which.
        click.secho(
            f"\nThis release has no year, so it matches group {group_id}'s {wanted} torrents of any year:",
            fg="yellow",
            bold=True,
        )
    else:
        click.secho(f"\nGroup {group_id} has several {wanted} torrents in this edition:", fg="yellow", bold=True)
    for i, t in enumerate(flacs, 1):
        described = describe_torrent(t, group_info)
        url = f"{base_url}/torrents.php?torrentid={t['id']}"
        fields = [("Torrent ID", str(t["id"]))]
        size_text = ""
        # Rips of one edition are described alike: the id, size and link tell them apart (#1298).
        if shown := shown_size(t):
            fields.append(("Size", shown))
            size_text = f" ({shown})"
        click.echo(f"{i:02d} >> {described}{size_text}: {url}")
        card = interaction.Card(tuple(fields), link=url)
        options.append(interaction.Option(str(i), html.unescape(described), card=card))
    if await interaction.assume_defaults():
        click.secho(
            "Not picking the FLAC the transcodes are made from with -yyy (upload.yes_all). Run without it to choose.",
            fg="red",
            bold=True,
        )
        return None
    while True:
        choice = await interaction.prompt(
            click.style(f"\nWhich one are these transcodes made from? [1-{len(flacs)}] or [a]bort", fg="magenta"),
            default="",
            options=interaction.Options((*options, interaction.Option("a", "Abort", action=True))),
        )
        choice = choice.strip().lower()
        if choice.startswith("a"):
            return None
        number = numeric_id(choice)
        if number is not None and 1 <= number <= len(flacs):
            return flacs[number - 1]
        click.secho(f"Enter a number from 1 to {len(flacs)}, or a to abort.", fg="red")


def held_in_group(rset: dict, release: dict[str, Any] | None, rules: TagRules | None = None) -> list[dict]:
    """The torrents of a printed group that already hold our release's edition, media, format and encoding.

    rset is a search result or a fetched group: a search result has the group's year as groupYear. With rules that tell
    24-bit FLACs apart by sample rate, and the release's rate (rate_places.at_rate), one known to be at a rate of the
    edition's other place does not hold it; one whose rate is not known does (#1300).
    """
    held = _of_our_format(rset, release)
    ours = our_place(release, rules) if release else None
    return held if ours is None else [torrent for torrent in held if read_place(torrent).place in (None, ours)]


def _of_our_format(rset: dict, release: dict[str, Any] | None) -> list[dict]:
    """The torrents of a printed group with our edition, media, format and encoding, whatever their sample rate."""
    if not release:
        return []
    group = rset if "group" in rset else {**rset, "group": {"year": rset.get("groupYear")}}
    return matching_torrents(group, release)


def beside_ours(rset: dict | None, release: dict[str, Any] | None, rules: TagRules) -> list[tuple[dict, Place]]:
    """The 24-bit FLACs of our edition known to be at a rate of its other place, which ours can be beside, with it."""
    if rset is None or release is None or (ours := our_place(release, rules)) is None:
        return []
    matching = _of_our_format(rset, release)
    return [(torrent, place) for torrent in matching if (place := read_place(torrent).place) and place != ours]


# The fields of a search row that print_torrents indexes directly (a missing one is a KeyError);
# held_in_group reads groupYear and torrents from the same row.
_PRINTED_GROUP_FIELDS = ("artist", "groupName", "groupYear", "torrents")
# describe_torrent indexes these on every torrent of the row.
_PRINTED_TORRENT_FIELDS = ("media", "format", "encoding")


def _printable_row(row: dict) -> bool:
    """Whether print_torrents can print this search row as it is, without fetching the group."""
    torrents = row.get("torrents")
    return (
        all(key in row for key in _PRINTED_GROUP_FIELDS)
        and isinstance(torrents, list)
        and all(isinstance(t, dict) and all(key in t for key in _PRINTED_TORRENT_FIELDS) for t in torrents)
    )


async def _fetched_group(gazelle_site: "BaseGazelleApi", group_id: int, rset: dict) -> dict:
    """The group as torrentgroup gives it: rset if it is that already, else fetched.

    A search row names its torrents' ids and editions in other fields, or not at all: uploading only what the
    edition is missing reads the held torrent's id and edition (#1169). A later tracker's upload then reads the
    group from it instead of fetching it; the first tracker's is fetched again after the review, as before.
    Here, beside the question that needs it: missing_formats imports this module.

    Raises:
        RequestError: The fetch failed: the tracker is skipped as on any other failed request at its question.
    """
    if "group" in rset:
        return rset
    return _group_as_result(await gazelle_site.torrentgroup(group_id))


def say_held(rset: dict, release: dict[str, Any] | None, rules: TagRules) -> list[dict]:
    """Say which torrents of the printed group already hold our release's format, and which 24-bit FLACs of its
    edition don't, being at another sample rate. Returns those that hold it."""
    group_info = rset.get("group") or {}
    held = held_in_group(rset, release, rules=rules)
    for torrent in held:
        note = _catno_note(torrent, rset, release or {})
        rate = rate_note(torrent, release or {}, rules)
        click.secho(
            f"\nDUPE RISK: this edition already has {describe_torrent(torrent, group_info)}{note}{rate}; "
            "the site removes exact duplicates unless this upload trumps it.",
            fg="red",
            bold=True,
        )
    for torrent, place in beside_ours(rset, release, rules):
        yours = f"yours at {(release or {})['sample_rate'] / 1000:g} kHz can be beside it"
        described = f"{describe_torrent(torrent, group_info)} is at {shown_rate(torrent, place)}"
        click.secho(f"\nNot a dupe: this edition's {described}, and {yours}.", fg="green")
    return held


def _group_question_default(held: bool, missing: bool, abort: bool) -> str:
    """The group question's default: abort when asked to; else, with the edition held, upload only what it is
    missing (when offered) or abort; else yes."""
    if abort:
        return "a"
    return ("m" if missing else "a") if held else "Y"


async def _confirm_group_id(
    gazelle_site: "BaseGazelleApi",
    group_id: int,
    results: list[dict],
    offer_deletion: bool = True,
    release: dict[str, Any] | None = None,
    offer_skip: bool = False,
    *,
    offer_missing: bool = False,
    rip_logs: RipLogCheck | None = None,
    abort_by_default: bool = False,
) -> bool:
    """Confirm upload to a torrent group.

    When the group's edition already holds our media, format and encoding, that torrent is named and
    the default answer is abort, or with offer_missing uploading only what the edition is missing. It is not
    refused: a trump is a legitimate upload. With rip_logs, our CD rip is compared with the group's CD FLACs' logs
    under the list (#1228): a no to "Upload anyway?", asked when a torrent is within the tracker's reporting
    thresholds, makes abort the default.

    Args:
        gazelle_site: The tracker API instance.
        group_id: The group ID.
        results: Search results.
        offer_deletion: Whether to offer folder deletion option.
        release: Our release, with its source, format, encoding and edition.
        offer_skip: Whether to offer skipping this tracker, which raises SkipTracker.
        offer_missing: Whether to offer, when the edition holds our format, uploading only the formats it is
            missing (#1169), which raises UploadOnlyMissing with the group as fetched.
        rip_logs: The run's rip log comparison, None when there is none (not a CD FLAC with a log, or turned off).
        abort_by_default: Whether abort is the default whatever the group holds: the user already said no.

    Returns:
        True if confirmed, False otherwise.
    """
    rset = None
    for r in results:
        if group_id == r.get("groupId"):
            # A row missing one of them is fetched instead, as a typed group ID is (#822).
            if _printable_row(r):
                rset = r
            break

    # The match reads the group just printed: it sends no request of its own.
    rules = tag_rules(gazelle_site)
    rset = with_our_files_settled(await print_torrents(gazelle_site, group_id, rset), release, rules)
    held = say_held(rset, release, rules)
    if release and our_place(release, rules) is not None:
        row = None if "group" in rset else rset
        note_shown(gazelle_site, group_id, ShownGroup(frozenset(held_ids(held)), row))
    said_no = await rip_log_answer(
        rip_logs, gazelle_site, group_id, rset, flagged=held_ids(held), describe=describe_torrent
    )
    missing = bool(held) and offer_missing
    default = _group_question_default(bool(held), missing, abort=said_no or abort_by_default)
    while True:
        answer = (
            await interaction.prompt(
                click.style(
                    "\nAre you sure you would you like to upload this torrent to this group? [Y]es, "
                    f"{'upload only the [m]issing formats, ' if missing else ''}"
                    f"[n]ew group, {'[s]kip this tracker, ' if offer_skip else ''}[a]bort"
                    f"{', [d]elete music folder' if offer_deletion else ''}",
                    fg="magenta",
                ),
                default=default,
                options=interaction.Options(
                    (
                        interaction.Option("y", "Upload to this group"),
                        *((interaction.Option("m", "Upload only the missing formats"),) if missing else ()),
                        interaction.Option("n", "New group"),
                        *((interaction.Option("s", "Skip this tracker", action=True),) if offer_skip else ()),
                        interaction.Option("a", "Abort", action=True),
                        *(
                            (interaction.Option("d", "Delete music folder", action=True, danger=True),)
                            if offer_deletion
                            else ()
                        ),
                    )
                ),
            )
        ).lower()
        resp = answer[0]
        if resp == "a":
            raise click.Abort
        elif resp == "s" and offer_skip:
            raise SkipTracker
        elif answer == "d" and offer_deletion:
            raise AbortAndDeleteFolder
        elif resp == "m" and missing:
            raise UploadOnlyMissing(group_id, await _fetched_group(gazelle_site, group_id, rset))
        elif resp == "y":
            return True
        elif resp == "n":
            return False
