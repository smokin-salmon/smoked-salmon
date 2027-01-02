import os
import platform
import shutil
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import asyncclick as click

import salmon.trackers
from salmon import cfg, dryrun, interaction
from salmon.checks import mqa_test
from salmon.checks.provenance import gather_provenance
from salmon.checks.source import DetectedSource, detect_source
from salmon.checks.upconverts import upload_upconvert_test
from salmon.common import commandgroup, get_audio_files
from salmon.common.files import AlbumPath
from salmon.common.strings import numeric_id
from salmon.config.validations import CONVERSION_KINDS
from salmon.constants import SOURCES, TAG_ENCODINGS
from salmon.converter.alac import convert_alac
from salmon.converter.conversions import conversion_of
from salmon.errors import (
    AbortAndDeleteFolder,
    DryRunRefused,
    PickOtherResults,
    RequestError,
    SkipTracker,
    UploadOnlyMissing,
)
from salmon.placement import PlacedFolders, data_directory_refusal
from salmon.tagger import (
    validate_encoding,
    validate_source,
)
from salmon.tagger.audio_info import (
    check_hybrid,
    gather_audio_info,
)
from salmon.tagger.foldername import files_only_in, remove_source_folder
from salmon.tagger.metadata import MetadataSearch, get_metadata, pick_metadata
from salmon.tagger.pre_data import construct_rls_data
from salmon.tagger.review import suggest_release_type
from salmon.tagger.sources import without_tracking
from salmon.tagger.tags import gather_tags, standardize_tags
from salmon.trackers.base import tag_rules
from salmon.trackers.connection import print_certificate_hint
from salmon.uploader import record
from salmon.uploader.album_follows import follow_upload, left_unseeded, say_unseeded
from salmon.uploader.conversion_choice import (
    validate_conversions,
)
from salmon.uploader.conversion_upload import _max_path_length_for_run
from salmon.uploader.description import ask_torrent_notes, try_user_templates
from salmon.uploader.description_templates import check_templates
from salmon.uploader.dupe_checker import (
    NO_DUPE_SEARCH,
    check_existing_group,
    fetch_existing_group_candidates_in_background,
    generate_dupe_check_searchstrs,
    recheck_edition,
    resolve_existing_group,
)
from salmon.uploader.given_files import given_audio_files, still_as_given
from salmon.uploader.given_images import parse_spectral_urls, track_refusal, url_refusal
from salmon.uploader.log_dupe_check import RipLogCheck, rip_log_check_for, rip_logs_after_script
from salmon.uploader.metadata_review import edit_metadata, last_min_dupe_check, recheck_dupe
from salmon.uploader.missing_formats import held_sources
from salmon.uploader.preassumptions import confirm_group_upload, print_preassumptions, validate_skip_flac_source
from salmon.uploader.rate_places import at_rate, own_format
from salmon.uploader.rate_question import settle_rates
from salmon.uploader.replacing import Replacements, reminding
from salmon.uploader.same_rip import source_flac_to_cite
from salmon.uploader.seedbox import UploadManager
from salmon.uploader.spectrals import (
    SpectralsDeclined,
    SpectralUploads,
    check_spectrals,
    foreign_spectrals_refusal,
    generate_lossy_approval_comment,
    get_spectrals_path,
    make_way_for_spectrals,
    remove_own_spectrals,
    specs_hosts_text,
    spectrals_in_background,
)
from salmon.uploader.staging import staged_source
from salmon.uploader.tracker_run import ReleaseToUpload, TrackerRun, Turn, upload_to_tracker
from salmon.uploader.upload import (
    concat_track_data,
)
from salmon.uploader.upload_checks import (
    _check_logs,
    _do_not_upload_refusal,
    _files_refusal,
    _held_flac_gives_year,
    _lossy_master_without_spectrals,
    _warn_about_provenance,
    _year_refusal,
)
from salmon.uploader.user_scripts import check_programs, run_pre_torrent, run_pre_upload

if TYPE_CHECKING:
    from salmon.tagger.tagfile import TagFile
    from salmon.trackers.base import BaseGazelleApi, TagRules
    from salmon.uploader.dupe_checker import GroupCandidatesFetch
    from salmon.uploader.spectrals import SpectralsInBackground


def validate_spectral_urls(ctx, param, value: tuple[str, ...]) -> tuple[tuple[int, tuple[str, ...]], ...]:
    """Parse --spectral-url: TRACK=URL[,URL] each, into (track, URLs) pairs in the order given.

    Raises:
        click.BadParameter: A value is malformed, or names a track twice.
    """
    try:
        return parse_spectral_urls(value)
    except ValueError as e:
        raise click.BadParameter(str(e)) from None


def validate_group_id(ctx, param, value: str | None) -> int | None:
    """Parse --group-id by the rule the prompts read a typed group ID by. None when not given.

    Raises:
        click.BadParameter: The value is not a number above 0 in ASCII digits.
    """
    if value is None:
        return None
    group_id = numeric_id(value.strip())
    if not group_id:
        raise click.BadParameter(f"{value!r} is not a group ID: give a number above 0, in the digits 0-9.")
    return group_id


