"""The group and torrent descriptions: the tracklist, its credit rules, and the source links and footer."""

import re
from collections.abc import Mapping, Sequence
from typing import Any

import asyncclick as click

from salmon import cfg, interaction
from salmon.common import re_split
from salmon.common.numbers import tag_number, unreadable_number
from salmon.common.strings import (
    comparable,
    credit_in_title,
    join_artists,
    names_no_artist,
    reaches_various_threshold,
    strip_numbered_suffixes,
)
from salmon.tagger.combine import _extract_remixers_from_title
from salmon.tagger.pre_data import parse_artists
from salmon.uploader.description_context import (
    Conversion,
    Credit,
    TorrentDescription,
    TracklistLine,
    downconversion,
    format_tracklist_artists,
    group_description,
    salmon_info,
    source_name,
    torrent_description,
    transcode,
)
from salmon.uploader.description_templates import (
    GROUP_TEMPLATE,
    TORRENT_TEMPLATE,
    DescriptionTemplateError,
    check_templates,
    read_templates_again,
    render,
)
from salmon.uploader.lineage import ANALOG_MEDIA, ask_lineage

__all__ = ["format_tracklist_artists", "source_name"]


# Release types whose lines all name their artist or all leave it out (#971): on a compilation, anthology or DJ mix,
# the artist is the point of each line, until all the lines would say the same.
_ALL_LINES_OR_NONE = frozenset({"Anthology", "Compilation", "DJ Mix"})


def album_credit_names(metadata: dict[str, Any]) -> frozenset[str] | None:
    """The names a track must credit, and no others, for the tracklist to leave its artist out (#895).

    They are the album's main artists and conductors, as ARTIST leads with them, each split as salmon splits the
    artists it reads from tags ("Simon & Garfunkel" is Simon and Garfunkel), so a credit read from the files and
    one from a store compare alike.

    Returns:
        The names, or None when every line keeps its artist: no album artists are given, or the album's main artists
        are various (as ALBUMARTIST would name them).
    """
    artists = metadata.get("artists") or []
    mains = [name for name, role in artists if role == "main"]
    if not mains:
        return None
    if reaches_various_threshold(mains) or any(names_no_artist(name) for name in mains):
        return None
    return _split_names([*mains, *(name for name, role in artists if role == "conductor")])


# A remix credit in a title, in any case: "Remix", "remixed" or "Remixes" as a whole word.
_REMIX_IN_TITLE = re.compile(r"\bremix(?:e[ds])?\b", flags=re.IGNORECASE)


def bare_title(
    credits: list[tuple[str, str]], title: str | None, album: frozenset[str], remix_said_once: bool = False
) -> str | None:
    """The title a track's tracklist line shows when it leaves the artist out, or None when the line keeps it.

    The line leaves it out when the track's main artists and conductors, as (name, role), are exactly the album's
    (see album_credit_names), and anyone else it credits is a guest (#971 item 6): the title then names them,
    "Song (feat. B)". A remix keeps the artist, read from REMIXER or the title (where salmon puts a remixer, and an
    AAC file has no REMIXER), unless the album's one remixer is said once instead (`remix_said_once`, #971 item 5);
    so does a title that may credit someone the tags don't ("Song (with B)").

    Its other roles (composer, producer, arranger) never show in the tracklist, so they don't count.
    """
    title = title or ""
    if not remix_said_once and (_remixers(credits, title) or _REMIX_IN_TITLE.search(title)):
        return None
    if _lead_names(credits) != album:
        return None
    guests = [name for name, role in credits if role == "guest"]
    if not guests:
        return None if credit_in_title(title) else title
    return _with_guests(title, guests) if title else None


# A remix in a title, which a guest goes before: "Song (feat. B) (X Remix)".
_REMIX_BRACKET = re.compile(r" \([^)]+Remix(?:er)?\)", flags=re.IGNORECASE)


