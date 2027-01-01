"""One tracker's turn in an upload run, and what the turns of a run share."""

import enum
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast

import asyncclick as click

from salmon import cfg, dryrun, interaction
from salmon.converter.transcoding import recorded_resamples
from salmon.errors import RequestError, UnknownOutcomeError
from salmon.placement import PlacedFolders, PlacementDeclined, PlacementError
from salmon.trackers.base import tag_rules
from salmon.trackers.connection import print_certificate_hint
from salmon.uploader import record
from salmon.uploader.conversion_choice import (
    _applicable_conversions,
    choose_conversions,
    get_downconversion_options,
    wanted_conversions,
)
from salmon.uploader.conversion_upload import execute_downconversion_tasks
from salmon.uploader.cover_upload import resolve_cover_url
from salmon.uploader.description_context import Conversion, downconversion, transcode
from salmon.uploader.dupe_checker import choose_source_flac, print_torrents, year_unsure
from salmon.uploader.held_edition import edition_in_group, edition_of_source, in_edition_of, read_group
from salmon.uploader.lineage import say_without_lineage, without_lineage
from salmon.uploader.missing_formats import (
    EditionHoldings,
    conversion_holdings,
    held_sources,
    holdings_for_turn,
    say_not_uploading,
    wanted_formats,
)
from salmon.uploader.rate_places import at_rate, own_format
from salmon.uploader.rate_question import confirm_read_in_full, settle_rates
from salmon.uploader.replacing import Replacements, filed_under, may_be_filed_under
from salmon.uploader.request_checker import check_requests
from salmon.uploader.same_rip import cites_held_flac
from salmon.uploader.seedbox import UploadManager
from salmon.uploader.spectrals import SpectralsDeclined, SpectralUploads, post_upload_spectral_check
from salmon.uploader.upload import upload_and_report
from salmon.uploader.upload_checks import _bare_edition_refusal, _do_not_upload_refusal

if TYPE_CHECKING:
    from salmon.converter.downconverting import BitDepth
    from salmon.converter.transcoding import Bitrate
    from salmon.trackers.base import BaseGazelleApi


@dataclass(frozen=True, kw_only=True)
class ReleaseToUpload:
    """What the review settled, the same for every tracker of the run."""

    path: str
    metadata: dict[str, Any]
    rls_data: dict[str, Any]
    track_data: dict[str, Any]
    hybrid: bool
    searchstrs: list[str]
    source: str
    source_url: str | None
    conversion: dict[str, Any] | None
    conversions: tuple[str, ...] | None
    max_path_length: int
    source_flac: dict[str, Any] | None  # The held FLAC the transcodes are filed with, if any
    flac_url: str | None  # Its page: what it is, never whether our own FLAC goes up (transcodes_only)
    flac_group: dict[str, Any] | None
    given_cover_url: str | None
    remove_downloaded_cover_image: bool
    torrent_notes: str | None = None  # The user's notes for the top of every torrent description
    # The audio files of the folder the user gave, as given (see given_files.given_audio_files): None if unreadable.
    given_files: dict[str, int] | None = None
    # The same, for the sample rate: None when the user's script changed them (see given_files.still_as_given).
    files_at_our_rate: dict[str, int] | None = None
    # The transcodes are described as made from the uploader's own FLAC, not as source_flac's (#1231).
    own_source: bool = False
    # Our own FLAC does not go up, only transcodes of it: --skip-flac-upload, or `m` where the edition holds it.
    transcodes_only: bool = False