@commandgroup.command()
@click.argument("path", type=AlbumPath(exists=True, file_okay=False))
@click.option(
    "--group-id",
    "-g",
    metavar="INTEGER",
    default=None,
    callback=validate_group_id,
    help="Group ID to upload torrent to",
)
@click.option(
    "--skip-flac-upload",
    is_flag=True,
    help="Do not upload the FLAC, only transcodes of it into --group-id: the FLAC is there already, or you say yes to "
    "transcodes of your own where this edition has none.",
)
@click.option(
    "--source",
    "-s",
    type=click.STRING,
    callback=validate_source,
    help=f"Source of files ({'/'.join(SOURCES.values())})",
)
@click.option(
    "--lossy/--not-lossy",
    "-l/-L",
    default=None,
    help="Whether or not the files are lossy mastered",
)
@click.option(
    "--spectrals",
    "-sp",
    type=click.INT,
    multiple=True,
    help="Track numbers of spectrals to include in torrent description",
)
@click.option(
    "--overwrite",
    "-ow",
    is_flag=True,
    help="Whether or not to use the original metadata.",
)
@click.option(
    "--encoding",
    "-e",
    type=click.STRING,
    callback=validate_encoding,
    help="You must specify one of the following encodings if files aren't lossless: "
    + ", ".join(list(TAG_ENCODINGS.keys())),
)
@click.option(
    "--compress",
    "-c",
    is_flag=True,
    help="Recompress flacs to the configured compression level before uploading.",
)
@click.option(
    "--tracker",
    "-t",
    "trackers",
    multiple=True,
    callback=salmon.trackers.validate_trackers,
    help=f"Uploading Choices: ({'/'.join(salmon.trackers.tracker_list)}). Name one, or several comma-separated or "
    "with -t repeated, to upload to exactly those, in that order, without being asked for another tracker. Without -t, "
    "salmon uses tracker.default_trackers in order, then offers the other trackers only if "
    "upload.multi_tracker_upload is on; with no list, it asks which tracker.",
)
@click.option("--request", "-r", default=None, help="Pass a request URL or ID")
@click.option(
    "--spectrals-after",
    "-a",
    is_flag=True,
    help="Assess / upload / report spectrals after torrent upload",
)
@click.option(
    "--cover-url",
    default=None,
    help="The URL of the cover, uploaded already to one of salmon's image hosts: used for every new group of the "
    "run instead of uploading the cover. Every tracker of the run must show that host's images.",
)
@click.option(
    "--spectral-url",
    "spectral_urls",
    multiple=True,
    callback=validate_spectral_urls,
    metavar="TRACK=URL[,URL]",
    help="A track's spectrals, uploaded already to one of salmon's image hosts: the Full image's URL, then the "
    "Zoom one's. TRACK is numbered as --spectrals numbers tracks. Repeat it for each track, in the order the "
    "description shows them. salmon then makes, shows and uploads no spectrals; it still asks whether the release is "
    "lossy mastered, unless --lossy or --not-lossy says.",
)
@click.option(
    "--auto-rename",
    "-n",
    is_flag=True,
    help="Rename files and folders automatically",
)
@click.option(
    "--skip-up",
    is_flag=True,
    help="Skip check for 24 bit upconversion",
)
@click.option("--scene", is_flag=True, help="Is this a scene release (default: False)")
@click.option(
    "--source-url",
    "-su",
    default=None,
    help="For WEB uploads provide the source of the album to be added in release description",
)
@click.option(
    "--skip-search",
    is_flag=True,
    help="With --source-url naming a store salmon scrapes, take the metadata from that URL without searching "
    "the stores.",
)
@click.option(
    "--skip-initial-review",
    is_flag=True,
    help="Skip the initial manual metadata review before AI review.",
)
@click.option(
    "--apply-ai-suggestions",
    is_flag=True,
    help="Automatically apply AI review suggestions when AI review is enabled.",
)
@click.option("-yyy", is_flag=True, help="Automatically pick the default answer for prompt")
@click.option(
    "--skip-mqa",
    is_flag=True,
    help="Skip the check for an MQA marker",
)
@click.option(
    "--skip-log-check",
    is_flag=True,
    help="Skip checking CD logs",
)
@click.option(
    "--skip-integrity-check",
    is_flag=True,
    help="Skip integrity check of audio files",
)
@click.option(
    "--essential-only",
    "-eo",
    is_flag=True,
    help="Only keep essential files; strip nfo, sfv, md5, txt, and other extras.",
)
@click.option(
    "--conversions",
    callback=validate_conversions,
    help="Makes these conversions after the FLAC, without asking: a comma-separated list of "
    f"{', '.join(CONVERSION_KINDS)}, or none, or all. Overrides upload.conversions for this run. "
    "Asks only before one that would replace a torrent flagged trumpable.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Go through the whole upload on a copy of the album and send nothing: print what each upload would "
    "send instead. Nothing is posted to a tracker or uploaded to an image host, copied to a seedbox or added "
    "to a torrent client.",
)
async def up(
    path: str,
    group_id: int | None,
    skip_flac_upload: bool,
    source: str | None,
    lossy: bool | None,
    spectrals: tuple[int, ...],
    overwrite: bool,
    encoding: str | None,
    compress: bool,
    trackers: tuple[str, ...],
    request: str | None,
    spectrals_after: bool,
    cover_url: str | None,
    spectral_urls: tuple[tuple[int, tuple[str, ...]], ...],
    auto_rename: bool,
    skip_up: bool,
    scene: bool,
    source_url: str | None,
    skip_search: bool,
    skip_initial_review: bool,
    apply_ai_suggestions: bool,
    yyy: bool,
    skip_mqa: bool,
    skip_log_check: bool,
    skip_integrity_check: bool,
    essential_only: bool,
    conversions: tuple[str, ...] | None,
    dry_run: bool,
) -> None:
    """Command to upload an album folder to a Gazelle Site.

    Exits with 0 when everything the run set out to upload went up (a tracker you skipped at its group question, or
    did not pick when offered, counts as done).
    1 when no tracker can have taken an upload: a retry is safe, keep the album. 2 on a usage error. 3 when a tracker
    may have taken one, or refused one: a torrent is up, an upload was refused or an outcome is unknown. Don't retry
    the whole run, and don't delete the album. A failed seedbox copy or client add is a 3.
    """
    options = UpOptions(
        path=path,
        trackers=trackers,
        trackers_named=not isinstance(trackers, salmon.trackers.UnnamedTrackers),
        source=source,
        group_id=group_id,
        skip_flac_upload=skip_flac_upload,
        lossy=lossy,
        spectrals=spectrals,
        overwrite=overwrite,
        encoding=encoding,
        compress=compress,
        request=request,
        spectrals_after=spectrals_after,
        cover_url=cover_url.strip() if cover_url else None,
        spectral_urls=spectral_urls,
        auto_rename=auto_rename,
        skip_up=skip_up,
        scene=scene,
        source_url=source_url,
        skip_search=skip_search,
        skip_initial_review=skip_initial_review,
        apply_ai_suggestions=apply_ai_suggestions,
        skip_mqa=skip_mqa,
        skip_log_check=skip_log_check,
        skip_integrity_check=skip_integrity_check,
        essential_only=essential_only,
        conversions=conversions,
    )
    if (error := options.usage_error(dry_run)) is not None:
        raise click.UsageError(error)
    record.note_up_command()
    with dryrun.mode(dry_run), interaction.assuming_defaults(yyy):
        try:
            await run_up(options)
        except* DryRunRefused as refused:
            # except*: a refusal in a task group comes out in an exception group.
            click.secho(f"\n{refused.exceptions[0]}", fg="red", bold=True)
            raise click.exceptions.Exit(1) from refused


@dataclass(frozen=True, kw_only=True)
class UpOptions:
    """What ``salmon up`` uploads, and how: its options once parsed, but -yyy and --dry-run, which are the run's.

    salmon web's upload job builds the same from its form, and runs the same ``run_up``.

    Attributes:
        trackers: The site codes to upload to, in order, chosen and checked already (``validate_trackers``).
        trackers_named: Whether -t named the trackers: the run uploads to exactly those. False for the config's
            default_trackers or the tracker asked for (``UnnamedTrackers``): the run then offers the other configured
            trackers after them, and --skip-flac-upload takes the first.
        source: The media source, as ``validate_source`` gives it.
        group_id: The group to upload into.
        encoding: The lossy encoding, as ``validate_encoding`` gives it.
        request: The request to fill, a URL or an ID, checked against the tracker by ``run_up``.
        conversions: The conversion kinds to make after a FLAC, without asking (``--conversions``); None follows
            upload.conversions, which is asked about.
        cover_url: The cover's URL, uploaded already (``--cover-url``): every new group of the run takes it, and the
            cover is not uploaded.
        spectral_urls: The spectrals' URLs, uploaded already (``--spectral-url``): (track, (Full URL, Zoom URL)) in
            the order the description shows them. No spectrals are made or uploaded.
    """

    path: str
    trackers: tuple[str, ...]
    source: str | None
    trackers_named: bool = True
    group_id: int | None = None
    skip_flac_upload: bool = False
    lossy: bool | None = None
    spectrals: tuple[int, ...] = ()
    overwrite: bool = False
    encoding: str | None = None
    compress: bool = False
    request: str | None = None
    spectrals_after: bool = False
    auto_rename: bool = False
    skip_up: bool = False
    scene: bool = False
    source_url: str | None = None
    skip_search: bool = False
    skip_initial_review: bool = False
    apply_ai_suggestions: bool = False
    skip_mqa: bool = False
    skip_log_check: bool = False
    skip_integrity_check: bool = False
    essential_only: bool = False
    conversions: tuple[str, ...] | None = None
    cover_url: str | None = None
    spectral_urls: tuple[tuple[int, tuple[str, ...]], ...] = ()

    def usage_error(self, dry_run: bool) -> str | None:
        """Why these options cannot go together, as ``salmon up`` says it; None when they can."""
        if (error := self._given_images_error()) is not None:
            return error
        if self.skip_flac_upload and self.group_id is None:
            return "--skip-flac-upload requires --group-id."
        if self.skip_flac_upload and self.request:
            return "--skip-flac-upload cannot be used with --request."
        if self.skip_flac_upload and self.spectrals_after:
            return "--skip-flac-upload cannot be used with --spectrals-after."
        if self.essential_only and self.scene:
            return "--essential-only and --scene cannot be used together."
        if self.skip_flac_upload and self.trackers[1:] and self.trackers_named:
            return "--skip-flac-upload uploads to one tracker: give -t a single tracker."
        if dry_run and self.spectrals_after:
            return (
                "--dry-run cannot be used with --spectrals-after: that step edits the uploaded torrent, and a dry run "
                "uploads none."
            )
        return None

    def _given_images_error(self) -> str | None:
        """Why --cover-url or --spectral-url cannot be used for this run, None when they can; see given_images."""
        if not self.cover_url and not self.spectral_urls:
            return None
        if self.spectral_urls and self.spectrals:
            return "--spectral-url cannot be used with --spectrals: the URLs given are the spectrals."
        if self.spectral_urls and self.spectrals_after:
            return "--spectral-url cannot be used with --spectrals-after: the URLs given are the spectrals."
        # Every tracker the run may reach, as the run itself works them out: --skip-flac-upload uploads to the first.
        trackers = (
            list(self.trackers[:1])
            if self.skip_flac_upload
            else _trackers_for_run(
                self.trackers[0], None, _reachable_trackers(list(self.trackers), not self.trackers_named)
            )
        )
        if self.cover_url and (reason := url_refusal(self.cover_url, trackers)) is not None:
            return f"--cover-url: {reason}."
        if self.spectral_urls:
            tracks = (track for track, _urls in self.spectral_urls)
            if (reason := track_refusal(tracks, get_audio_files(self.path))) is not None:
                return f"--spectral-url: {reason}."
            for _track, urls in self.spectral_urls:
                for url in urls:
                    if (reason := url_refusal(url, trackers, spectrals=True)) is not None:
                        return f"--spectral-url: {reason}."
        return None