def _with_guests(title: str, guests: list[str]) -> str | None:
    """The title naming its guests, as guests_in_track_title puts them but with every name (the line is where they
    show): unchanged when its credit names them all and its feat. credit no one else, and None, the line keeping its
    artist, when not ("Song (feat. B)" for guests B and C, "Song (feat. B & C)" for guest B)."""
    if credit_in_title(title, guests) or any(_names_each(title, [guest]) for guest in guests):
        return title if _names_each(title, guests, only=True) else None
    remix = _REMIX_BRACKET.search(title)
    head, tail = (title[: remix.start()] + title[remix.end() :], remix[0]) if remix else (title, "")
    return f"{head} (feat. {join_artists(guests)}){tail}"


# A title's credit and the names it holds: "feat. B & C", "(ft. B)", "featuring B", "(with B)", "[vs. B]".
_RE_TITLE_CREDIT = re.compile(
    r"(?:(?P<feat>\b(?:feat|ft)\b\.?|\bfeaturing\b)|[(\[]\s*(?:with|vs\.?)\s)\s*(?P<names>[^)\]]*)",
    flags=re.IGNORECASE,
)


def _names_each(title: str, names: list[str], only: bool = False) -> bool:
    """Whether a title's credit names each of these, whole, and with `only` its feat. credit no one else: "Song
    (feat. B & C)" names B and C, "Anniversary (feat. B)" doesn't name Ann, nor "Alice's Song (feat. B)" Alice. A with
    bracket's other names may be no one ("Song (with Strings)")."""
    credits = [
        (credit["feat"], comparable(name))
        for credit in _RE_TITLE_CREDIT.finditer(title)
        for name in re_split(credit["names"])
    ]
    wanted = {comparable(part) for name in names for part in re_split(name)}
    others = {name for feat, name in credits if feat} - wanted if only else set()
    return wanted <= {name for _feat, name in credits} and not others


# What a title names before "Remix" when it says which remix, not whose: the kind ("Stereo", "Dolby Atmos", "50th
# Anniversary", with or without a year) at the end of a name, or a year or one of these words alone.
_RE_REMIX_KIND = re.compile(
    r"(?:\s*\b(?:(?:19|20)\d\d\s+)?(?:stereo|mono|quad(?:raphonic)?|surround|(?:dolby\s+)?atmos|binaural"
    r"|spatial(?:\s+audio)?|[57]\.1|(?:\d+(?:st|nd|rd|th)\s+)?anniversary|(?:digital\s+)?remaster(?:ed)?)"
    r"(?:\s+(?:19|20)\d\d)?)+$",
    flags=re.IGNORECASE,
)
_RE_NO_ONE = re.compile(
    r"(?:19|20)\d\d|new|original|single(?: version)?|live|bonus|demo|version|special|deluxe|alternat(?:e|ive)|us|uk",
    flags=re.IGNORECASE,
)
_RE_ARTICLE = re.compile(r"the|an?", flags=re.IGNORECASE)


def _remixers(credits: list[tuple[str, str]], title: str | None) -> list[str]:
    """The remixers a track credits in REMIXER, or with none, as salmon reads them from its title ("Song (X Remix)"),
    on each track as the merge does for a store that states its credits. A title names a remixer without the kind of
    remix: "2021" and "Stereo" name no one, "Steven Wilson Stereo" names Steven Wilson, and "The Stereo" The Stereo
    (the kind is cut only when a name is left)."""
    if credited := [name for name, role in credits if role == "remixer"]:
        return list(dict.fromkeys(credited))
    names = (_without_kind(name) for name, _ in _extract_remixers_from_title(title or ""))
    return list(dict.fromkeys(name for name in names if name and not _RE_NO_ONE.fullmatch(name)))


def _without_kind(name: str) -> str:
    kept = _RE_REMIX_KIND.sub("", name).strip()
    return name if _RE_ARTICLE.fullmatch(kept) else kept