@dataclass(kw_only=True)
class TrackerRun:
    """What one tracker's turn leaves for the next, changed in place: an abort mid-turn still finds what is up."""

    seedbox_uploader: UploadManager
    spectral_uploads: SpectralUploads
    request_id: int | str | None
    spectrals_after: bool
    lossy_master: bool
    lossy_comment: str | None
    spectral_urls: dict[int, list[str]] | None
    spectral_ids: dict[int, str] | None
    uploaded: list[str] = field(default_factory=list)  # The URL of each torrent uploaded, for an abort to list
    # Trackers whose upload failed or was skipped, or that are missing a conversion the run wanted: the folder is
    # needed to retry them. A first tracker refused before the loop is one of them.
    failed_trackers: list[str] = field(default_factory=list)
    cover_urls: dict[str, str | None] = field(default_factory=dict)  # Uploaded cover URL per image host
    placed: PlacedFolders = field(default_factory=PlacedFolders)  # What the run placed in the trackers' folders
    # The flagged torrents its conversions replace, and what is left to report (#1299)
    replacements: Replacements = field(default_factory=Replacements)


class Turn(enum.Enum):
    """How a tracker's turn ended, for the loop to choose what comes next."""

    ENDED = enum.auto()  # Ran to its end, whether or not anything went up: the loop may say it is done
    # Refused at the cover, without the spectrals that failed or without its folder: skipped, and nothing was sent
    SKIPPED = enum.auto()
    # The user chose to upload only what the edition is missing, and it holds everything: skipped as the user's
    # choice, as at the group question, and nothing was sent (#1169)
    NOTHING_MISSING = enum.auto()
    # The group, read in full, may hold the album already, and the user does not go on: skipped as the user's choice
    DECLINED = enum.auto()


def converted_from(conversion: dict[str, Any] | None, url: str | None) -> Conversion | None:
    """How a folder a converter made was converted (its record), for the description of its upload on its own."""
    if not conversion:
        return None
    click.secho(f"\nThis folder was converted from {conversion.get('source')}; describing the conversion.", fg="cyan")
    if conversion.get("kind") == "transcode":
        bitrate = cast("Bitrate", conversion.get("bitrate"))
        return transcode(url or "", bitrate, with_source=False, resamples=recorded_resamples(conversion))
    bit_depth = cast("BitDepth", conversion.get("bit_depth", 16))
    return downconversion(url or "", conversion.get("sample_rate"), bit_depth, with_source=False)


def _say_declined(declined: SpectralsDeclined, uploaded: list[str]) -> None:
    """Say a tracker is skipped for want of its spectrals, and what the run uploaded already, which stays up."""
    click.secho(f"\n{declined}", fg="red", bold=True)
    if uploaded:
        click.secho("Already uploaded, and still up:", fg="yellow")
        for line in uploaded:
            click.echo(f"  {line}")


async def _upload_spectrals(gazelle_site: "BaseGazelleApi", run: TrackerRun) -> None:
    """Upload the spectrals to this tracker's specs host, unless a tracker using the same host already did.

    Raises:
        SpectralsDeclined: They failed, and the user did not choose to upload without them.
    """
    run.spectral_urls = await run.spectral_uploads.urls_for_upload(
        gazelle_site, run.spectral_ids, lossy_master=run.lossy_master
    )


async def _upload_edition(
    gazelle_site: "BaseGazelleApi", release: ReleaseToUpload, group_id: int | None, fetched_group: dict[str, Any] | None
) -> dict[str, Any] | Turn:
    """The metadata to upload under on this tracker (see held_edition); the turn's end when its list forbids that
    edition, when nothing tells that edition apart, or when the group may hold the album after all and it does not go
    up (confirm_read_in_full)."""
    if release.source_flac is not None:
        metadata = await edition_of_source(gazelle_site, release.source_flac, release.metadata, release.flac_group)
    elif release.transcodes_only:
        # No FLAC there to be filed with: as an upload of the FLAC, from the group fetched already. The album's own
        # torrent does not go up, so nothing asks about it (confirm_read_in_full).
        metadata = await edition_in_group(gazelle_site, group_id, release.metadata, release.flac_group or {})
    else:
        if group_id and fetched_group is None:
            fetched_group = await read_group(gazelle_site, group_id, release.metadata)
            ours = at_rate(release.metadata, release.track_data, release.files_at_our_rate)
            if not await confirm_read_in_full(gazelle_site, group_id, fetched_group, ours):
                click.secho(f"\nSkipping upload to {gazelle_site.site_string}.", fg="red", bold=True)
                return Turn.SKIPPED if await interaction.assume_defaults() else Turn.DECLINED
        metadata = await edition_in_group(gazelle_site, group_id, release.metadata, fetched_group)
    # The reviewed fields passed the list; the site's wording (its edition title, a label's words) may not.
    if metadata is not release.metadata and _do_not_upload_refusal(gazelle_site.site_code, metadata) is not None:
        return Turn.SKIPPED
    # After the edition is taken: a picked FLAC's may give nothing to tell it by, or be declined.
    if _bare_edition_refusal(gazelle_site.site_code, metadata):
        return Turn.SKIPPED
    return metadata