async def run_up(options: UpOptions) -> None:
    """Upload an album folder as ``salmon up`` does, with the options checked by ``UpOptions.usage_error``.

    A dry run and -yyy are the caller's, set around the call (``dryrun.mode``, ``interaction.assuming_defaults``).

    Raises:
        UploadError: One of the user's scripts can't be run, or a description template of theirs doesn't compile;
            nothing was read or sent.
        DryRunRefused: A step that sends something ran in a dry run, maybe in an exception group.
    """
    path = options.path
    check_templates()
    if not options.scene:
        check_programs("pre_upload", "pre_torrent")
    if dryrun.active():
        dryrun.say("the upload runs on a copy of the album and sends nothing. Each upload's form is printed instead.")
    # --skip-flac-upload uploads to one tracker: the first of the config's list.
    trackers = options.trackers[:1] if options.skip_flac_upload else options.trackers
    gazelle_site = salmon.trackers.get_class(trackers[0])()
    request = options.request
    if request:
        request = salmon.trackers.validate_request(gazelle_site, request)
        # This is isn't handled by click because we need the tracker sorted first.
    print_preassumptions(
        gazelle_site,
        path,
        options.group_id,
        options.source,
        options.lossy,
        options.spectrals,
        options.encoding,
        options.spectrals_after,
        # The run's spectrals, uploaded already: --lossy is reported with them.
        spectral_url_tracks=tuple(track for track, _urls in options.spectral_urls),
    )
    flac_group = None
    if options.group_id:
        group = await confirm_group_upload(gazelle_site, options.group_id, options.source)
        if options.skip_flac_upload:
            flac_group = group
    source_url = without_tracking(options.source_url.strip()) if options.source_url else options.source_url
    await upload(
        gazelle_site,
        path,
        options.group_id,
        options.source,
        options.lossy,
        options.spectrals,
        options.encoding,
        source_url=source_url,
        scene=options.scene,
        overwrite_meta=options.overwrite,
        recompress=options.compress,
        request_id=request,
        spectrals_after=options.spectrals_after,
        auto_rename=options.auto_rename,
        skip_up=options.skip_up,
        skip_mqa=options.skip_mqa,
        skip_log_check=options.skip_log_check,
        skip_integrity_check=options.skip_integrity_check,
        essential_only=options.essential_only,
        flac_group=flac_group,
        skip_initial_review=options.skip_initial_review,
        skip_search=options.skip_search,
        apply_ai_suggestions=options.apply_ai_suggestions,
        trackers=list(trackers),
        offer_others=not options.trackers_named,
        conversions=options.conversions,
        given_cover_url=options.cover_url,
        given_spectral_urls={track: list(urls) for track, urls in options.spectral_urls} or None,
    )
    if dryrun.active():
        dryrun.say(f"done. Nothing was sent, and {path} is unchanged.")


async def upload(
    gazelle_site: "BaseGazelleApi",
    path: str,
    group_id: int | None,
    source: str | None,
    lossy: bool | None,
    spectrals: tuple[int, ...],
    encoding: str | None,
    scene: bool = False,
    overwrite_meta: bool = False,
    recompress: bool = False,
    source_url: str | None = None,
    searchstrs: list[str] | None = None,
    request_id: int | str | None = None,
    spectrals_after: bool = False,
    auto_rename: bool = False,
    skip_up: bool = False,
    skip_mqa: bool = False,
    skip_log_check: bool = False,
    skip_integrity_check: bool = False,
    essential_only: bool = False,
    flac_group: dict[str, Any] | None = None,
    skip_initial_review: bool = False,
    apply_ai_suggestions: bool = False,
    trackers: list[str] | None = None,
    conversions: tuple[str, ...] | None = None,
    skip_search: bool = False,
    offer_others: bool = False,
    given_cover_url: str | None = None,
    given_spectral_urls: dict[int, list[str]] | None = None,
) -> None:
    """Upload an album folder to Gazelle Site.

    With multi_tracker_upload, offer the choice to upload to another tracker after completion, unless `trackers`
    names them and not `offer_others`.

    Args:
        gazelle_site: The tracker API instance.
        path: Path to the album folder.
        group_id: Optional existing group ID.
        source: Media source (CD, WEB, etc).
        lossy: Whether files are lossy mastered.
        spectrals: Track numbers for spectrals.
        encoding: Audio encoding.
        scene: Whether this is a scene release.
        overwrite_meta: Whether to overwrite metadata.
        recompress: Whether to recompress FLACs.
        source_url: Source URL for WEB uploads.
        searchstrs: Search strings for dupe checking.
        request_id: Request ID to fill.
        spectrals_after: Check spectrals after upload.
        auto_rename: Auto-rename files and folders.
        skip_up: Skip upconvert check.
        skip_mqa: Skip MQA check.
        skip_log_check: Skip log checking.
        skip_integrity_check: Skip integrity check.
        essential_only: If True, only essential extensions are allowed.
        flac_group: The existing group that already holds this release's FLAC, as the tracker's
            torrentgroup API returns it. If given, the FLAC is not uploaded: only transcodes of it are,
            into that group.
        skip_initial_review: Skip the first manual metadata review before AI review.
        apply_ai_suggestions: Automatically apply AI review suggestions when present.
        trackers: The site codes to upload to, in order, gazelle_site's first: the run uploads to each and
            asks about no other. None asks after each upload, as configured.
        offer_others: `trackers` were not named with -t (the config's default_trackers, or the tracker asked for):
            after them, offer the other configured trackers, as configured.
        conversions: The conversion kinds to make after a FLAC, without asking (see ``conversion_kind``). None
            follows upload.conversions, which is asked about.
        skip_search: Take the metadata from source_url without searching the stores, when a metadata source
            scrapes it.
        given_cover_url: The cover's URL, uploaded already: every new group takes it, and the cover is not uploaded.
            Checked against the run's trackers by the caller (``UpOptions.usage_error``).
        given_spectral_urls: The spectrals' URLs, uploaded already, by track number as `spectrals` numbers them, in
            the description's order: no spectrals are made, shown or uploaded. Checked by the caller too.
    """
    path = os.path.abspath(path)
    # Read before staging and renaming: the record knows the folder by the name the converter gave it.
    conversion = conversion_of(path)
    # Before staging, the user's scripts, the ALAC conversion or the review change them: their FLAC on the site is
    # compared with the files as given (#1231).
    given_files = given_audio_files(path)
    if flac_group is not None and (refusal := validate_skip_flac_source(path)):
        return click.secho(f"\n{refusal}", fg="red", bold=True)
    # The group's FLAC is most likely seeding from path, so with --skip-flac-upload everything works on a copy.
    # So does a dry run, which changes nothing, and an album in library_dirs: see staged_source.
    with (
        # First, so that what is left to report is the last thing said (#1299).
        reminding() as replacements,
        staged_source(path, scratch=flac_group is not None or dryrun.active()) as (staged, rename_into),
        # A scratch copy's run directory, removed when the run ends: where a dry run writes.
        dryrun.writing_into(rename_into),
    ):
        original = path if staged != path else None
        await run_pre_upload(staged, source=source, scene=scene, spectral_tracks=given_spectral_urls or ())
        # In this order: with no key set, rename_into stays None. A scratch run keeps its scratch directory.
        if rename_into is None and cfg.per_tracker_directories():
            rename_into = cfg.download_directory_for(gazelle_site.site_code)
        # Before the upload's tracker requests (with -g, run_up has fetched the group already): the question covers
        # the conversions the run makes too.
        if (refusal := await foreign_spectrals_refusal(path, staged)) is not None:
            return click.secho(f"\n{refusal}", fg="red", bold=True)
        remove_own_spectrals(staged)
        # An ALAC album is uploaded as FLAC: converted in the folder the upload works on, before its checks read it.
        if (refusal := await convert_alac(path, staged)) is not None:
            return click.secho(f"\n{refusal}", fg="red", bold=True)
        placed = PlacedFolders()
        result = await _upload_staged(
            gazelle_site,
            staged,
            group_id,
            source,
            lossy,
            spectrals,
            encoding,
            scene=scene,
            overwrite_meta=overwrite_meta,
            recompress=recompress,
            source_url=source_url,
            searchstrs=searchstrs,
            request_id=request_id,
            spectrals_after=spectrals_after,
            auto_rename=auto_rename,
            skip_up=skip_up,
            skip_mqa=skip_mqa,
            skip_log_check=skip_log_check,
            skip_integrity_check=skip_integrity_check,
            essential_only=essential_only,
            flac_group=flac_group,
            skip_initial_review=skip_initial_review,
            apply_ai_suggestions=apply_ai_suggestions,
            rename_into=rename_into,
            original=original,
            conversion=conversion,
            trackers=trackers,
            conversions=conversions,
            skip_search=skip_search,
            offer_others=offer_others,
            given_cover_url=given_cover_url,
            given_spectral_urls=given_spectral_urls,
            placed=placed,
            replacements=replacements,
            given_files=given_files,
        )
        # Once the run is done: an abort after the folder rename keeps the source folder, so a re-run can use it.
        final, uploaded, aborted, only_here = result or (None, False, False, None)
        if cfg.upload.formatting.remove_source_dir and original is None and (kept_for := placed.skipped_over(path)):
            # That folder was left as it was: removing what it is, holds or links into would undo that (#1056).
            return click.secho(
                f"remove_source_dir is on, but {path} is kept: {kept_for}, which a tracker was skipped over, "
                "is it, holds it or links into it.",
                fg="yellow",
            )
        await remove_source_folder(path, final, original, uploaded=uploaded, aborted=aborted, only_here=only_here)


