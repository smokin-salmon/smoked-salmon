"""`salmon cross-upload`: upload a torrent that is on RED, OPS or DIC to another of them, from the files on disk.

The run reads every release's torrent from SOURCE and checks it locally first (the data the form gets, TARGET's
Do-Not-Upload list, the files on disk, the log, the images), shows the plan, and only then sends anything to TARGET:
per release, the dupe check as `up` makes it, the upload of the source format, and the conversions asked for. The
first failure there stops the run, and says what is already up. With a tracker download_directory set, the album is
first linked or copied into TARGET's: a release whose folder there is declined is skipped, and the run then fails at
its end. A conversion kept from being overwritten at the re-transcode question, or that couldn't be made, is only
left out.

The same tracker as SOURCE and TARGET uploads only a FLAC torrent's missing conversions, into its own group:
``same_tracker_conversions`` runs it (ADR 0009).

salmon web's cross-upload job runs the same ``run_cross_upload`` as the command, with the same options.

Ported from chodeus's fork (cross_upload.py), the version used on the live trackers: the form, the order of
the steps around the upload and the description are the fork's, apart from the differences
tests/test_cross_upload_fork_parity.py lists. DIC goes as the fork sends it, but for the same differences; what
DIC's rules and API answers are is not checked against DIC itself: where it matters, the code says what is assumed.
"""

import html
import os
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlparse

import anyio
import asyncclick as click
from bs4 import BeautifulSoup
from torf import TorfError, Torrent, VerifyContentError

import salmon.trackers
from salmon import cfg, dryrun, interaction, placement
from salmon.checks.do_not_upload import Candidate, do_not_upload_reason
from salmon.checks.high_rate import sixteen_bit_notice
from salmon.common import commandgroup, invisible_chars, show_invisible
from salmon.common.dsd import dsd_refusal
from salmon.common.file_list import file_list
from salmon.common.strings import numeric_id
from salmon.config.image_hosts import HOST_RULES
from salmon.config.validations import CONVERSION_KINDS
from salmon.constants import ARTIST_IMPORTANCES, ENCODINGS, FORMATS, SOURCES
from salmon.cross_upload_files import FolderFiles, SourceFiles, decide, left_out_note, read_folder
from salmon.errors import (
    DryRunRefused,
    ImageUploadFailed,
    LoginError,
    RequestError,
    RequestFailedError,
    UploadError,
    UploadRefusedError,
)
from salmon.images import HOSTS, image_host_for_tracker
from salmon.images import red as red_images
from salmon.placement import PlacedFolders, PlacementDeclined
from salmon.release_notification import get_version
from salmon.tagger.audio_info import gather_audio_info
from salmon.tagger.tags import gather_tags
from salmon.trackers.base import LOG_MAX_PAGES, BaseGazelleApi, TagRules
from salmon.uploader import (
    validate_group_id,
)
from salmon.uploader.conversion_choice import (
    conversion_kind,
    downconversion_format,
    get_downconversion_options,
    validate_conversions,
)
from salmon.uploader.conversion_upload import execute_downconversion_tasks
from salmon.uploader.cover_upload import red_api_for_covers
from salmon.uploader.description import generate_description
from salmon.uploader.description_templates import check_templates
from salmon.uploader.dupe_checker import (
    NO_DUPE_SEARCH,
    _confirm_group_id,
    check_existing_group,
    generate_dupe_check_searchstrs,
    held_formats,
)
from salmon.uploader.held_edition import edition_in_group
from salmon.uploader.hybrid_report import approval_comment, hybrid_web_note, wants_hybrid_note
from salmon.uploader.log_dupe_check import most_rip_log_requests, rip_log_check_for
from salmon.uploader.seedbox import UploadManager
from salmon.uploader.spectrals import report_lossy_master
from salmon.uploader.staging import run_directory
from salmon.uploader.upload import (
    compile_files,
    concat_track_data,
    finish_upload,
    generate_torrent,
    unknown_year_marks,
    year_fields,
)
from salmon.uploader.upload_checks import _check_logs
from salmon.uploader.user_scripts import check_programs

# The trackers a release can go between.
TRACKERS = ("RED", "OPS", "DIC")
MAX_RELEASES = 5
# The MP3 transcodes --transcode offers.
TRANSCODES = ("320", "V0")
# The most images one release may need fetched from SOURCE and uploaded again.
MAX_REHOSTED_IMAGES = 10
# The usage errors of the same tracker twice, which uploads only conversions (ADR 0009).
SAME_TRACKER_NEEDS_CONVERSIONS = (
    "With the same tracker twice, salmon cross-upload uploads only conversions: say which with --conversions, "
    "--transcode, --downconvert or --all."
)
SAME_TRACKER_GROUP_ID = "--group-id: the conversions go into the source torrent's group, with the same tracker twice."

# The Gazelle musicInfo key of each artist role, in the order the form gets them.
ARTIST_FIELDS = {
    "artists": "main",
    "with": "guest",
    "remixedBy": "remixer",
    "composers": "composer",
    "conductor": "conductor",
    "dj": "djcompiler",
    "producer": "producer",
    "arranger": "arranger",
}

# The hosts each tracker serves its site, its images and its announces from (and their subdomains).
TRACKER_HOSTS = {
    "RED": ("redacted.sh", "flacsfor.me"),
    "OPS": ("orpheus.network", "opsfet.ch"),
    # DIC's site, and the domain its announces are on (tracker.52dic.vip).
    "DIC": ("dicmusic.com", "52dic.vip"),
}
# The HOST_RULES row of a tracker's own image host, which says where its images show. A tracker with none shows
# only its own images.
TRACKER_IMAGE_HOSTS = {"RED": "red"}
# The media a tracker names otherwise than SOURCES does: OPS's BD is RED's and DIC's Blu-Ray.
TRACKER_MEDIA = {"OPS": {"Blu-Ray": "BD"}, "RED": {"BD": "Blu-Ray"}, "DIC": {"BD": "Blu-Ray"}}
# The trackers whose API gives descriptions HTML-escaped. DIC is assumed to be like RED: no sample of its answers
# shows it either way.
ESCAPED_DESCRIPTIONS = ("RED", "DIC")
UPSTREAM_URL = "https://github.com/smokin-salmon/smoked-salmon"

# The one known broken shape an album description salmon wrote used to have (#597).
_BROKEN_TRACKLIST_HEADER = "[b][size=4]Tracklist[/b]"
_TRACKLIST_HEADER = "[b][size=4]Tracklist[/size][/b]"

_IMAGE_TAG = re.compile(r"\[img\]\s*(https?://[^\[\]\s]+?)\s*\[/img\]|\[img=(https?://[^\]\s]+)\]", re.IGNORECASE)
# What a description can link with, in the order it is read: an image (never a link), a link with its text, a
# link that is its own text, a link left open, one of Gazelle's tags that open the site's own pages by id (a torrent
# group, a torrent, a collage, a forum, a thread) or by name (a user, a rule of that site), a bare URL. An artist
# tag is left: it finds the artist by name, the same on both trackers.
_LINK_TOKEN = re.compile(
    r"(?P<image>\[img\][^\[\]]*\[/img\]|\[img=[^\]]*\])"
    r"|\[url=(?P<target>[^\]]*)\](?P<text>(?:(?!\[/?url[=\]]).)*?)\[/url\]"
    r"|\[url\](?P<own_target>[^\[\]]*)\[/url\]"
    r"|\[url=(?P<open_target>[^\]]*)\]"
    r"|\[(?P<by_id>torrent|pl|collage|forum|thread)(?:=[^\]]*)?\][^\[\]]*\[/(?P=by_id)\]"
    r"|\[(?P<by_name>user|rule)\](?P<name>[^\[\]]*)\[/(?P=by_name)\]"
    r"|(?P<url>https?://[^\s\[\]<>\"']+)",
    re.IGNORECASE | re.DOTALL,
)
_LOSSY_CLASSES = ("tl_lossymaster_approved", "tl_lossyweb_approved")
# The lossy report comment offered when the torrent description shows spectrals, which a cross-upload does not make.
SPECTRALS_COMMENT = "Spectrals are in the torrent description."
_LOSSY_TITLES = ("lossy master approved", "lossy web approved")
_IMAGE_MAGIC = {b"\xff\xd8\xff": ".jpg", b"\x89PNG\r\n\x1a\n": ".png", b"GIF87a": ".gif", b"GIF89a": ".gif"}


class CrossUploadRefused(Exception):
    """A release that cannot be cross-uploaded; the message says why."""