def album_remixers(tracks: Sequence[tuple[list[tuple[str, str]], str]]) -> list[str] | None:
    """The remixers every track credits (#971 item 5), as the first names them: None unless there are several tracks
    and each credits the same ones."""
    first = _remixers(*tracks[0]) if len(tracks) > 1 else []
    if first and all(_split_names(_remixers(*track)) == _split_names(first) for track in tracks):
        return first
    return None


def listed_titles(
    tracks: Sequence[tuple[list[tuple[str, str]], str]], album: frozenset[str] | None, rls_type: str | None
) -> tuple[list[str | None], list[str] | None]:
    """For each track, as (its credits, its title), the title its tracklist line shows without the artist, or None
    when the line keeps it (#895, see bare_title); and the album's one remixer, said once when every line leaves the
    artist out (#971 item 5). On a compilation, anthology or DJ mix, either every line leaves it out or none does."""
    if album is None:
        return [None] * len(tracks), None
    if remixers := album_remixers(tracks):
        titles = [bare_title(credits, title, album, remix_said_once=True) for credits, title in tracks]
        if None not in titles:
            return titles, remixers
    titles = [bare_title(credits, title, album) for credits, title in tracks]
    if rls_type in _ALL_LINES_OR_NONE and None in titles:
        return [None] * len(tracks), None
    return titles, None


def _lead_names(credits: list[tuple[str, str]]) -> frozenset[str]:
    return _split_names(name for name, role in credits if role in {"main", "conductor"})


def _split_names(names) -> frozenset[str]:
    return frozenset(strip_numbered_suffixes(part) for name in names for part in re_split(name))


def _tag_credits(tags: Any, album: frozenset[str] | None) -> list[tuple[str, str]]:
    """A file's credits as (name, role), read from its tags as salmon reads them: ARTIST (with a feat. or remix
    credit in it made a guest or remixer), the names in ARTISTS (the main artists, then the guests, as salmon writes
    it), and REMIXER. When ARTIST alone is the album's credit, a plain name in ARTISTS credits no one more: it may be
    a band's member (#971), unless the title credits them, as guests_in_track_title writes a guest. No credits at all
    when the file has no ARTIST."""
    if not tags.artist:
        return []
    credits = parse_artists(tags.artist)
    if artists := getattr(tags, "artists", None):
        artist_is_the_album = _lead_names(credits) == album
        for name, role in parse_artists(artists):
            if not (artist_is_the_album and role == "main"):
                credits.append((name, role))
            elif _names_each(tags.title or "", [name]):
                credits.append((name, "guest"))
    credits += [(name, "remixer") for name in getattr(tags, "remixer", None) or []]
    return credits


def _names_several_discs(tags: Any) -> bool:
    """Whether a track's disc tags name more than one disc: a disc number over 1, or a total over 1, in DISCTOTAL
    or written after the disc number ("1/2", as a FLAC can hold it)."""
    number, _, total = str(tags.discnumber or "").partition("/")
    return (tag_number(tags, "disctotal") or 0) > 1 or any(
        part.strip().isdecimal() and int(part) > 1 for part in (number, total)
    )


def _listed_number(tags: Any, field: str) -> str:
    """A track or disc number as the tracklist gives it: "3/10" as "03"; one that is no number ("A1"), as written."""
    number = tag_number(tags, field)
    return str(getattr(tags, field) or "") if number is None else f"{number:02d}"