def _trackers_for_run(
    first_tracker: str, flac_group: dict[str, Any] | None, trackers: list[str] | None = None
) -> list[str]:
    """Get the site codes of every tracker an upload run may upload to, first_tracker first.

    With --skip-flac-upload, or without multi_tracker_upload, the run stops after the first tracker.
    Trackers named with -t are the run's, whatever multi_tracker_upload says.
    """
    if flac_group is not None:
        return [first_tracker]
    if trackers:
        return list(trackers)
    if not cfg.upload.multi_tracker_upload:
        return [first_tracker]
    return [first_tracker, *(code for code in salmon.trackers.tracker_list if code != first_tracker)]


def _another_can_follow(first_tracker: str, flac_group: dict[str, Any] | None, reachable: list[str] | None) -> bool:
    """Whether the run can go on to a tracker after first_tracker."""
    return len(_trackers_for_run(first_tracker, flac_group, reachable)) > 1


def _album_may_go_up(
    first_tracker: str,
    flac_group: dict[str, Any] | None,
    reachable: list[str] | None,
    metadata: dict[str, Any],
    missing_group: dict[str, Any] | None,
    *,
    first_skipped: bool,
    rules: "TagRules",
) -> bool:
    """Whether a tracker may still get the album's own torrent, as known once the first tracker's group is settled.

    One that can follow may: what it holds is only asked in its turn.

    Args:
        missing_group: The first tracker's group, when only what its edition is missing goes up there.
        metadata: The reviewed release, with its sample rate (rate_places.at_rate).
        first_skipped: Whether the first tracker gets nothing.
        rules: The first tracker's rules.
    """
    if flac_group is not None:
        return False
    if _another_can_follow(first_tracker, flac_group, reachable):
        return True
    return not first_skipped and (missing_group is None or not held_sources(missing_group, metadata, rules=rules))


def _reachable_trackers(trackers: list[str] | None, offer_others: bool) -> list[str] | None:
    """Every tracker a run given these trackers may upload to, in order; None when it is only known as it goes.

    Trackers not named with -t (`offer_others`: the config's default_trackers, or the one asked for) are followed by
    the other configured trackers the run offers, with multi_tracker_upload.
    """
    if not trackers or not offer_others or not cfg.upload.multi_tracker_upload:
        return trackers
    return [*trackers, *(code for code in salmon.trackers.tracker_list if code not in trackers)]