class Stopped(click.exceptions.Exit):
    """The run stopped, having printed why: the command exits with status 1.

    Raised from the error that stopped it, if any: an UnknownOutcomeError for an upload whose answer was lost.

    Attributes:
        reason: Why, as printed.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(1)
        self.reason = reason


@dataclass(frozen=True, kw_only=True)
class CrossUploadOptions:
    """What ``salmon cross-upload`` uploads, and how: its arguments once parsed, but -yyy and --dry-run, which are
    the run's.

    salmon web's cross-upload job builds the same from its form, and runs the same ``run_cross_upload``.

    Attributes:
        inputs: The INPUTs as given: SOURCE torrent IDs or URLs, or .torrent files.
        source: SOURCE's site code, upper-cased.
        target: TARGET's site code, upper-cased.
        transcodes: The MP3 bitrates of --transcode, upper-cased.
        downconvert: --downconvert: the lossless kinds, refused if the FLAC has none.
        all_formats: --all: every conversion `up` would offer.
        conversions: The kinds of --conversions (see CONVERSION_KINDS) and of salmon web's form; those this FLAC
            cannot give are skipped.
    """

    inputs: tuple[str, ...]
    source: str
    target: str
    path: str | None = None
    group_id: int | None = None
    transcodes: tuple[str, ...] = ()
    downconvert: bool = False
    all_formats: bool = False
    conversions: tuple[str, ...] = ()

    def asks_for_conversions(self) -> bool:
        return bool(self.transcodes or self.downconvert or self.all_formats or self.conversions)

    def usage_error(self) -> str | None:
        """Why these options cannot go together, as ``salmon cross-upload`` says it; None when they can.

        Checked before any tracker client is made.
        """
        # Each tracker named once, the same twice included.
        trackers = dict.fromkeys((self.source, self.target))
        missing = [code for code in trackers if code not in salmon.trackers.tracker_list]
        if missing:
            return f"Not configured: {', '.join(missing)}. Add it under [tracker] in your config."
        if self.source == self.target:
            # Only the conversions go, into the source torrent's own group (ADR 0009).
            if not self.asks_for_conversions():
                return SAME_TRACKER_NEEDS_CONVERSIONS
            if self.group_id is not None:
                return SAME_TRACKER_GROUP_ID
        if not self.inputs:
            return "Give at least one INPUT."
        if len(self.inputs) > MAX_RELEASES:
            return f"At most {MAX_RELEASES} releases per run, not {len(self.inputs)}."
        if (self.path or self.group_id) and len(self.inputs) > 1:
            return "--path and --group-id go with a single INPUT."
        return None


# Called with a release's album folder once SOURCE names it, before anything reads the folder: why the release
# cannot go now, or None. salmon web's lock of the folder.
FolderClaim = Callable[[Path], Awaitable[str | None]]


@dataclass
class Release:
    """A release that passed every check before anything is sent to TARGET."""

    label: str  # How the user named it: the id, URL or .torrent file
    response: dict[str, Any]  # SOURCE's torrent answer
    path: Path  # The album folder, resolved
    data: dict[str, Any]  # The upload form of the source format, before its images are rehosted
    rehost: list[tuple[str, str]] = field(default_factory=list)  # (field, URL) of each SOURCE image to rehost
    tasks: list[dict[str, Any]] = field(default_factory=list)  # The conversions asked for, as `up` makes them
    track_data: dict[str, Any] = field(default_factory=dict)  # Read from the files, when needed
    notes: list[str] = field(default_factory=list)  # What the plan says about it
    lossy_report: str | None = None  # The lossy report TARGET gets after the upload, if any
    # The note of the approval report TARGET wants for a hybrid WEB release, if it does (hybrid_report): in the
    # FLAC's report, and the reason its conversions may be reported too.
    hybrid_note: str | None = None
    # The source torrent's files, by path in the folder: the only ones the run takes from it (#1232). None: all.
    torrent_files: SourceFiles | None = None

    @property
    def torrent(self) -> dict[str, Any]:
        return self.response["torrent"]

    @property
    def group(self) -> dict[str, Any]:
        return self.response["group"]


@commandgroup.command("cross-upload")
@click.argument("inputs", nargs=-1, required=True, metavar="INPUT...")
@click.argument("source", metavar="SOURCE_TRACKER", type=click.Choice(TRACKERS, case_sensitive=False))
@click.argument("target", metavar="TARGET_TRACKER", type=click.Choice(TRACKERS, case_sensitive=False))
@click.option(
    "--path",
    "-p",
    type=click.Path(exists=True, file_okay=False),
    help="The album folder, if it is not <the torrent's folder> in SOURCE_TRACKER's download_directory or the global "
    "one. One INPUT only.",
)
@click.option(
    "--group-id",
    "-g",
    metavar="INTEGER",
    callback=validate_group_id,
    help="The TARGET group to upload into. One INPUT only.",
)
@click.option(
    "--transcode",
    "transcodes",
    type=click.Choice(TRANSCODES, case_sensitive=False),
    multiple=True,
    help="Also upload this MP3 transcode of a FLAC; may be given twice.",
)
@click.option("--downconvert", is_flag=True, help="Also upload the lossless downconversions of a 24-bit FLAC.")
@click.option("--all", "all_formats", is_flag=True, help="Also upload every conversion `up` would offer.")
@click.option(
    "--conversions",
    callback=validate_conversions,
    help="Also upload these conversions of a FLAC, as `salmon up` does: a comma-separated list of "
    f"{', '.join(CONVERSION_KINDS)}, or none or all. Added to --transcode, --downconvert and --all.",
)
@click.option("-yyy", is_flag=True, help="Automatically pick the default answer for prompts.")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Read from both trackers and build every upload, but send nothing: print what each upload would send.",
)
async def cross_upload(
    inputs: tuple[str, ...],
    source: str,
    target: str,
    path: str | None,
    group_id: int | None,
    transcodes: tuple[str, ...],
    downconvert: bool,
    all_formats: bool,
    conversions: tuple[str, ...] | None,
    yyy: bool,
    dry_run: bool,
) -> None:
    """Upload torrents that are on SOURCE_TRACKER to TARGET_TRACKER, from the files on disk.

    INPUT is a SOURCE torrent ID, a SOURCE torrent URL, or a SOURCE .torrent file; at most 5. The torrent's files
    must be there, unchanged, in SOURCE_TRACKER's download_directory or the global one (or at --path): any other file
    is left out of the new torrent, but an audio file or a log. When any tracker has a download_directory of its own,
    they are hardlinked or copied into TARGET_TRACKER's.

    The same tracker twice uploads only the conversions of a FLAC torrent that its edition is missing, into its
    group: say which with --conversions, --transcode, --downconvert or --all. Those already up are skipped.

    \b
    Examples:
      salmon cross-upload 456 RED OPS
      salmon cross-upload 456 789 OPS RED --dry-run
      salmon cross-upload 456 OPS OPS --conversions V0,320
    """
    options = CrossUploadOptions(
        inputs=inputs,
        source=source.upper(),
        target=target.upper(),
        path=path,
        group_id=group_id,
        transcodes=tuple(t.upper() for t in transcodes),
        downconvert=downconvert,
        all_formats=all_formats,
        conversions=conversions or (),
    )
    if (error := options.usage_error()) is not None:
        raise click.UsageError(error)
    with dryrun.mode(dry_run), interaction.assuming_defaults(yyy):
        try:
            await run_cross_upload(options)
        except* DryRunRefused as refused:
            click.secho(f"\n{refused.exceptions[0]}", fg="red", bold=True)
            raise click.exceptions.Exit(1) from refused


async def run_cross_upload(options: CrossUploadOptions, *, claim_folder: FolderClaim | None = None) -> None:
    """Cross-upload as ``salmon cross-upload`` does, with options ``CrossUploadOptions.usage_error`` passed.

    A dry run and -yyy are the caller's, set around the call (``dryrun.mode``, ``interaction.assuming_defaults``).

    Args:
        claim_folder: Takes each release's album folder once it is known; a release whose folder it refuses is
            not cross-uploaded. None claims nothing, as the command, alone at its terminal, needs no lock.

    Raises:
        click.UsageError: An INPUT is none of a SOURCE torrent ID, URL or .torrent file. Nothing is sent.
        UploadError: The user's script for the conversions can't be run, or a description template of theirs
            (upload.description.templates_dir) doesn't compile. Nothing is sent.
        Stopped: The run stopped, having said why.
        DryRunRefused: A step that sends something ran in a dry run, maybe in an exception group.
    """
    check_templates()
    if options.asks_for_conversions():
        check_programs("pre_torrent")
    source_site = salmon.trackers.get_class(options.source)()
    # The same tracker twice: one client, which reads the torrent and uploads its conversions.
    same = options.source == options.target
    target_site = source_site if same else salmon.trackers.get_class(options.target)()
    # Its .torrent files, and its conversions', go where cross_upload_dottorrents_dir says, when it is set.
    if folder := cfg.cross_upload_dottorrents_dir(target_site.site_code):
        target_site.dot_torrents_dir = folder
    # A cross-upload is a re-post: it is never marked as the user's own purchase or rip.
    target_site.skip_upload_marks()
    # The same ID or file given twice is read once.
    items = list(dict.fromkeys(_input_item(value, source_site) for value in options.inputs))
    if same:
        from salmon.same_tracker_conversions import run_same_tracker  # It imports this module

        if dryrun.active():
            dryrun.say(f"reading from {source_site.site_string} and sending nothing. Each upload's form is printed.")
        await run_same_tracker(items, source_site, options, claim_folder)
    else:
        if dryrun.active():
            dryrun.say("reading from both trackers and sending nothing. Each upload's form is printed instead.")
        await _run(items, source_site, target_site, options, claim_folder)
    if dryrun.active():
        dryrun.say("done. Nothing was sent.")


def is_torrent_reference(value: str) -> bool:
    """A torrent ID or an http(s) URL, as opposed to a local path: decided without touching the filesystem."""
    value = value.strip()
    return numeric_id(value) is not None or urlparse(value).scheme in ("http", "https")


def _input_item(value: str, source_site: "BaseGazelleApi") -> int | Path:
    """The torrent ID an INPUT names, or the .torrent file it is.

    Raises:
        click.UsageError: If it is none of a SOURCE torrent ID, URL or .torrent file.
    """
    # A reference is never looked up on disk: "42" is torrent 42 even if a folder "42" exists.
    if is_torrent_reference(value):
        return torrent_id_of(value, source_site)
    path = Path(value).expanduser()
    # Before Python 3.14, is_file() raises on a name too long for the filesystem.
    with suppress(OSError):
        if path.is_file() and path.suffix.lower() == ".torrent":
            return path
    raise click.UsageError(f"{value} is not a {source_site.site_string} torrent ID or URL, or a .torrent file.")


def torrent_id_of(value: str, source_site: "BaseGazelleApi") -> int:
    """The torrent ID a reference (see is_torrent_reference) names: an ID, or a SOURCE torrent URL's torrentid.

    Raises:
        click.UsageError: If the URL is not SOURCE's, or holds no numeric torrentid.
    """
    value = value.strip()
    torrent_id = numeric_id(value)
    if torrent_id is not None:
        return torrent_id
    parsed = urlparse(value)
    if parsed.hostname != urlparse(source_site.base_url).hostname:
        raise click.UsageError(f"Expected a torrent URL from {source_site.base_url}, an ID, or a .torrent file.")
    torrent_id = numeric_id(parse_qs(parsed.query).get("torrentid", [""])[0])
    if torrent_id is None:
        raise click.UsageError("The torrent URL must hold a numeric torrentid.")
    return torrent_id


async def _run(
    items: list[int | Path],
    source: "BaseGazelleApi",
    target: "BaseGazelleApi",
    options: CrossUploadOptions,
    claim_folder: FolderClaim | None,
) -> None:
    """Check every release against SOURCE and the disk, confirm the plan, then upload each to TARGET.

    Raises:
        Stopped: Nothing could be cross-uploaded, SOURCE could not be read, a step on TARGET failed, or a release was
            skipped with PlacementDeclined (once the others are done).
    """
    group_id = options.group_id
    seen: set[int] = set()

    async def read(item: int | Path) -> Release:
        return await _prepare(item, source, target, seen, options, claim_folder)

    # Those skipped for want of their folder in TARGET's directory: the run fails at its end.
    releases, skipped = await read_each(items, source, read, refused="Not cross-uploading")
    if not releases:
        click.secho("\nNothing to cross-upload.", fg="red")
        raise Stopped("Nothing to cross-upload.")
    _print_plan(releases, source, target, group_id)
    if not await interaction.assume_defaults() and not await interaction.confirm(
        click.style(
            f"\nCross-upload {'this' if len(releases) == 1 else 'these'} to {target.site_string}?", fg="magenta"
        ),
        default=True,
    ):
        raise click.Abort

    async def upload(release: Release, seedbox: UploadManager, uploaded: list[str], placed: PlacedFolders) -> None:
        await _upload(release, source, target, seedbox, uploaded, group_id=group_id, placed=placed)

    skipped += await upload_each(releases, upload)
    if skipped:
        # A no is no failure of TARGET, but a script must not see 0.
        reason = f"Not cross-uploaded, for want of their folder for {target.site_string}: {', '.join(skipped)}."
        click.secho(f"\n{reason}", fg="red", bold=True)
        raise Stopped(reason)


async def read_each[T](
    items: list[int | Path], source: "BaseGazelleApi", read_one: Callable[[int | Path], Awaitable[T]], *, refused: str
) -> tuple[list[T], list[str]]:
    """Read and check each release in turn, before anything is sent to TARGET.

    A release that cannot go is said and left out, and the others go on.

    Args:
        read_one: Reads and checks one release.
        refused: How the line saying a release cannot go starts, before its label.

    Returns:
        The releases that passed, and the labels of those skipped with PlacementDeclined.

    Raises:
        Stopped: SOURCE itself could not be read.
    """
    releases: list[T] = []
    skipped: list[str] = []
    for item in items:
        label = str(item)
        click.secho(f"\nReading {source.site_string} torrent {label}...", fg="cyan", bold=True)
        try:
            releases.append(await read_one(item))
        except PlacementDeclined as declined:
            # Known before anything goes to TARGET: the release is left out of the plan, and the others go on.
            click.secho(f"\nSkipping {label}: {declined}", fg="red", bold=True)
            skipped.append(label)
        except (CrossUploadRefused, RequestFailedError, click.Abort) as error:
            # Only this release: SOURCE answered, about it.
            reason = str(error) or "stopped"
            click.secho(f"{refused} {label}: {reason}", fg="red", bold=True)
        except RequestError as error:
            # SOURCE itself (a rate limit, an outage, the login, TLS): every later release would fail the same way,
            # after sending its own requests. Nothing has gone to TARGET yet.
            reason = f"{source.site_string} could not be read ({error})"
            click.secho(f"\nStopping: {reason}.", fg="red", bold=True)
            raise Stopped(reason) from error
    return releases, skipped


# Uploads one release and what goes with it: (release, seedbox, the URLs uploaded so far, the run's placed folders).
UploadOne = Callable[[Release, UploadManager, list[str], PlacedFolders], Awaitable[None]]


async def upload_each(releases: list[Release], upload_one: UploadOne) -> list[str]:
    """Upload each release in turn, then hand the seedboxes what went up, even when a step failed.

    In a dry run, torrents and conversions go into a directory of the run's own, removed when it ends.

    Returns:
        The labels of the releases skipped because their folder in TARGET's directory was declined: the others went.

    Raises:
        Stopped: A step failed. Nothing more is uploaded, and what already is is listed.
    """
    skipped: list[str] = []
    scratch = run_directory(str(releases[0].path)) if dryrun.active() else nullcontext(None)
    with scratch as scratch_dir, dryrun.writing_into(scratch_dir):
        seedbox = UploadManager(cross_upload=True)
        uploaded: list[str] = []
        placed = PlacedFolders(*(str(release.path) for release in releases))
        try:
            for release in releases:
                try:
                    await upload_one(release, seedbox, uploaded, placed)
                except PlacementDeclined as declined:
                    # Only this release, and not a tracker failure: the others go on.
                    click.secho(f"\nSkipping {release.label}: {declined}", fg="red", bold=True)
                    skipped.append(release.label)
        except (CrossUploadRefused, RequestError, UploadError, click.Abort) as error:
            reason = str(error) or "aborted"
            click.secho(f"\nStopping: {reason}. Nothing more is uploaded.", fg="red", bold=True)
            if uploaded and not dryrun.active():
                click.secho("Already uploaded:", fg="red")
                for url in uploaded:
                    click.echo(f"  {url}")
            raise Stopped(reason) from error
        finally:
            await seedbox.execute_upload()
    return skipped


# Phase B: SOURCE reads and local checks, nothing sent to TARGET.


async def _prepare(
    item: int | Path,
    source: "BaseGazelleApi",
    target: "BaseGazelleApi",
    seen: set[int],
    options: CrossUploadOptions,
    claim_folder: FolderClaim | None,
) -> Release:
    """Read a release from SOURCE and check everything that needs no TARGET request.

    Args:
        seen: The IDs of the torrents already in the run: one given again (as an ID and as its .torrent file)
            is dropped. This one's is added.
        claim_folder: Takes the album folder once it is known, before the checks read it.

    Raises:
        CrossUploadRefused: If the release cannot go, saying why.
        PlacementDeclined: If its folder in TARGET's directory is there already or may not be made: it is skipped.
        RequestError: If SOURCE could not be read.
        click.Abort: If a check stopped and the user chose to stop.
    """
    response, given = await _source_response(item, source)
    torrent_id = int(response["torrent"]["id"])
    if torrent_id in seen:
        raise CrossUploadRefused(f"torrent {torrent_id} is already in this run")
    seen.add(torrent_id)
    release = Release(label=str(item), response=response, path=Path(), data={})
    release.notes = _check_torrent(response, source, target)
    release.data = compile_data(response, source, target)
    if reason := do_not_upload_reason(target.site_code, Candidate.from_form(release.data)):
        raise CrossUploadRefused(reason)
    if options.group_id is None and not _searchstrs(release.data) and await interaction.assume_defaults():
        # As salmon up stops under -yyy (#931): no dupe search, and nothing sent to TARGET yet.
        raise CrossUploadRefused(
            f"{NO_DUPE_SEARCH} Not with -yyy (upload.yes_all): give --group-id, or run without -yyy, "
            "and with upload.yes_all off"
        )
    release.path = _release_path(response, options.path, source.site_code)
    _refuse_unplaceable(release.path, target)
    if claim_folder is not None and (refusal := await claim_folder(release.path)):
        raise CrossUploadRefused(refusal)
    files = _verify_release_files(response, release.path, target)
    release.torrent_files = SourceFiles(frozenset(files.kept), source.site_string)
    if note := left_out_note(files.left_out, of="the new torrent", not_in=f"{source.site_string}'s"):
        release.notes.append(note)
    _check_invisible_names(release.path, file_list(response["torrent"]), source)
    await _check_pieces(release, given, source)
    rule = target.TAG_RULES.sixteen_bit_above_48khz
    # Only a 16bit FLAC can break the rule, and no tracker's torrent says its sample rate: the files do.
    sixteen_bit = release.torrent["format"] == "FLAC" and release.torrent["encoding"] == "Lossless"
    if rule and sixteen_bit and (notice := sixteen_bit_notice(target.site_code, rule, _track_data(release))):
        if rule == "refused":
            raise CrossUploadRefused(notice)
        release.notes.append(notice)
    release.data.update(_target_form_fields(release, target))

    if release.torrent["media"] == "CD":
        try:
            await _check_logs(str(release.path))
        except click.Abort:
            raise CrossUploadRefused("the log check stopped it") from None

    release.tasks = _conversion_tasks(release, options, target.TAG_RULES)
    if not release.data["album_desc"]:
        release.data["album_desc"] = generate_description(_track_data(release), {"comment": None, "urls": []})
        release.notes.append(f"{source.site_string} has no album description: sending the tracklist from the tags")
    release.rehost = _images_to_rehost(release.data, source, target)
    await _check_lossy_approval(release, source, target)
    each = ", and after that of each conversion whose files differ in bit depth or sample rate" if release.tasks else ""
    check_hybrid_web(release, target, after=f"the upload{each}")
    return release


async def _source_response(item: int | Path, source: "BaseGazelleApi") -> tuple[dict[str, Any], Torrent | None]:
    """SOURCE's torrent answer, and the .torrent file read if the INPUT is one."""
    if isinstance(item, int):
        return await source.api_call("torrent", params={"id": item}), None
    try:
        torrent = Torrent.read(item)
    except TorfError as error:
        raise CrossUploadRefused(f"{item} is not a readable .torrent file ({error})") from None
    source_host = urlparse(source.tracker_url).hostname
    announce_hosts = {urlparse(url).hostname for tier in torrent.trackers for url in tier}
    # qBittorrent saves a .torrent without its announce URL (it keeps trackers elsewhere): its source flag, which
    # the tracker (and salmon's own torrents) set, then says whose it is.
    if not announce_hosts and torrent.source != source.site_string:
        raise CrossUploadRefused(f"{item} has no announce URL and no {source.site_string} source flag")
    if announce_hosts and source_host not in announce_hosts:
        raise CrossUploadRefused(f"{item} does not announce to {source.site_string}")
    return await source.api_call("torrent", params={"hash": torrent.infohash.upper()}), torrent