async def _only_missing(
    release: ReleaseToUpload, gazelle_site: "BaseGazelleApi", run: TrackerRun, group: dict[str, Any]
) -> tuple[ReleaseToUpload, EditionHoldings] | Turn:
    """The release to upload when only what the edition is missing goes up, and what it holds; or the turn's end.

    A held source is not uploaded: its conversions are filed as transcodes of the held torrent, as --skip-flac-upload
    files them, and cite it as their source unless our files are not its (see same_rip).
    """
    site = gazelle_site.site_string
    rules = tag_rules(gazelle_site)
    ours = at_rate(release.metadata, release.track_data, release.files_at_our_rate)
    # Asks nothing on the first tracker, where the album's own format was settled before the user's script.
    group = await settle_rates(gazelle_site, group, ours, [own_format(ours)])
    # Several held sources, or one that may be another edition (our release has no year), are asked about first:
    # what else the edition holds is read in the one picked.
    sources = held_sources(group, ours, rules=rules)
    ask = len(sources) > 1 or year_unsure(list(sources), group, ours)
    held_source = sources[0] if len(sources) == 1 and not ask else None
    if ask and (held_source := await choose_source_flac(group, ours, gazelle_site.base_url, rules=rules)) is None:
        click.secho(f"\nNot picking a held FLAC: skipping {site}.", fg="red", bold=True)
        run.failed_trackers.append(site)
        return Turn.SKIPPED
    # In the edition of the source picked, as holdings_for_turn weighs them.
    conversions = wanted_formats(release.rls_data, release.track_data, release.conversions, rules)
    group = await settle_rates(gazelle_site, group, ours, conversions, source=held_source, source_is_ours=False)
    if held_source is not None:
        # As the answer left it: the FLAC picked may be the one asked about.
        held_source = next((t for t in group["torrents"] if t.get("id") == held_source["id"]), held_source)
    holdings = holdings_for_turn(
        group,
        release.metadata,
        release.rls_data,
        release.track_data,
        release.conversions,
        held_source,
        rules=rules,
    )
    # Asked before anything is said to be held, and decided again once the turn settles the edition.
    settled = await run.replacements.settle(
        gazelle_site,
        holdings,
        {holding.name for holding in holdings.wanted_conversions},
        may_be_filed_under(release.metadata, group, held_source),
    )
    say_not_uploading(site, settled.left, release.metadata, settled.notes)
    if settled.left.nothing_missing:
        # Not sure: the lines above say which torrent's sample rate is not known.
        has = "may already have" if settled.left.unsure else "has"
        click.secho(f"\n{site} {has} every format of this upload: skipping it.", fg="yellow", bold=True)
        run.failed_trackers.append(site)
        return Turn.NOTHING_MISSING
    if held_source is None:
        return release, holdings
    if run.spectrals_after:
        # As --skip-flac-upload refuses --spectrals-after: its check runs on our FLAC, once it is up.
        click.secho(
            f"\nNot uploading only the missing formats to {site} with --spectrals-after: the spectral check needs our "
            f"FLAC up first. Skipping {site}.",
            fg="red",
            bold=True,
        )
        run.failed_trackers.append(site)
        return Turn.SKIPPED
    flac_url = f"{gazelle_site.base_url}/torrents.php?torrentid={held_source['id']}"
    # Last of what this function decides, so a skip above asks nothing. Nothing has been sent to the tracker yet;
    # its cover, spectrals and edition wording may still skip it after the answer.
    cites = await cites_held_flac(
        release.given_files, held_source, group.get("group") or {}, flac_url, release=ours, rules=rules
    )
    return (
        replace(
            release,
            source_flac=held_source,
            flac_url=flac_url,
            flac_group=group,
            own_source=not cites,
            transcodes_only=True,
        ),
        holdings,
    )