async def _upload_staged(  # noqa: C901
    gazelle_site: "BaseGazelleApi",
    path: str,
    group_id: int | None,
    source: str | None,
    lossy: bool | None,
    spectrals: tuple[int, ...],
    encoding: str | None,
    *,
    scene: bool,
    overwrite_meta: bool,
    recompress: bool,
    source_url: str | None,
    searchstrs: list[str] | None,
    request_id: int | str | None,
    spectrals_after: bool,
    auto_rename: bool,
    skip_up: bool,
    skip_mqa: bool,
    skip_log_check: bool,
    skip_integrity_check: bool,
    essential_only: bool,
    flac_group: dict[str, Any] | None,
    skip_initial_review: bool,
    apply_ai_suggestions: bool,
    rename_into: str | None,
    original: str | None = None,
    conversion: dict[str, Any] | None = None,
    skip_search: bool = False,
    trackers: list[str] | None = None,
    conversions: tuple[str, ...] | None = None,
    offer_others: bool = False,
    given_cover_url: str | None = None,
    given_spectral_urls: dict[int, list[str]] | None = None,
    placed: PlacedFolders | None = None,
    replacements: Replacements | None = None,
    given_files: dict[str, int] | None = None,
) -> tuple[str, bool, bool, list[str] | None] | None:
    """Run upload() on a folder that is safe to change; see upload() for the arguments.

    Returns:
        The folder the run ended with, whether anything was uploaded, whether the run was aborted after an
        upload, and, with remove_source_dir on, the files of path that folder had no copy of before
        remove_local_after_copy could remove it (see files_only_in); None when it stopped early.

    Args:
        conversion: What the folder was converted from, when a converter made it: the upload describes it.
        rename_into: The directory the renamed folder goes into, instead of download_directory: the scratch copy's, or
            the first tracker's when a tracker has a download_directory of its own.
        original: The folder the user gave, when path is a copy of it: the folder rename says why it is kept, and
            "delete" deletes only the copy.
        placed: Filled with what the run places in the trackers' directories, for the caller to read.
        replacements: Filled with the flagged torrents the run replaces, for the caller to say what to report.
        given_files: The audio files of the folder the user gave, as given (see given_files.given_audio_files).
    """
    remove_downloaded_cover_image = scene or cfg.image.remove_auto_downloaded_cover_image
    # Every tracker the run may reach, in order: those uploaded to without asking, then those it may offer.
    reachable = _reachable_trackers(trackers, offer_others)
    # The album folder and every conversion the run makes, on any tracker's turn, are checked against it.
    max_path_length = _max_path_length_for_run(
        gazelle_site, _trackers_for_run(gazelle_site.site_code, flac_group, reachable)
    )
    if not source:
        source = await _prompt_source(detect_source(path))
    audio_info = gather_audio_info(path)
    files_at_our_rate = still_as_given(given_files, path)
    hybrid = check_hybrid(audio_info)
    # Before any tag is rewritten: standardize_tags saves a file whose tags use an alias. Printed further down.
    # A salmon conversion carries its source's tags, which describe the source's audio, not its own: no news.
    provenance = gather_provenance(path) if conversion is None else None
    if not scene:
        standardize_tags(path)
    tags = gather_tags(path)
    rls_data = await construct_rls_data(
        tags,
        audio_info,
        source,
        encoding,
        scene=scene,
        overwrite=overwrite_meta,
        prompt_encoding=True,
        hybrid=hybrid,
    )

    if flac_group is not None and (refusal := validate_skip_flac_source(path, rls_data)):
        return click.secho(f"\n{refusal}", fg="red", bold=True)
    source_flac = None
    # With --skip-flac-upload: the transcodes do not cite source_flac (#1231), or the edition holds none (#1300)
    own_source = False
    # The release the first tracker's group was picked for, as it was then: None for a group given with -g.
    weighed_against: dict[str, Any] | None = None
    # That group as recheck_edition fetched it: the first tracker's upload reads its editions from it.
    rechecked: dict[str, Any] | None = None
    # The group, as fetched, when the user chose to upload only what its edition is missing (#1169), for the next turn.
    missing_group: dict[str, Any] | None = None

    dupe_searchstrs: list[str] = []
    # A release the first tracker's list forbids gets no group search there, so no prompt to pick a group. The
    # review may change the names: the list is checked again after it.
    tags_refusal = _do_not_upload_refusal(gazelle_site.site_code, rls_data)
    # The files never change in the review. With --skip-flac-upload only transcodes go up: no FLAC to refuse.
    files_refused = flac_group is None and _files_refusal(gazelle_site.site_code, rls_data, audio_info)
    if group_id is None:
        # Left empty for a listed release: if the review takes it off the list, recheck_dupe then searches.
        searchstrs = dupe_searchstrs = (
            []
            if tags_refusal or files_refused
            else generate_dupe_check_searchstrs(rls_data["artists"], rls_data["title"], rls_data["catno"])
        )

    source_folder = path  # The folder the run started from: the metadata step renames path into a new folder
    search_failed = False
    try:
        if files_refused and not _another_can_follow(gazelle_site.site_code, flac_group, reachable):
            # Nothing the checks or the review change could let these files go up. Exit(1), not Abort: the run
            # failed, and _upload_staged ends an Abort as a user's no.
            raise click.exceptions.Exit(1)
        # The search for an existing group only reads from the tracker, so it runs in the background during
        # the MQA, upconvert and log checks below, and what it found is shown once they are done.
        async with fetch_existing_group_candidates_in_background(
            gazelle_site, dupe_searchstrs, rls_data["title"]
        ) as group_fetch:
            # The spectrals only read the album, so they are made in the background during the checks and the
            # group question, and shown at the spectral step. None are made with --spectrals-after or given URLs.
            async with (
                nullcontext()
                if spectrals_after or given_spectral_urls
                else spectrals_in_background(path, audio_info, spectrals, rls_data["format"])
            ) as spectrals_generation:
                await _check_files(
                    path,
                    source,
                    rls_data,
                    provenance,
                    skip_mqa=skip_mqa,
                    skip_up=skip_up,
                    skip_log_check=skip_log_check,
                )
                # A CD FLAC's rip log, compared with those of the group's CD FLACs at each group question (#1228).
                rip_logs = await rip_log_check_for(
                    path, source, rls_data["format"], uploads_flac=flac_group is None, skip_log_check=skip_log_check
                )

                if group_fetch is not None:
                    group_id, weighed_against, search_failed, missing_group = await _take_group_search(
                        gazelle_site,
                        group_fetch,
                        group_id,
                        dupe_searchstrs,
                        at_rate(rls_data, audio_info, files_at_our_rate),
                        flac_group=flac_group,
                        reachable=reachable,
                        rip_logs=rip_logs,
                    )

                spectral_ids, lossy_master = await _spectrals_before_upload(
                    gazelle_site,
                    path,
                    audio_info,
                    rls_data,
                    lossy,
                    spectrals,
                    spectrals_generation,
                    spectrals_after=spectrals_after,
                    given_spectral_urls=given_spectral_urls,
                    flac_group=flac_group,
                    reachable=reachable,
                )

            # Before the review: asked once, and not after the upload question that ends it.
            # The folder as given: a copy holds the files its symlinks lead to, which are not to be read.
            torrent_notes = await ask_torrent_notes(source, original or path)
            path, metadata, tags, audio_info, source_url = await _review_until_confirmed(
                path,
                tags,
                audio_info,
                rls_data,
                source,
                source_url,
                spectral_ids,
                skip_search=skip_search,
                overwrite_meta=overwrite_meta,
                recompress=recompress,
                auto_rename=auto_rename,
                skip_integrity_check=skip_integrity_check,
                essential_only=essential_only,
                skip_initial_review=skip_initial_review,
                apply_ai_suggestions=apply_ai_suggestions,
                rename_into=rename_into,
                original=original,
                max_path_length=max_path_length,
                prepare_pictures=not scene,
                # With --skip-flac-upload the FLAC is picked after the review.
                trackers=[] if flac_group is not None else _trackers_for_run(gazelle_site.site_code, None, reachable),
                edition_from_flac=flac_group is not None or missing_group is not None,
                year_from_flac=lambda reviewed: _held_flac_gives_year(
                    missing_group,
                    at_rate(reviewed, audio_info, files_at_our_rate),
                    tag_rules(gazelle_site),
                    spectrals_after=spectrals_after,
                ),
            )

            # The release as an edition's formats are weighed against it: with its files and their sample rate (#1300).
            ours = at_rate(metadata, audio_info, files_at_our_rate)
            # Before anything is made or sent for the first tracker: its group, spectrals, cover and upload.
            first_listed = (
                search_failed
                or files_refused
                or _do_not_upload_refusal(gazelle_site.site_code, metadata, said=tags_refusal) is not None
                # No edition year refuses whatever the group: no recheck for it.
                or (
                    flac_group is None
                    and not await _held_flac_gives_year(
                        missing_group, ours, tag_rules(gazelle_site), spectrals_after=spectrals_after
                    )
                    and _year_refusal(gazelle_site, metadata, new_group=False)
                )
            )
            if not first_listed and (not group_id or flac_group is None):
                # With --skip-flac-upload, source_flac_to_cite below weighs the reviewed edition instead.
                group_id, rechecked, missing_group, first_listed = await _recheck_group(
                    gazelle_site,
                    group_id,
                    searchstrs,
                    ours,
                    weighed_against,
                    missing_group,
                    can_skip=_another_can_follow(gazelle_site.site_code, flac_group, reachable),
                    rip_logs=rip_logs,
                )
            # The group is settled: a new one needs the original release's year too.
            first_listed = first_listed or (
                flac_group is None
                and not await _held_flac_gives_year(
                    missing_group, ours, tag_rules(gazelle_site), spectrals_after=spectrals_after
                )
                and _year_refusal(gazelle_site, metadata, new_group=not group_id)
            )
            # From here on, the review may have changed the artists, title or catno, so search strings and
            # our title come from the reviewed metadata, not the pre-review rls_data.
            searchstrs = generate_dupe_check_searchstrs(metadata["artists"], metadata["title"], metadata["catno"])
            our_title = metadata["title"]
            track_data = concat_track_data(tags, audio_info)
            await try_user_templates(track_data, metadata, hybrid, source_url)
            if flac_group is not None:
                # Matched on the reviewed metadata, so an edited year or edition title moves the pick.
                cited = await source_flac_to_cite(gazelle_site, flac_group, ours, given_files)
                if cited is None:
                    raise click.Abort
                source_flac, own_source = cited[0], not cited[1]
    except click.Abort:
        return click.secho("\nAborting upload...", fg="red")
    except AbortAndDeleteFolder as deletion:
        return await _delete_after_abort(path, source_folder, original, flac_group, ask_again=deletion.ask_again)

    # Uploaded once per specs host; the files are deleted once no tracker of the run can need them.
    spectral_uploads = SpectralUploads(
        path, _trackers_for_run(gazelle_site.site_code, flac_group, reachable), given=given_spectral_urls
    )
    try:
        # Before anything is uploaded: a script that fails leaves no image on a host and no torrent up.
        logs_changed = await run_pre_torrent(
            path,
            metadata,
            spectral_uploads,
            source=source,
            source_folder=source_folder,
            original=original,
            gets_torrent=_album_may_go_up(
                gazelle_site.site_code,
                flac_group,
                reachable,
                ours,
                missing_group,
                first_skipped=first_listed,
                rules=tag_rules(gazelle_site),
            ),
            keep_cover=not remove_downloaded_cover_image,
            essential_only=essential_only,
            max_path_length=max_path_length,
            skip_log_check=skip_log_check,
        )
        if logs_changed:  # The trackers still to come compare the logs the torrent will have
            rip_logs = await rip_logs_after_script(
                rip_logs,
                path,
                source,
                rls_data["format"],
                uploads_flac=flac_group is None,
                skip_log_check=skip_log_check,
            )
        lossy_comment = None
        spectral_urls = None
        if not spectrals_after:
            # Not asked when the first tracker gets nothing and no other can follow: nothing would take the comment.
            if lossy_master and (
                not first_listed or _another_can_follow(gazelle_site.site_code, flac_group, reachable)
            ):
                lossy_comment = await generate_lossy_approval_comment(source_url, list(track_data.keys()))
                click.echo()

            # A turn that may send only transcodes uploads them itself, once one is chosen (#1343).
            if not first_listed and flac_group is None and missing_group is None:
                try:
                    spectral_urls = await spectral_uploads.urls_for_upload(
                        gazelle_site, spectral_ids, lossy_master=lossy_master
                    )
                except SpectralsDeclined as declined:
                    # Before anything is sent to the first tracker: the run stops as an abort does (#1019).
                    click.secho(f"\n{declined}", fg="red", bold=True)
                    raise click.Abort from declined
        if cfg.upload.requests.last_minute_dupe_check and not first_listed:
            await last_min_dupe_check(gazelle_site, searchstrs, our_title)

        # Shallow copy to avoid errors on multiple uploads in one session. Trackers named with -t, or the config's
        # default_trackers, are uploaded to in their order, without asking; the others are offered.
        remaining_gazelle_sites = list(reachable or salmon.trackers.tracker_list)
        # Whether the run goes on after a tracker: always for named ones, until none is left.
        go_on = bool(reachable) or cfg.upload.multi_tracker_upload
        tracker = gazelle_site.site_code
        requested = request_id  # What --request gave, if anything: check_requests only looks when it gave none
        if first_listed:
            remaining_gazelle_sites.remove(tracker)
            if request_id is not None:
                # --request names a request of this tracker: another tracker's request with that ID is another one.
                click.secho(f"\nNot filling request {request_id}: it is {tracker}'s.", fg="yellow")
                request_id = None
            tracker = None
        first_tracker = tracker
        placed = placed or PlacedFolders()
        placed.keep(*filter(None, (source_folder, original, path)))
        run = TrackerRun(
            seedbox_uploader=UploadManager(),
            spectral_uploads=spectral_uploads,
            request_id=request_id,
            spectrals_after=spectrals_after,
            lossy_master=lossy_master,
            lossy_comment=lossy_comment,
            spectral_urls=spectral_urls,
            spectral_ids=spectral_ids,
            failed_trackers=[gazelle_site.site_string] if first_listed else [],
            placed=placed,
            replacements=replacements or Replacements(),
        )
        finished = False  # The loop ended by itself: no abort, no exception
        aborted = False
        chose_to_skip = 0  # Of failed_trackers, those the user skipped: the run still finishes.
        flac_url = f"{gazelle_site.base_url}/torrents.php?torrentid={source_flac['id']}" if source_flac else None
        release = ReleaseToUpload(
            path=path,
            metadata=metadata,
            rls_data=rls_data,
            track_data=track_data,
            hybrid=hybrid,
            searchstrs=searchstrs,
            source=source,
            source_url=source_url,
            conversion=conversion,
            conversions=conversions,
            max_path_length=max_path_length,
            source_flac=source_flac,
            flac_url=flac_url,
            transcodes_only=flac_group is not None,
            flac_group=flac_group,
            given_cover_url=given_cover_url,
            remove_downloaded_cover_image=remove_downloaded_cover_image,
            torrent_notes=torrent_notes,
            given_files=given_files,
            files_at_our_rate=files_at_our_rate,
            own_source=own_source,
        )
        # Where the first tracker refused it: it follows the upload into a later tracker's folder (album_follows).
        unseeded = left_unseeded(
            path, source_folder, original, gazelle_site.site_code, gazelle_site.site_string, refused=first_listed
        )

        try:
            while True:
                # Loop until we don't want to upload to any more sites.
                if not tracker:
                    # After a tracker whose Do-Not-Upload list forbids the release: the run may have none left.
                    if release.transcodes_only or not remaining_gazelle_sites or not go_on:
                        break
                    if next_named := next((code for code in remaining_gazelle_sites if code in (trackers or ())), None):
                        tracker = next_named
                        click.secho(f"\nNext tracker: {tracker}", fg="magenta")
                    else:
                        click.secho("\nWould you like to upload to another tracker? ", fg="magenta", nl=False)
                        tracker = await salmon.trackers.choose_tracker(remaining_gazelle_sites)
                    if not tracker:
                        click.secho("\nDone with this release.", fg="green")
                        break
                    # A request is of the tracker it was given or found for, whatever became of that tracker's turn.
                    if run.request_id is not None:
                        if run.request_id == requested:
                            click.secho(
                                f"\nNot filling request {run.request_id}: it is {gazelle_site.site_code}'s.",
                                fg="yellow",
                            )
                        run.request_id = None
                    gazelle_site = salmon.trackers.get_class(tracker)()
                    # Before its dupe check, which may ask which group to upload into.
                    if (
                        _do_not_upload_refusal(tracker, metadata) is not None
                        or (flac_group is None and _files_refusal(tracker, metadata, audio_info))
                        or _year_refusal(gazelle_site, metadata, new_group=False)
                    ):
                        run.failed_trackers.append(gazelle_site.site_string)
                        remaining_gazelle_sites.remove(tracker)
                        tracker = None
                        continue

                    if not searchstrs and await interaction.assume_defaults():
                        # As recheck_dupe for the first tracker (#931): with -yyy, nobody checks the tracker by hand.
                        click.secho(
                            f"\n{NO_DUPE_SEARCH} Not uploading to {gazelle_site.site_string} with -yyy "
                            "(upload.yes_all): run without -yyy, and with upload.yes_all off, to choose its group.",
                            fg="red",
                            bold=True,
                        )
                        run.failed_trackers.append(gazelle_site.site_string)
                        remaining_gazelle_sites.remove(tracker)
                        tracker = None
                        continue

                    click.secho(f"Uploading to {gazelle_site.base_url}", fg="cyan", bold=True)
                    # A torrent already seeds from the folder: never offer to delete it. Once one is up, a tracker
                    # can be skipped (one that already has the release, say) and the run still finishes.
                    # Matched on the reviewed metadata: the review may have changed the artists, title or year.
                    # This tracker's own answer: a first tracker skipped before its turn may have left one.
                    rechecked = missing_group = None
                    try:
                        group_id = await check_existing_group(
                            gazelle_site,
                            searchstrs,
                            offer_deletion=False,
                            our_title=our_title,
                            release=ours,
                            offer_skip=bool(run.uploaded),
                            offer_missing=True,
                            rip_logs=rip_logs,
                        )
                    except UploadOnlyMissing as chosen:
                        # The group as fetched for the answer: the turn reads its editions from it.
                        group_id, rechecked, missing_group = chosen.group_id, chosen.group, chosen.group
                    except (RequestError, SkipTracker) as e:
                        # Like a failed upload: skip this tracker, and offer the next one.
                        if isinstance(e, SkipTracker):
                            chose_to_skip += 1
                            click.secho(f"\nSkipping upload to {gazelle_site.site_string}.", fg="yellow", bold=True)
                        else:
                            click.secho(f"\nUpload to {gazelle_site.site_string} failed: {e}", fg="red", bold=True)
                            print_certificate_hint(e)
                        run.failed_trackers.append(gazelle_site.site_string)
                        remaining_gazelle_sites.remove(tracker)
                        tracker = None
                        if not remaining_gazelle_sites or not go_on:
                            break
                        continue

                    if _year_refusal(gazelle_site, metadata, new_group=not group_id):
                        run.failed_trackers.append(gazelle_site.site_string)
                        remaining_gazelle_sites.remove(tracker)
                        tracker = None
                        continue

                remaining_gazelle_sites.remove(tracker)
                release, unseeded = follow_upload(release, unseeded, tracker, run)
                path = release.path

                turn = await upload_to_tracker(
                    release, gazelle_site, group_id, run, rechecked, only_missing=missing_group
                )
                # The first tracker's, and that tracker's choice: a later tracker's group is another
                rechecked = missing_group = None
                tracker = None
                if turn in (Turn.NOTHING_MISSING, Turn.DECLINED):
                    chose_to_skip += 1  # As a tracker skipped at its group question: the run still finishes
                code = gazelle_site.site_code
                if turn is Turn.SKIPPED and code == first_tracker and spectral_uploads.declined(code):
                    raise click.Abort  # As when they fail before the first tracker's turn (#1019)
                if turn is not Turn.ENDED:
                    if not remaining_gazelle_sites or not go_on:
                        break
                    continue
                if release.transcodes_only or not remaining_gazelle_sites or not go_on:
                    click.secho("\nDone uploading this release.", fg="green")
                    break
            finished = True
            say_unseeded(unseeded, run)

        except click.Abort:
            if not run.uploaded or dryrun.active():
                raise
            # What is up stays up and is seeded below: the run only stops offering more.
            aborted = True
            click.secho("\nAborting: nothing more is uploaded. Already uploaded:", fg="red")
            for line in run.uploaded:
                click.echo(f"  {line}")
        finally:
            await run.seedbox_uploader.execute_upload()
            # Before remove_local_after_copy may remove the renamed folder: the source is compared with it (#967).
            only_here = files_only_in(source_folder, path) if cfg.upload.formatting.remove_source_dir else None
            # Only a run that ended by itself with every upload done: a failed tracker needs the folder to retry,
            # and an abort or an error leaves the user deciding what is next.
            if run.failed_trackers:
                run.seedbox_uploader.remove_local_copies(
                    f"the upload to {', '.join(run.failed_trackers)} failed or was skipped"
                )
            elif not finished:
                run.seedbox_uploader.remove_local_copies("the run stopped before it finished")
            else:
                run.seedbox_uploader.remove_local_copies()
    finally:
        await spectral_uploads.close()
    # A lossy master report declined without its spectrals is still owed to the tracker: the run is not complete.
    record.note_complete(
        finished
        and len(run.failed_trackers) == chose_to_skip
        and not record.has_unknown_outcome()
        and not spectral_uploads.any_declined()
    )
    return path, bool(run.uploaded), aborted, only_here