def _check_torrent(response: dict[str, Any], source: "BaseGazelleApi", target: "BaseGazelleApi") -> list[str]:
    """Stop on what TARGET has no value for, and say what the plan should show about the rest.

    A CD with no log or a log under 100, and a torrent SOURCE flags as trumpable or reported, go up as they are
    (RED and OPS accept them; DIC is assumed to), and the plan says so.

    Returns:
        The plan's notes about the torrent.

    Raises:
        CrossUploadRefused: Naming the value.
    """
    group, torrent = response["group"], response["torrent"]
    media, format_, encoding = torrent.get("media"), torrent.get("format"), torrent.get("encoding")
    target_media = _target_media(media, target)
    if target_media not in SOURCES.values() and target_media not in TRACKER_MEDIA[target.site_code].values():
        raise CrossUploadRefused(f"salmon does not know {target.site_string} has the media {media!r}")
    if format_ not in FORMATS.values() or encoding not in ENCODINGS:
        raise CrossUploadRefused(f"salmon does not cross-upload {format_} {encoding}")
    if format_ == "DSD" and (reason := dsd_refusal(target.site_string, target.TAG_RULES.takes_dsd)):
        raise CrossUploadRefused(reason)

    on_source = f"on {source.site_string}"
    notes = []
    if target_media != media:
        notes.append(f"media {media} {on_source} is {target_media} on {target.site_string}")
    if media == "CD":
        if not torrent.get("hasLog"):
            notes.append(f"a CD with no rip log {on_source}")
        else:
            # RED's answer has no checksum key (nor, presumably, DIC's): only OPS's says whether the checksum is good.
            checksum = ""
            if "logChecksum" in torrent:
                checksum = ", checksum good" if torrent["logChecksum"] else ", checksum missing or bad"
            notes.append(f"log score {torrent.get('logScore')} {on_source}{checksum}")
    notes += standing_notes(torrent, source)
    if group.get("vanityHouse"):
        notes.append(f"Vanity House {on_source}: sent to {target.site_string} without the flag")
    return notes