def _conversions_lost(run: TrackerRun, gazelle_site: "BaseGazelleApi", release: ReleaseToUpload) -> None:
    """Count the tracker as failed when conversions were wanted and cannot be offered for it."""
    if _applicable_conversions(
        get_downconversion_options(release.rls_data, release.track_data, quiet=True, rules=tag_rules(gazelle_site)),
        release.conversions,
    ):
        run.failed_trackers.append(gazelle_site.site_string)


async def _placed_album(gazelle_site: "BaseGazelleApi", release: ReleaseToUpload, run: TrackerRun) -> str | None:
    """The folder this tracker's torrent is made and seeded from; None when it can't have one, which skips it.

    Made here, after the cover and spectrals steps, which write into the first folder: nothing is written into a
    placed one.
    """
    try:
        return await run.placed.place(release.path, gazelle_site.site_code)
    except PlacementError as error:
        click.secho(f"\n{error}", fg="red", bold=True)
        if isinstance(error, PlacementDeclined) and error.kept:
            click.secho(
                f"To upload there, put {gazelle_site.site_code} first with -t, or use salmon cross-upload.",
                fg="yellow",
            )
        click.secho(f"Skipping upload to {gazelle_site.site_string}.", fg="red", bold=True)
        # Not a skip the user chose, even when it was declined: the run is not complete.
        run.failed_trackers.append(gazelle_site.site_string)
        return None


async def _upload_conversions(
    release: ReleaseToUpload,
    gazelle_site: "BaseGazelleApi",
    group_id: int,
    run: TrackerRun,
    metadata: dict[str, Any],
    cover_url: str | None,
    holdings: EditionHoldings | None,
    url: str | None,
) -> None:
    """Choose the conversions of one tracker's turn, make them and upload them.

    Args:
        metadata: What they are uploaded under (_upload_edition).
        holdings: What the edition holds of them; None when nothing is known to be held.
        url: The torrent they are made from; None for the uploader's own FLAC, when they cite none (described_source).

    Raises:
        SpectralsDeclined: Transcodes only, and their spectrals failed: see _upload_spectrals. None was made.
    """
    rules = tag_rules(gazelle_site)
    site = gazelle_site.site_string
    verdict = without_lineage(
        site, rules, metadata.get("source"), own_source=release.own_source, notes=release.torrent_notes
    )
    no_lossless = verdict.reason if verdict is not None and verdict.refused else None
    conversion_options = get_downconversion_options(
        release.rls_data, release.track_data, quiet=True, rules=rules, no_lossless=no_lossless
    )
    if not conversion_options:
        return  # Nothing to convert (an MP3 upload): nothing to ask
    wanted = {option["name"] for option in wanted_conversions(conversion_options, conversions=release.conversions)}
    settled = await run.replacements.settle(gazelle_site, holdings, wanted, filed_under(metadata)) if holdings else None
    held = settled.left.held_conversions if settled else set()
    refused = say_without_lineage(verdict, site, release.rls_data, release.track_data, held, release.conversions, rules)
    selected_tasks = await choose_conversions(
        release.rls_data,
        release.track_data,
        conversion_options,
        held,
        release.conversions,
        ask_first=not release.transcodes_only,
        rules=rules,
        no_lossless=no_lossless,
        held_notes=settled.notes if settled else None,
    )
    # Said yes to with `m`, before the edition was settled, and not made after all: as one refused.
    if settled and settled.withdrawn - {task["name"] for task in selected_tasks}:
        refused = True
    if not selected_tasks:
        if refused:
            run.failed_trackers.append(site)
        return
    display_names = [task["name"] for task in selected_tasks]
    click.secho(
        f"\nSelected formats for downconversion: {', '.join(display_names)}",
        fg="green",
        bold=True,
    )
    if release.transcodes_only:
        await _upload_spectrals(gazelle_site, run)

    # Execute downconversion tasks
    before = len(run.uploaded)
    await execute_downconversion_tasks(
        selected_tasks,
        release.path,
        gazelle_site,
        group_id,
        metadata,
        cover_url,
        release.track_data,
        release.hybrid,
        # Not reported without the spectrals the user would not report the FLAC without.
        run.lossy_master and not run.spectral_uploads.declined(gazelle_site.site_code),
        run.spectral_urls,
        run.spectral_ids,
        run.lossy_comment,
        run.request_id,
        release.source_url,
        run.seedbox_uploader,
        release.source,
        url,
        uploaded=run.uploaded,
        max_path_length=release.max_path_length,
        torrent_notes=release.torrent_notes,
        placed=run.placed,
        replacing=run.replacements.watch(gazelle_site, settled),
    )
    if refused or len(run.uploaded) - before < len(selected_tasks):
        run.failed_trackers.append(site)