async def _check_files(
    path: str,
    source: str,
    rls_data: dict[str, Any],
    provenance: dict[str, Any] | None,
    *,
    skip_mqa: bool,
    skip_up: bool,
    skip_log_check: bool,
) -> None:
    """Check the files before the group question: MQA, an upconvert, the logs, and the tags' provenance markers."""
    if not skip_mqa:
        all_files = cfg.upload.mqa_check_all_tracks
        checked = "every FLAC file" if all_files else "first FLAC file only"
        click.secho(f"Checking for MQA release ({checked})", fg="cyan", bold=True)
        await mqa_test(path, all_files=all_files)
        click.secho("No MQA release detected", fg="green")

    if rls_data["encoding"] == "24bit Lossless" and not skip_up:
        if not await interaction.assume_defaults():
            if await interaction.confirm(
                click.style("\n24bit detected. Do you want to check whether might be upconverted?", fg="magenta"),
                default=True,
            ):
                await upload_upconvert_test(path)
        else:
            await upload_upconvert_test(path)

    if source == "CD" and not skip_log_check:
        await _check_logs(path)

    if provenance is not None:
        _warn_about_provenance(provenance)


def _skip_first_tracker(
    gazelle_site: "BaseGazelleApi",
    error: RequestError,
    what: str,
    flac_group: dict[str, Any] | None,
    reachable: list[str] | None,
) -> None:
    """Report a request that failed at the first tracker's question, and exit when no other tracker can follow.

    A tracker that is skipped is skipped like a first tracker that refuses the release, when another can follow.
    """
    if not _another_can_follow(gazelle_site.site_code, flac_group, reachable):
        click.secho(f"\nCould not {what}: {error}", fg="red", bold=True)
        print_certificate_hint(error)
        raise click.exceptions.Exit(1) from None
    click.secho(f"\nCould not {what} ({error}): skipping it.", fg="red", bold=True)
    print_certificate_hint(error)