def standing_notes(torrent: dict[str, Any], source: "BaseGazelleApi") -> list[str]:
    """What the plan says about the torrent's standing on SOURCE: trumpable (and why), reported."""
    on_source = f"on {source.site_string}"
    notes = []
    if torrent.get("trumpable"):
        reasons = ", ".join(str(reason) for reason in torrent.get("trumpable_reasons") or [])
        notes.append(f"trumpable {on_source}{f': {reasons}' if reasons else ''}")
    if torrent.get("reported"):
        notes.append(f"reported {on_source}")
    return notes


def _target_form_fields(release: Release, target: "BaseGazelleApi") -> dict[str, str]:
    """The fields only TARGET's upload form has, as `up` sends them: DIC's sample rate for 24bit Lossless.

    The files are read for them only for a tracker that has some, and only a 24-bit torrent's: no tracker's own
    fields depend on the files of any other.

    Raises:
        CrossUploadRefused: If TARGET's form has no value that describes the files.
    """
    if type(target).upload_form_fields is BaseGazelleApi.upload_form_fields:
        return {}
    track_data = _track_data(release) if release.torrent["encoding"] == "24bit Lossless" else {}
    try:
        return target.upload_form_fields(_edition(release), track_data)
    except UploadRefusedError as error:
        raise CrossUploadRefused(str(error)) from None


def _target_media(media: Any, target: "BaseGazelleApi") -> Any:
    """The media as TARGET names it."""
    return TRACKER_MEDIA[target.site_code].get(media, media)


def compile_data(response: dict[str, Any], source: "BaseGazelleApi", target: "BaseGazelleApi") -> dict[str, Any]:
    """Give TARGET's upload form for SOURCE's torrent: the fork's form, field for field, but for what it stops on.

    The torrent description is the fork's: a header naming SOURCE, the uploader and the source torrent, then
    SOURCE's description, which keeps a salmon footer it already has: the header credits salmon, so none is added.
    Links to either tracker's site are taken out of the copied descriptions.

    Raises:
        CrossUploadRefused: If a value has no counterpart on TARGET.
    """
    group, torrent = response["group"], response["torrent"]
    artists = _artists(group, target)
    source_types = {value: name for name, value in source.release_types.items()}
    release_type = source_types.get(group.get("releaseType"))
    if release_type not in target.release_types:
        raise CrossUploadRefused(
            f"{target.site_string} has no release type {release_type or group.get('releaseType')!r}"
        )
    years = _years(group, torrent, source, target)

    sites = (source, target)
    description = without_tracker_links(_as_written(torrent.get("description") or "", source), sites).strip()
    album_desc = _as_written(group.get("bbBody") or group.get("wikiBBcode") or "", source)
    album_desc = without_tracker_links(album_desc, sites)
    # The group's label and catalogue number are the original release's: a remaster with none of its own sends none.
    original = _is_original_release(group, torrent)
    edition_label = torrent.get("remasterRecordLabel") or (group.get("recordLabel") if original else "") or ""
    edition_catno = torrent.get("remasterCatalogueNumber") or (group.get("catalogueNumber") if original else "") or ""

    return {
        "submit": True,
        "type": 0,
        "title": html.unescape(group["name"]),
        "artists[]": [name for name, _ in artists],
        "importance[]": [ARTIST_IMPORTANCES[role] for _, role in artists],
        "year": years["year"],
        "record_label": html.unescape(group.get("recordLabel") or ""),
        "catalogue_number": html.unescape(group.get("catalogueNumber") or ""),
        "releasetype": target.release_types[release_type],
        "remaster": True,
        "remaster_year": years["remaster_year"],
        "remaster_title": html.unescape(torrent.get("remasterTitle") or ""),
        "remaster_record_label": html.unescape(edition_label),
        "remaster_catalogue_number": html.unescape(edition_catno),
        "format": torrent["format"],
        "bitrate": torrent["encoding"],
        "other_bitrate": None,
        "vbr": "VBR" in torrent["encoding"],
        "media": _target_media(torrent["media"], target),
        "tags": ",".join(group.get("tags") or []),
        "image": html.unescape(group.get("wikiImage") or ""),
        "album_desc": album_desc.replace(_BROKEN_TRACKLIST_HEADER, _TRACKLIST_HEADER),
        # One blank line between the parts, and none for an empty description.
        "release_desc": "\n\n".join(part for part in (_source_header(torrent, source, target), description) if part),
        **({"scene": True} if torrent.get("scene") else {}),
        **unknown_year_marks(years),
    }


def _years(
    group: dict[str, Any], torrent: dict[str, Any], source: "BaseGazelleApi", target: "BaseGazelleApi"
) -> dict[str, Any]:
    """TARGET's year fields for SOURCE's torrent: the group's and the edition's year, or a mark for each unknown one.

    An original release (RED says so with remastered: false) takes the group's year. A year of 0 is one SOURCE files
    as unknown only when its form has the marks for it: elsewhere it is a year missing, and the release is refused.

    Raises:
        CrossUploadRefused: If a year is missing on SOURCE, or unknown and TARGET's form has no mark for it, or the
            edition has no year and no record label, catalogue number or title to tell it by.
    """
    group_year = group.get("year") or None
    edition_year = torrent.get("remasterYear") or (group_year if torrent.get("remastered") is False else None)
    if not source.TAKES_UNKNOWN_YEARS:
        if group_year is None:
            raise CrossUploadRefused(f"the group has no year on {source.site_string}")
        if edition_year is None:
            raise CrossUploadRefused(f"its edition is unknown on {source.site_string}")
    # An edition with no year and nothing else to tell it by (no label, catalogue number or title) is one nobody has
    # confirmed the tracker files a new upload in: refused, until someone does.
    if edition_year is None and not any(
        torrent.get(field) for field in ("remasterRecordLabel", "remasterCatalogueNumber", "remasterTitle")
    ):
        raise CrossUploadRefused(
            f"its edition on {source.site_string} has no year, record label, catalogue number or title"
        )
    try:
        return year_fields(target, {"year": edition_year, "group_year": group_year}, new_group=True)
    except UploadRefusedError as error:
        raise CrossUploadRefused(str(error)) from None


def _as_written(description: str, source: "BaseGazelleApi") -> str:
    """A description from SOURCE's API as it was written.

    RED's comes HTML-escaped (&#39;, &amp;, anything outside ASCII as a numeric entity), and DIC's is assumed to (no
    sample of it). OPS's is the text as written: unescaping it would turn a link's "&section=" into "§ion=".
    """
    return html.unescape(description) if source.site_code in ESCAPED_DESCRIPTIONS else description


def _is_original_release(group: dict[str, Any], torrent: dict[str, Any]) -> bool:
    """Whether the torrent is the group's original release: RED says so (remastered: false).

    OPS has no flag: it shows its original release as an edition of the group's year with no title.
    """
    if torrent.get("remastered") is not None:
        return not torrent["remastered"]
    return str(torrent.get("remasterYear")) == str(group.get("year")) and not torrent.get("remasterTitle")


def _source_header(torrent: dict[str, Any], source: "BaseGazelleApi", target: "BaseGazelleApi") -> str:
    """The fork's header: SOURCE to TARGET, who uploaded it there (linked to their profile), and its torrent."""
    name = html.unescape(torrent.get("username") or "the original uploader")
    uploader = f"[url={source.base_url}/user.php?id={torrent['userId']}]{name}[/url]" if torrent.get("userId") else name
    source_url = f"{source.base_url}/torrents.php?torrentid={torrent['id']}"
    return (
        f"[align=center][size=3][b]{source.site_code} → {target.site_code}[/b][/size]\n"
        f"[size=1]Original upload by {uploader} · [url={source_url}]View source torrent[/url]\n"
        f"Cross-uploaded with [url={UPSTREAM_URL}]smoked-salmon[/url] v{get_version()}[/size][/align]"
    )