async def upload_to_tracker(
    release: ReleaseToUpload,
    gazelle_site: "BaseGazelleApi",
    group_id: int | None,
    run: TrackerRun,
    fetched_group: dict[str, Any] | None = None,  # {} = the fetch failed: do not fetch again
    *,
    only_missing: dict[str, Any] | None = None,
) -> Turn:
    """Upload the release to one tracker: its cover, spectrals, request, torrent and conversions.

    A tracker's error ends its turn, recorded in run.failed_trackers. An abort goes up to the loop, with run as it
    stood.

    only_missing is the group, as fetched, when the user chose to upload only what its edition is missing (#1169): a
    held source is not uploaded, and its conversions are made from our files and filed as transcodes of the held
    torrent, as --skip-flac-upload does; a held conversion is not made.
    """
    # What the edition holds, None when nothing is known to be held. Read again from the group printed after the upload.
    holdings: EditionHoldings | None = None
    rules = tag_rules(gazelle_site)
    if only_missing is not None:
        only = await _only_missing(release, gazelle_site, run, only_missing)
        if isinstance(only, Turn):
            return only
        release, holdings = only
    # Handle cover image for this tracker
    proceed, cover_url = await resolve_cover_url(
        gazelle_site,
        group_id,
        run.cover_urls,
        release.path,
        release.metadata["cover"],
        release.remove_downloaded_cover_image,
        given_url=release.given_cover_url,
    )
    if not proceed:
        # Like a failed upload: skip this tracker, and offer the next one.
        click.secho(f"\nSkipping upload to {gazelle_site.site_string}.", fg="red", bold=True)
        run.failed_trackers.append(gazelle_site.site_string)
        return Turn.SKIPPED

    try:
        # With transcodes only, once one is chosen: none may be left to send (#1343).
        if not run.spectrals_after and not release.transcodes_only:
            await _upload_spectrals(gazelle_site, run)
        if not release.transcodes_only and not run.request_id and cfg.upload.requests.check_requests:
            run.request_id = await check_requests(gazelle_site, release.searchstrs)

        metadata = await _upload_edition(gazelle_site, release, group_id, fetched_group)
        if isinstance(metadata, Turn):
            run.failed_trackers.append(gazelle_site.site_string)
            return metadata
        if release.transcodes_only:
            source = "your own FLAC" if release.own_source else release.flac_url
            click.secho(f"\nNot uploading the FLAC: transcoding from {source}", fg="yellow")
            # None describes the conversions as made from the uploader's own FLAC (described_source).
            url = None if release.own_source else release.flac_url
            same_edition = in_edition_of(release.source_flac, metadata)
            # What was decided holds when the conversions go into the held FLAC's edition; filed under ours (the
            # site's fields declined), they are weighed against ours, as --skip-flac-upload weighs them.
            if holdings is None or not same_edition:
                holdings = conversion_holdings(
                    release.flac_group or {},
                    metadata,
                    release.source_flac,
                    release.rls_data,
                    release.track_data,
                    same_edition=same_edition,
                    rules=rules,
                    source_is_ours=not release.own_source,
                )
        else:
            group_link = f"{gazelle_site.base_url}/torrents.php?id={group_id}" if group_id else release.source_url
            if (folder := await _placed_album(gazelle_site, release, run)) is None:
                return Turn.SKIPPED
            torrent_id, group_id, torrent_path, torrent_content, url = await upload_and_report(
                gazelle_site,
                folder,
                group_id,
                metadata,
                cover_url,
                release.track_data,
                release.hybrid,
                run.lossy_master,
                run.spectral_urls,
                run.spectral_ids,
                run.lossy_comment,
                run.request_id,
                release.source_url,
                run.seedbox_uploader,
                source=release.source,
                conversion=converted_from(release.conversion, group_link),
                torrent_notes=release.torrent_notes,
            )

            run.request_id = None
            run.uploaded.append(url)

            if not group_id:
                # Conversions sent with no group id would each start a new group beside this one.
                click.secho(f"\nNo group id came back for {url}: no conversions are offered for it.", fg="yellow")
                _conversions_lost(run, gazelle_site, release)
            elif not dryrun.active():
                try:
                    group = await print_torrents(gazelle_site, group_id, highlight_torrent_id=torrent_id)
                except click.Abort:
                    # Only the group read raises it, and said so. The upload stands: the rest of the turn goes on.
                    group_id = None
                    click.secho(
                        f"\nThe group could not be read: no conversions are offered for {gazelle_site.site_string}.",
                        fg="yellow",
                    )
                    _conversions_lost(run, gazelle_site, release)
                else:
                    # Read from the group just printed: no request of its own.
                    holdings = conversion_holdings(
                        group,
                        metadata,
                        {"id": torrent_id},
                        release.rls_data,
                        release.track_data,
                        same_edition=True,
                        rules=rules,
                    )

            if run.spectrals_after:
                # Once, on the first torrent up, whether or not the run goes on to another tracker.
                # Its transcodes, and the later trackers' uploads, then carry what it found.
                run.spectrals_after = False
                (
                    run.lossy_master,
                    run.lossy_comment,
                    run.spectral_urls,
                    run.spectral_ids,
                ) = await post_upload_spectral_check(
                    gazelle_site,
                    release.path,
                    torrent_id,
                    None,
                    release.track_data,
                    release.source,
                    release.source_url,
                    format=release.rls_data["format"],
                    uploads=run.spectral_uploads,
                )

        # An upload whose group is not known is offered none.
        if group_id:
            await _upload_conversions(release, gazelle_site, group_id, run, metadata, cover_url, holdings, url)
    except SpectralsDeclined as declined:
        # Like a refused upload: this tracker is skipped, and the next one offered (#1019).
        _say_declined(declined, run.uploaded)
        run.failed_trackers.append(gazelle_site.site_string)
        return Turn.SKIPPED
    except RequestError as e:
        click.secho(f"\nUpload to {gazelle_site.site_string} failed: {e}", fg="red", bold=True)
        print_certificate_hint(e)
        run.failed_trackers.append(gazelle_site.site_string)
        if isinstance(e, UnknownOutcomeError):
            record.note_unknown_outcome(e)

    return Turn.ENDED