async def _take_group_search(
    gazelle_site: "BaseGazelleApi",
    group_fetch: "GroupCandidatesFetch",
    group_id: int | None,
    dupe_searchstrs: list[str],
    rls_data: dict[str, Any],
    *,
    flac_group: dict[str, Any] | None,
    reachable: list[str] | None,
    rip_logs: RipLogCheck | None,
) -> tuple[int | None, dict[str, Any] | None, bool, dict[str, Any] | None]:
    """Ask which group to upload into, from what the background search found, with the run's rip log comparison.

    Returns:
        The group (group_id unchanged when the search or the group lookup failed), the release as it was when the
        group was picked (None when either failed), whether one failed: the first tracker is then skipped, and the
        group as fetched when the user chose to upload only what its edition is missing (None: upload everything).
    """
    site = gazelle_site.site_string
    try:
        results, recent_uploads = await group_fetch.result()
    except RequestError as e:
        _skip_first_tracker(gazelle_site, e, f"search {site} for dupes", flac_group, reachable)
        return group_id, None, True, None
    missing_group: dict[str, Any] | None = None
    try:
        group_id = await resolve_existing_group(
            gazelle_site,
            dupe_searchstrs,
            results,
            recent_uploads,
            release=rls_data,
            offer_missing=True,
            rip_logs=rip_logs,
        )
    except UploadOnlyMissing as chosen:
        group_id, missing_group = chosen.group_id, chosen.group
    except RequestError as e:
        # The group fetched to see what its edition is missing, or one looked up from an id or URL typed.
        _skip_first_tracker(gazelle_site, e, f"look up the group on {site}", flac_group, reachable)
        return group_id, None, True, None
    # A copy: picking scraped metadata edits rls_data in place (it is combine_metadatas' base).
    return group_id, dict(rls_data), False, missing_group


async def _recheck_group(
    gazelle_site: "BaseGazelleApi",
    group_id: int | None,
    searchstrs: list[str] | None,
    metadata: dict[str, Any],
    weighed_against: dict[str, Any] | None,
    missing_group: dict[str, Any] | None,
    *,
    can_skip: bool,
    rip_logs: RipLogCheck | None,
) -> tuple[int | None, dict[str, Any] | None, dict[str, Any] | None, bool]:
    """Weigh the first tracker's group against the reviewed release: recheck_dupe, or recheck_edition for a group.

    The review may have moved the release into an edition the group holds. Here, not in missing_formats: the tests
    stub recheck_dupe and recheck_edition where this module imports them.

    Args:
        can_skip: Whether another tracker can follow: a failed search or group fetch then skips this one, as a
            failed search before the review does (_take_group_search); otherwise the error goes up, as before.
        rip_logs: The run's rip log comparison, shown at the group question either asks.

    Returns:
        The group (None: a new group), the group as recheck_edition fetched it ({} when that failed), the group as
        fetched to upload only what its edition is missing (None: upload everything), and whether the tracker is
        skipped for a failed request.
    """
    try:
        if not group_id:
            group_id = await recheck_dupe(gazelle_site, searchstrs, metadata, rip_logs=rip_logs)
            click.echo()
            return group_id, None, None, False
        group_id, rechecked = await recheck_edition(
            gazelle_site,
            group_id,
            metadata,
            weighed_against,
            only_missing=missing_group is not None,
            rip_logs=rip_logs,
        )
    except UploadOnlyMissing as chosen:
        # The group as fetched for the answer: the turn reads its editions from it. Whether it holds the album itself
        # is settled here, before the user's script, which runs only on an album that may go up (_album_may_go_up).
        group = await settle_rates(gazelle_site, chosen.group, metadata, [own_format(metadata)])
        return chosen.group_id, group, group, False
    except RequestError as e:
        site = gazelle_site.site_string
        if not can_skip:
            raise  # As before: main says it, and the run fails (tests/test_run_exit_status.py)
        click.secho(f"\nCould not check {site} for dupes after the review ({e}): skipping it.", fg="red", bold=True)
        print_certificate_hint(e)
        return group_id, None, None, True
    # A failed fetch ({}) leaves the choice made when the group was picked; an answer given again replaces it.
    return group_id, rechecked, missing_group if rechecked == {} else None, False