def without_tracker_links(text: str, sites: tuple["BaseGazelleApi", ...]) -> str:
    """The description without its links to either tracker's site, which name SOURCE's pages and ids.

    A link keeps its text; a bare URL, or a link that is its own text, goes. A link with no scheme is one to the
    tracker's own pages (Gazelle's relative links): on TARGET it would point at TARGET's pages with SOURCE's ids,
    so it goes too, and so do Gazelle's tags that open the site's own pages by id. A user or rule tag keeps its
    text. Images are not links: they are left to the image rules.
    """

    def to_tracker(url: str) -> bool:
        url = url.strip().strip("\"'")
        return not urlparse(url).scheme or _tracker_of(url, sites) is not None

    def replace(match: re.Match[str]) -> str:
        if match["image"] is not None:
            return match[0]
        if match["target"] is not None:
            return without_tracker_links(match["text"], sites) if to_tracker(match["target"]) else match[0]
        if match["own_target"] is not None:
            return "" if to_tracker(match["own_target"]) else match[0]
        if match["open_target"] is not None:
            return "" if to_tracker(match["open_target"]) else match[0]
        if match["by_id"] is not None:
            return ""
        if match["by_name"] is not None:
            return match["name"]
        return "" if _tracker_of(match["url"], sites) is not None else match[0]

    return _LINK_TOKEN.sub(replace, text)


def _artists(group: dict[str, Any], target: "BaseGazelleApi") -> list[tuple[str, str]]:
    """The group's artists with their roles, in the form's order.

    Raises:
        CrossUploadRefused: On a role salmon does not know or TARGET does not have, or no artist at all.
    """
    music_info = group.get("musicInfo") or {}
    unknown = sorted(key for key, value in music_info.items() if value and key not in ARTIST_FIELDS)
    if unknown:
        raise CrossUploadRefused(f"salmon does not know the artist role {', '.join(unknown)}")
    artists = [
        (html.unescape(artist["name"]), role)
        for key, role in ARTIST_FIELDS.items()
        for artist in music_info.get(key) or []
    ]
    if not artists:
        raise CrossUploadRefused("the group has no artist")
    dropped = sorted({role for _, role in artists if role in target.unsupported_artist_roles})
    if dropped:
        raise CrossUploadRefused(f"{target.site_string} has no {', '.join(dropped)} role")
    return artists


def _release_path(response: dict[str, Any], path: str | None, source_code: str) -> Path:
    """Find the album folder, symlinks resolved: --path, else <the torrent's folder> in SOURCE's download_directory,
    else in the global one.

    The first folder there is wins: one whose files then aren't the torrent's is refused, and no other is tried.

    Raises:
        CrossUploadRefused: If the folder is not there, is named otherwise, or resolves out of where it must be.
    """
    name = html.unescape(response["torrent"].get("filePath") or "")
    if not name:
        raise CrossUploadRefused("it is a torrent of a single file, with no folder: not supported")
    if name in (".", "..") or "/" in name or "\\" in name:
        raise CrossUploadRefused(f"its folder name {name!r} is not a folder name")
    given = None if path is None else [Path(path).expanduser().resolve()]
    candidates = given or _folders_to_try(name, source_code)
    tried: list[str] = []
    for folder in candidates:
        if folder.name != name:
            raise CrossUploadRefused(f"the folder is {folder}, but the torrent's folder is named {name!r}")
        if folder.is_dir():
            return folder
        tried.append(str(folder))
    raise CrossUploadRefused(f"the files are not at {' or at '.join(tried)}: give the album folder with --path")


def _folders_to_try(name: str, source_code: str) -> Iterator[Path]:
    """Where the torrent's folder may be, without --path, each checked as it is reached.

    Raises:
        CrossUploadRefused: One resolves out of the directory it is looked for in.
    """
    # A dict, for SOURCE's first and the global one once when they are the same.
    roots = {
        Path(cfg.download_directory_for(source_code)).expanduser().resolve(): (
            f"tracker.{source_code.lower()}.download_directory"
        )
    }
    roots[Path(cfg.directory.download_directory).expanduser().resolve()] = "download_directory"
    for root, setting in roots.items():
        folder = (root / name).resolve()
        if folder.parent != root:
            raise CrossUploadRefused(f"{root / name} resolves to {folder}, outside {setting}")
        yield folder


def _verify_release_files(response: dict[str, Any], folder: Path, target: "BaseGazelleApi") -> FolderFiles:
    """Check the folder holds the torrent's files, the same paths with the same sizes, and what it holds besides.

    The new torrent is made from the torrent's files only, so a retagged or renamed file would change it, and one it
    doesn't list is left out of everything the run makes (cross_upload_files.decide).

    Returns:
        Which files the run takes from the folder, and which it leaves out.

    Raises:
        CrossUploadRefused: Naming the first differences.
    """
    expected = file_list(response["torrent"])
    if not expected:
        raise CrossUploadRefused("its file list could not be read")
    limit = target.TAG_RULES.max_path_length
    files = decide(expected, read_folder(folder), folder_name=folder.name, max_path_length=limit)
    if (refusal := files.refusal(folder, target.site_string)) is not None:
        raise CrossUploadRefused(refusal)
    return files


def _check_invisible_names(folder: Path, files: Iterable[str], source: "BaseGazelleApi") -> None:
    """Refuse a release whose folder, sub-folder or file names hold a character `clean_name` would change.

    The files are the ones the client seeds, so nothing is renamed: the torrent has to be fixed on SOURCE.

    Args:
        folder: The album folder, named as the torrent's folder.
        files: The torrent's file paths, relative to the album folder.

    Raises:
        CrossUploadRefused: Listing the names and their characters first.
    """
    offending: list[tuple[str, list[str]]] = []
    if chars := invisible_chars(folder.name):
        offending.append((folder.name, chars))
    seen: set[str] = set()
    for file in files:
        parts = file.split("/")
        for depth in range(1, len(parts) + 1):
            relative = "/".join(parts[:depth])
            if relative in seen:
                continue
            seen.add(relative)
            if chars := invisible_chars(parts[depth - 1]):
                offending.append((f"{folder.name}/{relative}", chars))
    if not offending:
        return
    click.secho("These names hold invisible or unusual Unicode characters:", fg="red", bold=True)
    for name, chars in offending:
        click.echo(f" >> {show_invisible(name)}")
        for char in chars:
            click.echo(f"      {char}")
    raise CrossUploadRefused(
        f"{len(offending)} name(s) hold invisible Unicode characters: fix the torrent on {source.site_string} first"
    )


async def _check_pieces(release: Release, given: Torrent | None, source: "BaseGazelleApi") -> None:
    """Check the files against the source torrent's pieces: a download in progress has every file at its full size.

    Args:
        given: The .torrent file the INPUT is, if it is one. Otherwise SOURCE's is downloaded, once.

    Raises:
        CrossUploadRefused: If the torrent cannot be had or read, or pieces differ and the user does not go on.
        RequestError: If SOURCE could not be read.
    """
    torrent = given
    if torrent is None:
        if source.site_code == "DIC":
            # Where DIC's .torrent downloads from is not known: no DIC answer or page has been seen.
            release.notes.append(f"files checked by size only: give the {source.site_string} .torrent to check pieces")
            return
        torrent = await _download_torrent(release.response, source)
    started = monotonic()

    def checking() -> tuple[int, TorfError | None]:
        differing: set[int] = set()
        failure: list[TorfError] = []

        def progress(_torrent, _path, done, total, index, _hash, error) -> bool | None:
            if isinstance(error, VerifyContentError):
                differing.add(index)
            elif error is not None:
                failure.append(error)
                return True  # Stops the check
            # A small album is checked within the second, without a progress line.
            if monotonic() - started >= 1:
                click.echo(f"\rChecking pieces: {done} of {total}", nl=False)
            return None

        torrent.verify(str(release.path), callback=progress, interval=0.5)
        if monotonic() - started >= 1:
            click.echo()
        return len(differing), failure[0] if failure else None

    differing, failure = await anyio.to_thread.run_sync(checking)
    if failure is not None:
        raise CrossUploadRefused(f"its pieces could not be checked ({failure})")
    if not differing:
        return
    differ = f"{differing} of {torrent.pieces} pieces differ from the {source.site_string} torrent"
    click.secho(f"{differ}: is the download complete?", fg="yellow", bold=True)
    if await interaction.assume_defaults() or not await interaction.confirm(
        click.style("Cross-upload it anyway?", fg="magenta"), default=False
    ):
        raise CrossUploadRefused(differ)
    release.notes.append(f"{differ}: going anyway")


async def _download_torrent(response: dict[str, Any], source: "BaseGazelleApi") -> Torrent:
    """SOURCE's .torrent of the torrent in its answer, with one GET, and never with a freeleech token.

    Raises:
        CrossUploadRefused: If SOURCE gives something else, or another torrent's.
        RequestError: If SOURCE could not be read.
    """
    torrent_id = response["torrent"]["id"]
    # Measured on RED and OPS: each one's API gives the .torrent for the API key, and its download page for the
    # session cookie. RED's download page answers the API key with a 401, and the passkey alone with its login page.
    if source.api_key:
        url, params = f"{source.base_url}/ajax.php", {"action": "download", "id": torrent_id}
    else:
        # The site's own download link.
        await source.ensure_authenticated()
        url = f"{source.base_url}/torrents.php"
        params = {"action": "download", "id": torrent_id, "torrent_pass": source.passkey}
    try:
        answer = await source._request(
            "GET", url, params=params, timeout_secs=30, prefer_api_key=bool(source.api_key), binary=True
        )
    except LoginError:
        raise CrossUploadRefused(
            f"{source.site_string} did not give its .torrent: give the .torrent file as INPUT"
        ) from None
    try:
        torrent = Torrent.read_stream(answer.content)
    except TorfError:
        # Its text could hold the passkey: it is not shown.
        raise CrossUploadRefused(f"what {source.site_string} gave for its .torrent is not one") from None
    if not _is_the_torrent(torrent, response["torrent"]):
        raise CrossUploadRefused(f"the .torrent {source.site_string} gave is not this torrent's")
    return torrent