def tracklist_description(
    lines: Sequence[TracklistLine],
    comment: str | None,
    urls: list[str] | None,
    remixers: list[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """A group description: the tracklist, who remixed every track, its total length, the comment and the links to
    the release's sources, as the group description template writes them.

    It knows nothing of tags or stores: each caller reads its own numbers, artists and lengths into the lines.

    Args:
        lines: The tracklist, in order.
        comment: A note to add after the tracklist, if any.
        urls: The release's source links, if any.
        remixers: The remixers of every track, said once after the tracklist (#971), if any.
        metadata: The release's metadata, for the template; None when there is none (a cross-upload's).

    Returns:
        BBCode description string. The total is shown for more than one line, and only when every line has a
        length, as a total of some of them would be wrong.
    """
    return render(GROUP_TEMPLATE, group_description(lines, comment, urls, remixers, metadata))


def generate_description(track_data: dict[str, Any], metadata: dict[str, Any]) -> str:
    """Generate group description with tracklist.

    A track whose tags credit only the album's artists is listed without them (#895): on a one-artist album, every
    track. A guest of theirs goes after the title, "Song (feat. B)", and one remixer of every track is said once
    (#971, see listed_titles). A track that credits anyone else (another main artist, or a remixer, also in its title)
    keeps its artist, as do all tracks of a various-artists release, or when metadata gives no artists, and all tracks
    of a compilation, anthology or DJ mix unless every one is listed without it (#971).

    Args:
        track_data: Track information.
        metadata: Release metadata.

    Returns:
        BBCode description string.
    """
    album = album_credit_names(metadata)
    # Discs told apart by tags that aren't numbers ("CD1" and "CD2", or "1" and "CD2") are several discs too; those
    # are listed as written.
    unreadable_discs = {unreadable_number(t["t"], "discnumber") for t in track_data.values()} - {None}
    numbered_discs = {tag_number(t["t"], "discnumber") for t in track_data.values()} - {None}
    multi_disc = len(unreadable_discs | (numbered_discs if unreadable_discs else set())) > 1 or any(
        _names_several_discs(t["t"]) for t in track_data.values()
    )
    credits = [_tag_credits(track["t"], album) for track in track_data.values()]
    titles, remixers = listed_titles(
        [(credit, track["t"].title) for credit, track in zip(credits, track_data.values(), strict=True)],
        album,
        metadata.get("rls_type"),
    )
    lines: list[TracklistLine] = []
    for track, credit, bare in zip(track_data.values(), credits, titles, strict=True):
        number = _listed_number(track["t"], "tracknumber")
        if multi_disc:
            # A disc with no number is listed as the first.
            number = f"{_listed_number(track['t'], 'discnumber') or '01'}-{number}"

        if bare is None:
            title, artist = track["t"].title, format_tracklist_artists(track["t"].artist)
        else:
            title, artist = bare, None
        lines.append(TracklistLine(number, title, artist, track["duration"], tuple(Credit(*named) for named in credit)))

    return tracklist_description(lines, metadata["comment"], metadata["urls"], remixers, metadata)


def generate_t_description(
    metadata: dict[str, Any],
    track_data: dict[str, Any],
    hybrid: bool,
    metadata_urls: list[str],
    spectral_urls: dict[int, list[str]] | None,
    spectral_ids: dict[int, str] | None,
    lossy_comment: str | None,
    source_url: str | None,
    conversion: Conversion | None = None,
) -> str:
    """Generate torrent description with spectrals and file info, as the torrent description template writes it.

    Args:
        metadata: Release metadata.
        track_data: Track information.
        hybrid: Whether this is a hybrid release.
        metadata_urls: Metadata source URLs.
        spectral_urls: Spectral image URLs.
        spectral_ids: Spectral IDs.
        lossy_comment: Lossy approval comment.
        source_url: Source URL.
        conversion: How the folder was made from another torrent's FLAC, if it was.

    Returns:
        BBCode description string, ending with upload_footer.
    """
    description = torrent_description(
        metadata, track_data, hybrid, metadata_urls, spectral_urls, spectral_ids, lossy_comment, source_url, conversion
    )
    return write_torrent_description(description)


def write_torrent_description(description: TorrentDescription) -> str:
    """The torrent description its template writes from description, ending with upload_footer."""
    # The footer is not the template's: every torrent description ends with it, whatever template wrote the rest.
    return render(TORRENT_TEMPLATE, description) + upload_footer()


def with_notes(description: str, notes: str | None) -> str:
    """The torrent description with the user's notes on top, as written, and one blank line between (#1076).

    No notes, or only whitespace: the description as it is.
    """
    if notes is None or not notes.strip():
        return description
    return f"{notes.rstrip()}\n\n{description}"


async def ask_torrent_notes(source: str | None = None, album: str = "") -> str | None:
    """Ask once per run for notes to put at the top of every torrent description; None when there are none.

    A vinyl or cassette rip, by its source, is asked for its lineage instead, read from a file of the album folder if
    it has one (see lineage). Nothing is asked with -yyy. An editor closed without saving, or notes of whitespace, are
    no notes, except that ask_lineage then asks whether to use the file's text as it is.
    """
    if await interaction.assume_defaults():
        return None
    if source in ANALOG_MEDIA:
        return await ask_lineage(album)
    if not await interaction.confirm("Would you like to add notes to the torrent description?", default=False):
        return None
    notes = await interaction.edit("")
    return notes if notes is not None and notes.strip() else None


def upload_footer() -> str:
    """The line every torrent description salmon writes ends with."""
    salmon = salmon_info()
    return f"[hr]Uploaded with [url={salmon.url}][b]smoked-salmon[/b] v{salmon.version}[/url]"


# What the trial render of a user's templates gives where the run knows nothing yet: it writes no description.
_TRIAL_IMAGE = "https://example.invalid/spectral.png"
_TRIAL_LOSSY_COMMENT = "Lossy notes"


def _trial_descriptions(
    track_data: dict[str, Any], metadata: dict[str, Any], hybrid: bool, source_url: str | None
) -> None:
    """Render the group description, and the torrent description in each of its forms (spectrals and lossy notes, a
    transcode or a downconversion, with its source or without), from the reviewed release; what they write is thrown
    away."""
    generate_description(track_data, metadata)
    # One spectral per track, with both images, so that the template's spectrals are written as in an upload.
    spectral_ids = dict(enumerate(track_data, 1))
    spectral_urls = {number: [_TRIAL_IMAGE, _TRIAL_IMAGE] for number in spectral_ids}
    conversions = [
        None,
        *(transcode(None, "V0", with_source=with_source) for with_source in (False, True)),
        *(downconversion(None, 44100, 16, with_source=with_source) for with_source in (False, True)),
    ]
    for conversion in conversions:
        generate_t_description(
            metadata,
            track_data,
            hybrid,
            metadata.get("urls") or [],
            spectral_urls,
            spectral_ids,
            _TRIAL_LOSSY_COMMENT,
            source_url,
            conversion,
        )


async def try_user_templates(
    track_data: dict[str, Any], metadata: dict[str, Any], hybrid: bool, source_url: str | None
) -> None:
    """Render the descriptions once with the reviewed release, if upload.description.templates_dir is set, before
    anything is uploaded: a misspelt variable shows only when a template renders, and this way it stops the run before
    any image is on a host (ADR 0011). salmon's own templates are tested, and are not tried.

    On a failure the user may fix the template and try again: every template is then read anew, also one an unchanged
    template imports.

    Raises:
        DescriptionTemplateError: A template failed, and the user does not try again, or the run answers with
            defaults (-yyy), as a user's script's failure does (user_scripts._run). A salmon web job fails with it.
    """
    if not cfg.upload.description.templates_dir:
        return
    while True:
        try:
            # Checked again on a retry: a fix may break a template the trial doesn't render (a partial, a macro).
            check_templates()
            return _trial_descriptions(track_data, metadata, hybrid, source_url)
        except DescriptionTemplateError as failure:
            if await interaction.assume_defaults():
                raise
            click.secho(f"\n{failure}", fg="red", bold=True)
            if not await interaction.confirm(
                click.style("Fix the template, then try it again? (No: stop the upload)", fg="magenta"),
                default=True,
                labels=("Try it again", "Stop the upload"),
            ):
                raise
            read_templates_again()