async def _spectrals_before_upload(
    gazelle_site: "BaseGazelleApi",
    path: str,
    audio_info: dict[str, Any],
    rls_data: dict[str, Any],
    lossy: bool | None,
    spectrals: tuple[int, ...],
    spectrals_generation: "SpectralsInBackground | None",
    *,
    spectrals_after: bool,
    given_spectral_urls: dict[int, list[str]] | None,
    flac_group: dict[str, Any] | None,
    reachable: list[str] | None,
) -> tuple[dict[int, str] | None, bool]:
    """Show the spectrals, or take the ones given by URL, and ask whether the release is lossy mastered.

    With --spectrals-after, all of that waits for the first upload.

    Returns:
        The spectral images by track, and whether the release is lossy mastered.
    """
    spectral_ids = None
    lossy_master: bool = False
    if spectrals_after:
        # We tell the uploader not to worry about it being lossy until later.
        pass
    elif given_spectral_urls:
        # As check_spectrals would: salmon's spectrals from an earlier run must not go into the torrents.
        make_way_for_spectrals(get_spectrals_path(path))
        lossy_master = await _lossy_master_without_spectrals(lossy, rls_data["format"])
        # Numbered as --spectrals numbers tracks; the files' names go into the description.
        audio_files = get_audio_files(path)
        spectral_ids = {track: audio_files[track - 1] for track in given_spectral_urls}
    else:
        lossy_result, spectral_ids = await check_spectrals(
            path,
            audio_info,
            lossy,
            spectrals,
            format=rls_data["format"],
            hosts=specs_hosts_text(_trackers_for_run(gazelle_site.site_code, flac_group, reachable)),
            generation=spectrals_generation,
        )
        lossy_master = lossy_result if lossy_result is not None else False
    return spectral_ids, lossy_master


async def _review_until_confirmed(
    path: str,
    tags: dict[str, "TagFile"],
    audio_info: dict[str, Any],
    rls_data: dict[str, Any],
    source: str,
    source_url: str | None,
    spectral_ids: dict[int, str] | None,
    *,
    skip_search: bool,
    overwrite_meta: bool,
    recompress: bool,
    auto_rename: bool,
    skip_integrity_check: bool,
    essential_only: bool,
    skip_initial_review: bool,
    apply_ai_suggestions: bool,
    rename_into: str | None,
    original: str | None,
    max_path_length: int,
    prepare_pictures: bool,
    trackers: list[str],
    edition_from_flac: bool,
    year_from_flac: Callable[[dict[str, Any]], Awaitable[bool]],
) -> tuple[str, dict[str, Any], dict[str, "TagFile"], dict[str, Any], str | None]:
    """Pick the metadata and review it until the user uploads, picking again from the results if asked.

    Returns:
        The folder, the metadata, the tags and the audio info as the review left them, and the source URL.
    """
    run_source_url = source_url
    metadata_search = MetadataSearch()
    metadata, picked_source_url = await get_metadata(
        path,
        tags,
        rls_data,
        skip_search=skip_search,
        skip_search_url=source_url,
        search=metadata_search,
        overwrite=overwrite_meta,
    )
    while True:
        # Each pick's starred URL replaces the run's --source-url; a pick with none keeps the run's.
        source_url = run_source_url if picked_source_url is None else picked_source_url
        if picked_source_url is not None:
            click.secho(f"New Source URL: {source_url}", fg="yellow")
        try:
            path, metadata, tags, audio_info = await edit_metadata(
                path,
                tags,
                metadata,
                source_url,
                source,
                rls_data,
                recompress,
                auto_rename,
                spectral_ids,
                skip_integrity_check,
                essential_only,
                skip_initial_review,
                apply_ai_suggestions,
                rename_into=rename_into,
                original=original,
                max_path_length=max_path_length,
                rls_type_hint=suggest_release_type(
                    rls_data.get("title"),
                    [info.get("duration") or 0 for info in audio_info.values()],
                    album_folder=original or path,
                ),
                offer_other_results=metadata_search.results is not None,
                prepare_pictures=prepare_pictures,
                trackers=trackers,
                edition_from_flac=edition_from_flac,
                year_from_flac=year_from_flac,
            )
            break
        except PickOtherResults:
            # Raised at a review before anything was written to the files.
            metadata, picked_source_url = await pick_metadata(metadata_search, rls_data, path, len(tags))
    return path, metadata, tags, audio_info, source_url


async def _delete_after_abort(
    path: str, source_folder: str, original: str | None, flac_group: dict[str, Any] | None, *, ask_again: bool = False
) -> None:
    """Delete the folder an aborted run worked on, as the user asked, unless it must be kept.

    `ask_again` asks once more on the terminal, naming the folder; a no ends the run with the folder kept.
    """
    if dryrun.active():
        dryrun.say("not deleting the music folder.")
        return click.secho("\nAborting upload...", fg="red")
    if flac_group is not None:
        click.secho(
            "\nNot deleting the music folder: with --skip-flac-upload the source is never modified.",
            fg="yellow",
            bold=True,
        )
        return click.secho("\nAborting upload...", fg="red")
    if cfg.directory.protects(path):
        click.secho(f"\nNot deleting {path}: it is in library_dirs, or holds one.", fg="yellow", bold=True)
        return click.secho("\nAborting upload...", fg="red")
    if (reason := data_directory_refusal(path)) is not None:
        click.secho(f"\nNot deleting {path}: {reason}.", fg="yellow", bold=True)
        return click.secho("\nAborting upload...", fg="red")
    # salmon web arms the option in the browser before sending it. -yyy asks too: someone typed the d.
    if (
        ask_again
        and interaction.answered_in_terminal()
        and not await interaction.confirm(
            click.style(f"\nDelete {path} and everything in it?", fg="magenta", bold=True), default=False
        )
    ):
        return click.secho("\nAborting upload...", fg="red")
    if original is not None:
        click.secho(
            f"\nDeleting the copy the upload worked on. {original} is kept.",
            fg="yellow",
            bold=True,
        )
    elif cfg.upload.formatting.remove_source_dir and path != source_folder and os.path.isdir(source_folder):
        # The answer deletes the renamed folder only: the source is removed when a run ends, and this one aborts
        click.secho(
            f"\nremove_source_dir is on, but {source_folder} is kept: remove it yourself if you meant the album too.",
            fg="yellow",
        )
    if platform.system() == "Windows" and cfg.upload.windows_use_recycle_bin:
        try:
            import send2trash

            send2trash.send2trash(path)
            return click.secho("\nMoved folder to recycle bin, aborting upload...", fg="red")
        except Exception as e:
            click.secho(f"\nError moving folder to recycle bin: {e}", fg="red")
            return click.secho("\nAborting upload...", fg="red")
    else:
        shutil.rmtree(path)
        return click.secho("\nDeleted folder, aborting upload...", fg="red")


async def _prompt_source(detected: DetectedSource | None = None) -> str:
    """Ask for the release's media source. An empty answer takes the detected one, when there is one."""
    click.echo(f"\nValid sources: {', '.join(SOURCES.values())}")
    if detected:
        click.secho(f"The files say {detected.source}: {detected.reason}.", fg="cyan")
    while True:
        sauce = await interaction.prompt(
            click.style("What is the source of this release? [a]bort", fg="magenta"),
            default=detected.source if detected else "",
        )
        try:
            return SOURCES[sauce.lower()]
        except KeyError:
            if sauce.lower().startswith("a"):
                raise click.Abort from None
            click.secho(f"{sauce} is not a valid source.", fg="red")