def _is_the_torrent(torrent: Torrent, answer: dict[str, Any]) -> bool:
    """Whether a .torrent is the one SOURCE's answer is about: the same infohash, or else the same files."""
    if answer.get("infoHash"):
        return str(answer["infoHash"]).upper() == torrent.infohash.upper()
    files = {unicodedata.normalize("NFC", "/".join(file.parts[1:])): file.size for file in torrent.files}
    return torrent.name == html.unescape(answer.get("filePath") or "") and files == file_list(answer)


def _track_data(release: Release) -> dict[str, Any]:
    """The files' audio info and tags, read once (read only).

    Raises:
        CrossUploadRefused: A file could not be read.
    """
    if not release.track_data:
        path = str(release.path)
        try:
            audio_info = gather_audio_info(path)
        except UploadError as error:
            raise CrossUploadRefused(f"its files could not be read ({error})") from None
        release.track_data = concat_track_data(gather_tags(path), audio_info)
    return release.track_data


def _conversion_tasks(release: Release, options: CrossUploadOptions, rules: TagRules) -> list[dict[str, Any]]:
    """The conversions asked for, as the tasks `up` makes for this source, in the order `up` offers them.

    A kind of ``conversions`` that this FLAC cannot give is skipped, with a note in the plan. `rules` are the target's,
    for the conversions it takes.

    Raises:
        CrossUploadRefused: If one is asked for and the source is not a FLAC, or --downconvert is asked for and
            the FLAC has no lossless downconversion.
    """
    if not (options.transcodes or options.downconvert or options.all_formats or options.conversions):
        return []
    if release.torrent["format"] != "FLAC":
        raise CrossUploadRefused("only a FLAC can be transcoded or downconverted")
    rls_data = {"encoding": release.torrent["encoding"], "source": release.torrent["media"]}
    offered = get_downconversion_options(rls_data, _track_data(release), rules=rules)
    offered_kinds = {conversion_kind(option) for option in offered}
    skipped = [
        f"No {kind} conversion of this FLAC: skipped" for kind in options.conversions if kind not in offered_kinds
    ]
    if options.all_formats:
        release.notes.extend(skipped)
        return offered
    lossless = [option for option in offered if option["action"] == "downconvert"]
    if options.downconvert and not lossless:
        mixed = len({track["sample rate"] for track in _track_data(release).values()}) > 1
        if mixed and release.torrent["media"] != "WEB":
            raise CrossUploadRefused("--downconvert: the files have different sample rates")
        raise CrossUploadRefused("--downconvert: there is no lossless downconversion of this FLAC")
    release.notes.extend(skipped)
    kinds = set(options.conversions) | set(options.transcodes)
    if options.downconvert:
        kinds |= {conversion_kind(option) for option in lossless}
    return [option for option in offered if conversion_kind(option) in kinds]


def _tracker_of(url: str, sites: tuple["BaseGazelleApi", ...]) -> str | None:
    """The tracker whose site or image host serves url, or None: one of sites by its origin, or by its hosts."""
    for site in sites:
        if _same_origin(url, site.base_url):
            return site.site_code
    host = (urlparse(url).hostname or "").lower()
    for code, hosts in TRACKER_HOSTS.items():
        if any(host == known or host.endswith(f".{known}") for known in hosts):
            return code
    return None


def _shows_on(tracker: str, target: str) -> bool:
    """Whether an image on tracker's own host shows on target's pages, as its bare URL (cover and descriptions)."""
    if tracker == target:
        return True
    rules = HOST_RULES.get(TRACKER_IMAGE_HOSTS.get(tracker, ""))
    return rules is not None and (rules.displays_on is None or target.lower() in rules.displays_on)


def _bare(url: str) -> str:
    """The URL without its query, fragment or user info: a URL RED signs carries the viewer's key and user id."""
    parsed = urlparse(url)
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return parsed._replace(netloc=netloc, query="", fragment="").geturl()


def _images(data: dict[str, Any]) -> list[tuple[str, str]]:
    """Every image the form shows: (field, URL), the cover first."""
    found = [("image", data["image"])] if data.get("image") else []
    for field_name in ("album_desc", "release_desc"):
        for match in _IMAGE_TAG.finditer(data.get(field_name) or ""):
            found.append((field_name, match[1] or match[2]))
    return found


def _images_to_rehost(
    data: dict[str, Any], source: "BaseGazelleApi", target: "BaseGazelleApi"
) -> list[tuple[str, str]]:
    """Decide what happens to each tracker image.

    An image on a host that is no tracker's stays as it is. One on a tracker's host that TARGET shows goes as
    its bare URL (rewritten in data here). One on SOURCE's own site that TARGET cannot show is rehosted.

    Returns:
        The (field, URL) of each image to rehost, in order.

    Raises:
        CrossUploadRefused: For an image no client can fetch, or too many to rehost.
    """
    rehost: list[tuple[str, str]] = []
    for field_name, url in _images(data):
        tracker = _tracker_of(url, (source, target))
        if tracker is None:
            continue
        if _shows_on(tracker, target.site_code):
            data[field_name] = data[field_name].replace(url, _bare(url))
            continue
        if tracker != source.site_code or not _same_origin(url, source.base_url):
            raise CrossUploadRefused(
                f"it shows an image on {urlparse(url).hostname}, which {target.site_string} cannot show"
            )
        rehost.append((field_name, url))
    if len({url for _, url in rehost}) > MAX_REHOSTED_IMAGES:
        raise CrossUploadRefused(f"more than {MAX_REHOSTED_IMAGES} images would need rehosting")
    return rehost


def _same_origin(url: str, base_url: str) -> bool:
    left, right = urlparse(url), urlparse(base_url)
    return (left.scheme, left.hostname, left.port) == (right.scheme, right.hostname, right.port)


async def _check_lossy_approval(release: Release, source: "BaseGazelleApi", target: "BaseGazelleApi") -> None:
    """Decide whether TARGET gets a lossy report after the upload: SOURCE's lossy approval does not carry over.

    Approved on SOURCE (lossy master or lossy WEB): the report goes, with the user's comment if they give one.
    Unknown: the user is asked, and no report goes by default. A cross-upload makes no spectrals: when the torrent
    description shows some, the comment says so by default; otherwise the user is told the report should say where
    TARGET's staff can check.
    """
    page = f"{source.base_url}/torrents.php?torrentid={release.torrent['id']}"
    approved = await _lossy_approval(release, source)
    if approved is None:
        click.secho(
            f"Could not tell whether {source.site_string} approved torrent {release.torrent['id']} as lossy master or "
            f"lossy WEB.",
            fg="yellow",
        )
        if await interaction.assume_defaults():
            click.secho(
                f"Not reporting it as lossy on {target.site_string}: check {page}, and if it is approved, report the "
                f"new torrent on {target.site_string} by hand.",
                fg="yellow",
            )
            release.notes.append(f"lossy approval unknown on {source.site_string}: no lossy report, check {page}")
            return
        approved = await interaction.confirm(
            click.style(f"Report it as lossy on {target.site_string} after the upload?", fg="magenta"), default=False
        )
    if not approved:
        return
    spectrals = _shows_spectrals(release.data["release_desc"])
    if not spectrals:
        click.secho(
            f"The torrent description shows no spectrals, so the lossy report on {target.site_string} should say "
            "where its staff can check the files.",
            fg="yellow",
        )
    comment = SPECTRALS_COMMENT if spectrals else ""
    if not await interaction.assume_defaults():
        comment = await interaction.prompt(
            click.style(
                f"Comment for the lossy report on {target.site_string} (it already links the torrent on "
                f"{source.site_string})",
                fg="cyan",
                bold=True,
            ),
            default=comment,
            show_default=spectrals,
        )
    note = f"Approved as lossy on {source.site_string}: {page}"
    release.lossy_report = f"{comment}\n\n{note}" if comment else note
    then = (
        f"a lossy report goes to {target.site_string} after the upload"
        if target.has_session_cookie
        # report_lossy_master prints it instead.
        else f"with no session cookie, no lossy report is sent to {target.site_string}: each one is printed after its "
        "upload, to file by hand"
    )
    release.notes.append(f"approved as lossy on {source.site_string}: {then}")


def check_hybrid_web(release: Release, target: "BaseGazelleApi", *, after: str) -> None:
    """Keep the note of the approval report TARGET wants for a hybrid WEB release, and say in the plan that it goes
    after `after` (printed instead, without a session cookie). Reads the files only for a tracker that wants one."""
    rules, media = target.TAG_RULES, release.data["media"]
    if not wants_hybrid_note(rules, media):
        return
    release.hybrid_note = hybrid_web_note(rules, media, _track_data(release))
    if release.hybrid_note is None:
        return
    then = (
        f"an approval report goes to {target.site_string} after {after}"
        if target.has_session_cookie
        # report_lossy_master prints it instead.
        else f"with no session cookie, no approval report is sent to {target.site_string}: it is printed after "
        f"{after}, to file by hand"
    )
    release.notes.append(f"a hybrid WEB release: {then}")


def _shows_spectrals(description: str) -> bool:
    """Whether a torrent description shows spectrals: it names them and has an image."""
    return "spectral" in description.lower() and _IMAGE_TAG.search(description) is not None


async def _lossy_approval(release: Release, source: "BaseGazelleApi") -> bool | None:
    """Whether SOURCE approved the torrent as lossy master or lossy WEB, or None when it cannot be told."""
    torrent = release.torrent
    keys = ("lossyMasterApproved", "lossyWebApproved")
    if any(key in torrent for key in keys):
        return any(torrent.get(key) for key in keys)
    if source.site_code != "OPS" or not source.has_session_cookie:
        return None
    # OPS's API does not say: its group page does, as a label on the torrent's row. The page holds the
    # user's passkey and authkey: it is only parsed, never printed or kept.
    try:
        page = await source._request("GET", f"{source.base_url}/torrents.php", params={"id": release.group["id"]})
    except RequestFailedError:
        # An answer about this group: no page to read the label from. Any other failure is SOURCE's own and
        # stops the run.
        return None
    return lossy_label(page.text, int(torrent["id"]))


def lossy_label(page: str, torrent_id: int) -> bool | None:
    """Whether the group page labels the torrent's row lossy master or lossy WEB approved; None without the row."""
    try:
        row = BeautifulSoup(page, "lxml").find("tr", id=f"torrent{torrent_id}")
    except Exception:
        return None
    if row is None or "torrent_row" not in (row.get("class") or []):
        return None
    for tag in row.find_all(True):
        classes = tag.get("class") or []
        title = str(tag.get("title") or "").strip().lower()
        if any(name in classes for name in _LOSSY_CLASSES) or title in _LOSSY_TITLES:
            return True
        if tag.name == "strong" and tag.get_text(strip=True).lower() in _LOSSY_TITLES:
            return True
    return False


def most_requests(
    release: Release, source: "BaseGazelleApi", target: "BaseGazelleApi", group_id: int | None
) -> tuple[int, int, int]:
    """The most requests uploading one release can send, retries aside: GETs and POSTs to TARGET, GETs to SOURCE.

    TARGET's index call, once per run, is not counted. SOURCE's GETs are its images to fetch, and the call for its
    image host's credentials when it signs its images, sent at most once per run.
    """
    data = release.data
    uploads = 1 + len(release.tasks)
    if group_id is not None:
        gets = 1  # The group, to confirm it
    else:
        gets = len(_searchstrs(data)) + 1  # The search, and a group pasted at the prompt
        if cfg.upload.requests.check_recent_uploads and target.has_session_cookie:
            gets += LOG_MAX_PAGES  # The pages of the site log, read when the search finds nothing
    gets += 1  # The group, for the editions it holds, when the upload goes into one
    # A CD FLAC's logs, compared with those of the group's CD FLACs (#1228).
    gets += most_rip_log_requests(release.torrent.get("media"), release.torrent.get("format"), target)
    if release.tasks:
        gets += 1  # The group, for the formats it already has
    upload_gets, posts = upload_requests(uploads, target, reports=most_reports(release, target, with_flac=True))
    gets += upload_gets
    source_gets = len({url for _, url in release.rehost})
    if source_gets and source.SIGNED_IMAGES:
        source_gets += 1  # The call for the image host's credentials
    return gets, posts, source_gets


def reported(release: Release) -> bool:
    """Whether the release's uploads may be reported after they go up: as lossy, or as a hybrid WEB release."""
    return release.lossy_report is not None or release.hybrid_note is not None


def most_reports(release: Release, target: "BaseGazelleApi", *, with_flac: bool) -> int:
    """The most approval reports the release's uploads to TARGET can bring: its conversions', and its FLAC's when
    `with_flac` (it is uploaded too)."""
    conversions = len(release.tasks)
    if reported(release):
        return conversions + with_flac
    # A conversion is reported on its own files: one an earlier run left, which transcode_folder takes as finished by
    # its names, can differ in rate where this FLAC does not.
    if wants_hybrid_note(target.TAG_RULES, release.data["media"]):
        return conversions
    return 0


def upload_requests(uploads: int, target: "BaseGazelleApi", *, reports: int) -> tuple[int, int]:
    """The most GETs and POSTs this many uploads to TARGET can send, retries aside, with `reports` approval reports
    among them.

    A report needs a session cookie: without one none is sent.
    """
    gets = 0
    if not target.api_key:
        # Without an API key an upload goes through the upload page (DIC's always), which redirects to the new
        # torrent's page.
        gets += uploads
        if target.site_code == "RED":
            gets += uploads  # RED's upload page, which an upload into an existing group fills its form from
    gets += 2  # Looking up an upload whose answer was lost (then the run stops)
    posts = uploads
    if target.has_session_cookie:
        posts += reports  # Each report, never sent again
        gets += 2 * reports  # The pages each redirects to
    return gets, posts


def _searchstrs(data: dict[str, Any]) -> list[str]:
    """What `up` searches TARGET for: the main artists with the title, and the catalogue number."""
    main = [
        (name, "main")
        for name, importance in zip(data["artists[]"], data["importance[]"], strict=True)
        if importance == ARTIST_IMPORTANCES["main"]
    ]
    return generate_dupe_check_searchstrs(main, data["title"], data["remaster_catalogue_number"])


def shown_year(year: Any) -> str:
    """A year as the plan shows it: an unknown one (none, or RED's 0) as "unknown"."""
    return str(year) if year else "unknown"


def _print_plan(
    releases: list[Release], source: "BaseGazelleApi", target: "BaseGazelleApi", group_id: int | None
) -> None:
    click.secho(f"\nThe plan: {source.site_string} to {target.site_string}", fg="cyan", bold=True)
    for number, release in enumerate(releases, 1):
        data, torrent = release.data, release.torrent
        artists = ", ".join(data["artists[]"][:3]) + (" ..." if len(data["artists[]"]) > 3 else "")
        formats = [f"{data['format']} {data['bitrate']}", *(task["name"] for task in release.tasks)]
        # The dupe check finds the group on the group's year: say it when the edition's differs.
        years = shown_year(data["remaster_year"])
        if str(data["year"] or "") != str(data["remaster_year"] or ""):
            years = f"group {shown_year(data['year'])}, edition {shown_year(data['remaster_year'])}"
        click.echo(f"{number}. {artists} - {data['title']} ({years}), {data['media']}")
        click.echo(f"   from {source.base_url}/torrents.php?torrentid={torrent['id']}")
        click.echo(f"   files: {release.path}")
        if dest := placement.destination(str(release.path), target.site_code):
            click.echo(f"   to: {dest}")
        click.echo(f"   uploads: {', '.join(formats)}")
        gets, posts, source_gets = most_requests(release, source, target, group_id)
        images = len({url for _, url in release.rehost})
        if images:
            click.echo(f"   images to rehost: {images}, each fetched once from {source.site_string}")
        for note in release.notes:
            click.echo(f"   {note}")
        # The reads of SOURCE done so far are not counted: only the images still to fetch, and the call for its
        # image host's credentials, are.
        if not source_gets:
            source_line = f"no more GET to {source.site_string}"
        elif source_gets > images:
            source_line = f"{images} image GET and {source_gets - images} imgauth GET to {source.site_string}"
        else:
            source_line = f"{images} image GET to {source.site_string}"
        click.echo(f"   at most {gets} GET and {posts} POST to {target.site_string}, {source_line}")
    if cfg.upload.torrent_name_normalization not in ("", "none"):
        click.secho(
            "torrent_name_normalization is not applied to the cross-uploaded torrent: it names the files as they are "
            "on disk, so it seeds from them. The conversions made with it are normalized as usual.",
            fg="yellow",
        )


def _refuse_unplaceable(path: Path, target: "BaseGazelleApi") -> None:
    """Refuse a release whose folder in TARGET's directory salmon would never make, before any request to TARGET:
    its dupe search and its images' rehost would otherwise go out for a torrent that is never uploaded.

    The placement checks again, for a folder that appears meanwhile, and for one another release of the run made.

    Raises:
        PlacementDeclined: A folder is there already, none may be made there, or salmon could not make one.
    """
    if (dest := placement.destination(str(path), target.site_code)) is None:
        return
    # As the placement refuses it, the release's own folder included: TARGET's directory may be inside it.
    if (reason := placement.never_placed(dest) or placement.overlap(dest, str(path))) is not None:
        raise PlacementDeclined(f"Not using {dest}: {reason}.")
    if os.path.lexists(dest):  # Not Path.exists, which raises for a directory salmon may not read
        raise PlacementDeclined(placement.exists_refusal(dest))
    # TARGET's directory need not exist yet (the config takes one that doesn't): it is made with the folder.
    if (reason := placement.creation_refusal(os.path.dirname(dest))) is not None:
        raise PlacementDeclined(f"Not using {dest}: it can't be made, as {reason}.")


# Phase D: TARGET.


async def _upload(
    release: Release,
    source: "BaseGazelleApi",
    target: "BaseGazelleApi",
    seedbox: UploadManager,
    uploaded: list[str],
    *,
    group_id: int | None,
    placed: PlacedFolders,
) -> None:
    """Dupe-check one release on TARGET, upload it, then its conversions. Adds each URL to uploaded.

    The torrent is made and seeded from the release's folder in TARGET's directory (``placed``). The release's own
    folder is only read, also for its conversions, and never written to.

    Raises:
        PlacementDeclined: Its folder in TARGET's directory was declined, before its upload: to skip the release.
        RequestError, UploadError, click.Abort, CrossUploadRefused: To stop the run.
    """
    data = dict(release.data)
    click.secho(f"\nCross-uploading {data['title']} to {target.site_string}", fg="cyan", bold=True)
    edition = _edition(release)
    # Its logs, compared with those of the group's CD FLACs at the group question (#1228).
    torrent = release.torrent
    media, fmt = torrent.get("media"), torrent.get("format")
    rip_logs = await rip_log_check_for(str(release.path), media, fmt, uploads_flac=True, skip_log_check=False)
    if group_id is not None:
        confirmed = await _confirm_group_id(
            target, group_id, [], offer_deletion=False, release=edition, rip_logs=rip_logs
        )
        group_id = group_id if confirmed else None
    else:
        group_id = await check_existing_group(
            target, _searchstrs(data), offer_deletion=False, our_title=data["title"], release=edition, rip_logs=rip_logs
        )
    existing_group = group_id is not None
    if group_id is not None:
        edition = await _held_edition(target, group_id, edition, data)

    await _rehost_images(data, release.rehost, source, target)
    _refuse_secrets(data, source)
    if group_id is not None:
        data["groupid"] = group_id

    await target.ensure_authenticated()
    taken = None if release.torrent_files is None else release.torrent_files.paths
    folder = await placed.place(str(release.path), target.site_code, files=taken)
    torrent_path, torrent = generate_torrent(target, folder, normalize=False, files=taken)
    files = await compile_files(folder, torrent, {"source": release.torrent["media"]}, files=taken)
    if not dryrun.active():
        click.secho(f"Uploading {release.path.name} to {target.site_string}...", fg="yellow")
    torrent_id, group_id = await target.upload(dict(data), files)
    if reported(release):
        # Sent once; a report TARGET does not take is printed for reporting by hand, and the upload stands.
        comment = approval_comment(release.hybrid_note, release.lossy_report)
        await report_lossy_master(target, torrent_id, None, None, data["media"], comment)
    url = finish_upload(target, folder, torrent_id, torrent_path, torrent, data["format"], seedbox, copy_folder=False)
    uploaded.append(url)
    seeded_in = Path(folder).resolve().parent
    if seedbox.tasks and seeded_in != Path(cfg.download_directory_for(target.site_code)).resolve():
        click.secho(
            f"The files are in {seeded_in}: check that the seedbox's torrent client seeds from there.",
            fg="yellow",
        )

    if not release.tasks:
        return
    if not group_id:
        # Conversions sent with no group id would each start a new group beside this one, as in up.
        click.secho(f"\nNo group id came back for {url}: its conversions are not uploaded.", fg="yellow")
        return
    await _upload_conversions(
        release,
        target,
        group_id,
        torrent_id,
        url,
        existing_group,
        seedbox,
        uploaded,
        edition=edition,
        flac_uploaded=True,
        placed=placed,
    )


def _edition(release: Release) -> dict[str, Any]:
    """The release as master's dupe check and converters take it: artists with roles, edition, media, format."""
    data = release.data
    roles = {importance: role for role, importance in ARTIST_IMPORTANCES.items()}
    return {
        "artists": [
            (name, roles[importance]) for name, importance in zip(data["artists[]"], data["importance[]"], strict=True)
        ],
        "title": data["title"],
        # The edition's year, as up's metadata has it; group_year is the original release's.
        "year": data["remaster_year"],
        "group_year": data["year"],
        "edition_title": data["remaster_title"] or None,
        "label": data["remaster_record_label"],
        "catno": data["remaster_catalogue_number"],
        "source": data["media"],
        "format": data["format"],
        "encoding": data["bitrate"],
        "encoding_vbr": data["vbr"],
        "scene": bool(data.get("scene")),
        "urls": [],
    }


async def _rehost_images(
    data: dict[str, Any], rehost: list[tuple[str, str]], source: "BaseGazelleApi", target: "BaseGazelleApi"
) -> None:
    """Fetch each SOURCE image TARGET cannot show through SOURCE's client, upload it to TARGET's host, swap the URL.

    Each URL is fetched once, even when it is both the cover and a description image going to two hosts. A SOURCE
    whose image host signs its images (RED's) is asked for its credentials first, once per run.

    Raises:
        CrossUploadRefused: If a fetch or an upload fails, or a host gives no usable URL.
    """
    images: dict[str, tuple[bytes, str]] = {}
    new_urls: dict[tuple[str, str], str] = {}
    # Every image to rehost is on SOURCE's own site (_images_to_rehost).
    signature = await _source_image_auth(source) if rehost else {}
    for field_name, url in rehost:
        host = (
            cfg.image.host_for(target.site_code, "cover_uploader")
            if field_name == "image"
            else image_host_for_tracker(target.site_code)
        )
        if url not in images:
            images[url] = await _fetch_source_image(url, source, signature)
        key = (host, url)
        if key not in new_urls:
            new_urls[key] = await _upload_image(*images[url], _bare(url), target, host)
        data[field_name] = data[field_name].replace(url, new_urls[key])


async def _source_image_auth(source: "BaseGazelleApi") -> dict[str, str]:
    """The credentials SOURCE's image host takes, as query parameters: {} with no request for one that takes none.

    Raises:
        CrossUploadRefused: If SOURCE does not give them.
    """
    try:
        return await source.image_auth()
    except RequestError as error:
        raise CrossUploadRefused(
            f"could not fetch its images from {source.site_string}: {str(error) or type(error).__name__}"
        ) from None


async def _fetch_source_image(url: str, source: "BaseGazelleApi", signature: dict[str, str]) -> tuple[bytes, str]:
    """Fetch an image from SOURCE's own site through SOURCE's client: its content and its file suffix.

    Args:
        signature: The credentials SOURCE's image host takes, from _source_image_auth: added to the URL, in place
            of any query it has.

    Raises:
        CrossUploadRefused: If it is not on SOURCE's site, cannot be fetched, or is not an image.
    """
    shown = _bare(url)
    if not _same_origin(url, source.base_url):
        raise CrossUploadRefused(f"{shown} is not on {source.site_string}'s own site")
    click.secho(f"Fetching {shown} from {source.site_string}...", fg="yellow")
    try:
        # Through SOURCE's client: its rate limit, retries and redirect rules, and its credentials only ever
        # go to its own site. A signed URL needs no session cookie: it goes with the API key when there is one.
        response = await source._request(
            "GET",
            urlparse(url)._replace(query="").geturl() if signature else url,
            params=signature or None,
            timeout_secs=30,
            prefer_api_key=bool(signature) or not source.has_session_cookie,
            needs_authkey=False,
            binary=True,
        )
    except RequestError as error:
        raise CrossUploadRefused(f"could not fetch {shown} ({type(error).__name__})") from None
    suffix = next((ext for magic, ext in _IMAGE_MAGIC.items() if response.content.startswith(magic)), None)
    if suffix is None and response.content[:4] == b"RIFF" and response.content[8:12] == b"WEBP":
        suffix = ".webp"
    if suffix is None:
        raise CrossUploadRefused(f"{shown} is not an image")
    return response.content, suffix


async def _upload_image(content: bytes, suffix: str, shown: str, target: "BaseGazelleApi", host: str) -> str:
    """Upload an image fetched from SOURCE (shown as its bare URL) to one of TARGET's hosts, and give its URL.

    Raises:
        CrossUploadRefused: If the upload fails or the host gives no usable URL.
    """
    click.secho(f"Rehosting {shown} to {host}...", fg="yellow")
    with TemporaryDirectory() as directory:
        image_path = Path(directory) / f"image{suffix}"
        await anyio.Path(image_path).write_bytes(content)
        if dryrun.active():
            dryrun.say(f"not uploading {shown} to {host}.")
            return dryrun.image_url(str(image_path), host)
        try:
            async with red_api_for_covers(target, host) as red_api:
                uploader = red_images.ImageUploader(red_api) if host == "red" else HOSTS[host].ImageUploader()
                new_url, _ = await uploader.upload_file(str(image_path))
        except (ImageUploadFailed, ValueError) as error:
            raise CrossUploadRefused(f"could not upload {shown} to {host}: {error}") from None
    parsed = urlparse(new_url or "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise CrossUploadRefused(f"{host} gave no usable URL for {shown}")
    return new_url


def _refuse_secrets(data: dict[str, Any], source: "BaseGazelleApi") -> None:
    """Make sure nothing in the form carries one of SOURCE's secrets (session, API key, authkey, passkey).

    Raises:
        CrossUploadRefused: Without naming the secret.
    """
    secrets = [secret for secret in source._secrets() if secret and len(secret) >= 8]
    for name, value in data.items():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and any(secret in item for secret in secrets):
                raise CrossUploadRefused(f"the {name} field would carry a {source.site_string} credential")


async def _held_edition(
    target: "BaseGazelleApi", group_id: int, edition: dict[str, Any], data: dict[str, Any]
) -> dict[str, Any]:
    """edition, or TARGET's wording of it in group_id written into data, for the FLAC and its conversions.

    Raises:
        CrossUploadRefused: If TARGET's Do-Not-Upload list forbids its wording.
    """
    held = await edition_in_group(target, group_id, edition)
    if held is edition:
        return edition
    data.update(
        remaster_title=held["edition_title"],
        remaster_record_label=held["label"],
        remaster_catalogue_number=held["catno"],
    )
    # The source's fields passed the list; TARGET's wording (its edition title, a label's words) may not.
    if reason := do_not_upload_reason(target.site_code, Candidate.from_form(data)):
        raise CrossUploadRefused(reason)
    return held


async def _upload_conversions(
    release: Release,
    target: "BaseGazelleApi",
    group_id: int,
    torrent_id: int,
    url: str,
    existing_group: bool,
    seedbox: UploadManager,
    uploaded: list[str],
    *,
    edition: dict[str, Any],
    flac_uploaded: bool,
    placed: PlacedFolders,
) -> None:
    """Upload the conversions asked for that the group does not have yet, with master's converters and forms.

    `flac_uploaded`: this run sent the FLAC the conversions are made from (see held_formats).
    """
    tasks = release.tasks
    if existing_group:
        group = await target.torrentgroup(group_id)
        formats = {task["name"]: downconversion_format(task) for task in tasks}
        held = held_formats(group, edition, {"id": torrent_id}, formats, same_edition=flac_uploaded)
        for name in sorted(held):
            click.secho(f"Not uploading {name}: the group already has it in this edition.", fg="yellow")
        tasks = [task for task in tasks if task["name"] not in held]
    if not tasks:
        return
    await execute_downconversion_tasks(
        tasks,
        str(release.path),
        target,
        group_id,
        edition,
        cover_url=None,
        track_data=_track_data(release),
        hybrid=False,
        # As `up` does, each conversion of a torrent reported as lossy is reported too, quoting that report.
        lossy_master=release.lossy_report is not None,
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=release.lossy_report,
        request_id=None,
        source_url=None,
        seedbox_uploader=seedbox,
        source=release.torrent["media"],
        base_url=url,
        uploaded=uploaded,
        # The limit the album folder was held to: a cross-upload goes to TARGET alone.
        max_path_length=target.TAG_RULES.max_path_length,
        placed=placed,
        files=release.torrent_files,
    )
