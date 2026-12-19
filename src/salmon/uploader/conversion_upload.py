"""Making and uploading the conversions an upload chose, each from the album folder."""

from typing import TYPE_CHECKING, Any

import anyio
import asyncclick as click

import salmon.trackers
from salmon import cfg, dryrun
from salmon.converter.conversions import conversion_of, described_source, recorded_files
from salmon.converter.downconverting import convert_folder
from salmon.converter.transcoding import transcode_folder
from salmon.cross_upload_files import SourceFiles, foreign_refusal
from salmon.errors import UploadError
from salmon.placement import PlacedFolders, PlacementError, ensure_directory
from salmon.tagger.audio_info import gather_audio_info, is_hybrid
from salmon.tagger.folderstructure import check_folder_structure
from salmon.trackers.base import TagRules
from salmon.uploader.conversion_choice import conversion_kind, downconversion_format
from salmon.uploader.description import generate_t_description
from salmon.uploader.description_context import downconversion, transcode
from salmon.uploader.hybrid_report import folder_hybrid_note, say_held_note
from salmon.uploader.seedbox import UploadManager
from salmon.uploader.upload import upload_and_report
from salmon.uploader.user_scripts import removed_unless_scripted, run_on_conversion

if TYPE_CHECKING:
    from salmon.converter.tiers import TierPlan
    from salmon.trackers.base import BaseGazelleApi


def _max_path_length_for_run(gazelle_site: "BaseGazelleApi", trackers: list[str] | None = None) -> int:
    """The path limit to check the folder against: this tracker's, or the strictest among every
    tracker configured, when the run might go on to upload to another of them afterward.

    Which trackers a run actually reaches is only known one at a time: after each upload, the
    user is offered a choice among the remaining configured trackers. The folder is checked once,
    before the first upload, so it is checked against the strictest limit already knowable then.
    Trackers named with -t are known up front: the strictest of theirs.
    """
    own_limit = getattr(gazelle_site, "TAG_RULES", TagRules()).max_path_length
    if not trackers and not cfg.upload.multi_tracker_upload:
        return own_limit
    limits = [own_limit]
    for code in trackers or salmon.trackers.tracker_list:
        tracker_class = salmon.trackers.tracker_classes.get(code)
        if tracker_class is not None:
            limits.append(tracker_class.TAG_RULES.max_path_length)
    return min(limits)


def _by_source_name(folder: str, audio_info: dict[str, Any]) -> dict[str, Any]:
    """A converted folder's audio info, by the names its files had in the source, as salmon recorded them.

    The folder check may have shortened them since, on an earlier tracker's turn. Without a record listing exactly
    these files, the info stays by the names they have.
    """
    record = conversion_of(folder)
    files = None if record is None else recorded_files(record)
    if files is None or set(files.values()) != audio_info.keys() or len(set(files.values())) != len(files):
        return audio_info
    return {source: audio_info[path] for source, path in files.items()}


def _converted_track_data(folder: str, task: dict[str, Any], track_data: dict[str, Any]) -> dict[str, Any]:
    """The album's track data with what the converted files hold instead (their sample rate, for one).

    Raises:
        UploadError: folder is not this conversion: one that was there already may hold other files.
    """
    try:
        converted_info = _by_source_name(folder, gather_audio_info(folder))
    except UploadError as e:
        raise UploadError(f"Could not read {folder} ({e}): not uploading it.") from e
    if converted_info.keys() != track_data.keys():
        raise UploadError(f"{folder} does not hold the same audio files as the source: not uploading it.")
    # Nor is it this conversion if its files are not in the format the task makes: each track's own, by its plan.
    if (plan := task.get("plan")) is not None:
        if differ := sorted(
            name
            for name, info in converted_info.items()
            if (info["precision"], info["sample rate"]) != plan.output[name]
        ):
            raise UploadError(
                f"{folder} does not hold its tracks as their conversion was planned ({', '.join(differ)}): "
                "not uploading it."
            )
        return {name: {**track, **converted_info[name]} for name, track in track_data.items()}
    expected = (task["target_bitdepth"], task["target_sample_rate"])
    found = sorted({(info["precision"], info["sample rate"]) for info in converted_info.values()})
    if found != [expected]:
        found_formats = ", ".join(f"{bits} bit {rate / 1000:g} kHz" for bits, rate in found)
        raise UploadError(
            f"{folder} holds {found_formats} files, not {expected[0]} bit {expected[1] / 1000:g} kHz: not uploading it."
        )
    return {name: {**track, **converted_info[name]} for name, track in track_data.items()}


def _hybrid_note(gazelle_site: "BaseGazelleApi", folder: str, source: str | None) -> str | None:
    """The note of the approval report the tracker wants for the conversion at folder as a hybrid WEB release, from
    the files of the folder it uploads (hybrid_report): an MP3 transcode's rates are not the FLAC's.

    Raises:
        UploadError: Its files could not be read, saying it is not uploaded.
    """
    try:
        return folder_hybrid_note(getattr(gazelle_site, "TAG_RULES", TagRules()), source, folder)
    except UploadError as e:
        raise UploadError(f"Could not read {folder} ({e}): not uploading it.") from e


def _output_dir(placed: PlacedFolders, album: str, task: dict[str, Any], site_code: str) -> str:
    """Where this conversion of album is made for this tracker, created if it is not there.

    Raises:
        PlacementError: It could not be created.
    """
    if dryrun.active():
        return dryrun.scratch_dir()  # A dry run's go into its scratch directory, removed with it.
    folder = placed.conversion_dir(album, conversion_kind(task), site_code)
    if cfg.per_tracker_directories():
        ensure_directory(folder)
    return folder


async def _placed_conversion(
    placed: PlacedFolders,
    album: str,
    task: dict[str, Any],
    made: str,
    gazelle_site: "BaseGazelleApi",
    metadata: dict[str, Any],
    *,
    source: str | None,
    max_path_length: int,
) -> str | None:
    """The folder this tracker uploads the conversion at made from, checked; None when it can't have one.

    The user's script runs on it first, once a run: the other trackers' folders are copies of this one, or it.
    """
    new = made in placed.converted
    try:
        with removed_unless_scripted(placed, metadata):
            await anyio.sleep(0.1)
            await check_folder_structure(made, metadata["scene"], max_path_length=max_path_length)
            if new or made not in placed.scripted:
                await run_on_conversion(
                    made, conversion_kind(task), metadata, new=new, source=source, max_path_length=max_path_length
                )
                placed.converted.discard(made)
                placed.scripted.add(made)
    except UploadError as error:
        click.secho(f"\n  {error}", fg="red", bold=True)
        click.secho(f"  Not uploading {task['name']}.", fg="red", bold=True)
        return None
    if dryrun.active():
        return made
    placed.made_conversion(album, conversion_kind(task), made)
    try:
        return await placed.place(made, gazelle_site.site_code)
    except PlacementError as error:
        click.secho(f"  {error}", fg="red", bold=True)
        click.secho(f"  Not uploading {task['name']} to {gazelle_site.site_string}.", fg="red", bold=True)
        return None


def _say_description(description: str) -> None:
    click.secho(f"  Generated description: {description[:100]}...", fg="blue")


def _holds_foreign_files(task: dict[str, Any], folder: str, placed: PlacedFolders, files: SourceFiles | None) -> bool:
    """Say so and give True when the conversion cannot go up for the source torrent (#1232; see foreign_refusal)."""
    if files is None:
        return False
    if (refusal := foreign_refusal(task["name"], folder, files, placed.uploaded_for.get(folder))) is None:
        return False
    click.secho(f"  {refusal}", fg="red", bold=True)
    return True


async def execute_downconversion_tasks(
    selected_tasks: list[dict[str, Any]],
    path: str,
    gazelle_site: "BaseGazelleApi",
    group_id: int | None,
    metadata: dict[str, Any],
    cover_url: str | None,
    track_data: dict[str, Any],
    hybrid: bool,
    lossy_master: bool,
    spectral_urls: dict[int, list[str]] | None,
    spectral_ids: dict[int, str] | None,
    lossy_comment: str | None,
    request_id: int | str | None,
    source_url: str | None,
    seedbox_uploader: UploadManager,
    source: str | None,
    base_url: str | None,
    *,
    uploaded: list[str] | None = None,
    max_path_length: int | None = None,
    torrent_notes: str | None = None,
    placed: PlacedFolders | None = None,
    files: SourceFiles | None = None,
    reports_held: bool = False,
) -> None:
    """Execute the selected downconversion tasks.

    Each is made from path, never from a placed copy of it: a conversion's record knows it by its source. It is made
    once a run, in the directory of the first tracker that uploads it, and placed from there for the later ones.

    Args:
        selected_tasks: List of downconversion task dicts.
        path: Path to the album folder.
        gazelle_site: The tracker API instance.
        group_id: Optional existing group ID.
        metadata: Release metadata.
        cover_url: Cover image URL.
        track_data: Track information.
        hybrid: Whether this is a hybrid release.
        lossy_master: Whether this is lossy mastered.
        spectral_urls: Spectral image URLs.
        spectral_ids: Spectral IDs.
        lossy_comment: Lossy approval comment.
        request_id: Request ID to fill.
        source_url: Source URL.
        seedbox_uploader: Seedbox upload manager.
        source: Media source.
        base_url: The URL of the torrent the conversions are made from; None for the uploader's own FLAC, when their
            files are not the edition's FLAC they are filed under (see described_source).
        uploaded: Where to add the URL of each torrent uploaded.
        max_path_length: The longest in-torrent path each conversion may have: the run's limit, the one its album
            folder was checked against. None: gazelle_site's run limit, without the trackers named with -t.
        placed: What the run placed in the trackers' directories. None: nothing yet.
        files: A cross-upload's source torrent's files, the only ones of the album a conversion copies: one found on
            disk that holds others, or one this run uploaded for another torrent's, is not uploaded. None: any.
        reports_held: The user reports the source by hand once its spectrals are up: no approval report goes, and a
            hybrid conversion's note is printed for that report instead.
    """
    if uploaded is None:
        uploaded = []
    if max_path_length is None:
        max_path_length = _max_path_length_for_run(gazelle_site)

    if placed is None:
        placed = PlacedFolders()
    base_path = path

    # No original torrent is named when the conversions are of the uploader's own FLAC.
    hidden = "Lossy comment of original torrent" if base_url is not None else "Lossy comment of the source FLAC"
    override_lossy_comment = (
        f"Transcode of {described_source(base_url)}\n[hide={hidden}]{lossy_comment}[/hide]\n" if lossy_comment else None
    )

    for task in selected_tasks:
        click.secho(f"\nProcessing: {task['name']}", fg="cyan", bold=True)
        plan: TierPlan | None = task.get("plan")
        for line in plan.lines() if plan else ():
            click.secho(f"  {line}", fg="white")

        if task["action"] == "downconvert":
            # Execute downconversion
            try:
                with removed_unless_scripted(placed, metadata):
                    sample_rate, new_path = await convert_folder(
                        base_path,
                        bit_depth=task["target_bitdepth"],
                        sample_rate=task["target_sample_rate"],
                        output_dir=_output_dir(placed, base_path, task, gazelle_site.site_code),
                        made=placed.converted,
                        files=None if files is None else files.paths,
                        targets=plan.file_targets() if plan else None,
                    )
            except (UploadError, OSError) as e:
                click.secho(f"  {e}", fg="red", bold=True)
                continue
            if _holds_foreign_files(task, new_path, placed, files):
                continue

            try:
                with removed_unless_scripted(placed, metadata):
                    conversion_track_data = _converted_track_data(new_path, task, track_data)
            except UploadError as e:
                click.secho(f"  {e}", fg="red", bold=True)
                continue

            # Update metadata for this conversion
            conversion_metadata = metadata.copy()
            conversion_metadata["format"], conversion_metadata["encoding"] = downconversion_format(task)

            # A conversion by tier is a hybrid when its own files are; another keeps the source's word, as before.
            conversion_hybrid = is_hybrid(conversion_track_data) if plan else hybrid
            conversion = downconversion(
                base_url, plan.rates if plan else sample_rate, task["target_bitdepth"], with_source=True
            )
            _say_description(
                generate_t_description(
                    conversion_metadata,
                    conversion_track_data,
                    conversion_hybrid,
                    conversion_metadata.get("urls") or [],
                    spectral_urls,
                    spectral_ids,
                    lossy_comment,
                    source_url,
                    conversion,
                )
            )
            folder = await _placed_conversion(
                placed,
                base_path,
                task,
                new_path,
                gazelle_site,
                conversion_metadata,
                source=source,
                max_path_length=max_path_length,
            )
            if folder is None:
                continue
            try:
                hybrid_note = _hybrid_note(gazelle_site, folder, source)
            except UploadError as e:
                click.secho(f"  {e}", fg="red", bold=True)
                continue

            # Upload the converted version
            torrent_id, group_id, torrent_path, torrent_content, new_url = await upload_and_report(
                gazelle_site,
                folder,
                group_id,
                conversion_metadata,
                cover_url,
                conversion_track_data,
                conversion_hybrid,
                lossy_master,
                spectral_urls,
                spectral_ids,
                lossy_comment,
                request_id,
                source_url,
                seedbox_uploader,
                source=source,
                conversion=conversion,
                override_lossy_comment=override_lossy_comment,
                torrent_notes=torrent_notes,
                # Held: the user files it by hand with the FLAC's report, printed once the torrent is up.
                hybrid_note=None if reports_held else hybrid_note,
            )
            uploaded.append(new_url)
            if reports_held:
                say_held_note(hybrid_note)
            if files is not None:
                placed.uploaded_for[new_path] = files.paths

            click.secho(f"  ✓ {task['name']} conversion completed", fg="green")

        elif task["action"] == "transcode":
            # Call transcode function
            click.secho(f"  Target encoding: {task['encoding']}", fg="white")

            # Execute transcoding
            try:
                output_dir = _output_dir(placed, base_path, task, gazelle_site.site_code)
                with removed_unless_scripted(placed, metadata):
                    transcoded_path = await transcode_folder(
                        base_path,
                        task["encoding"],
                        output_dir=output_dir,
                        held=placed.held(),
                        made=placed.converted,
                        files=None if files is None else files.paths,
                    )
            except (UploadError, OSError) as e:
                click.secho(f"  {e}", fg="red", bold=True)
                continue
            if _holds_foreign_files(task, transcoded_path, placed, files):
                continue

            # Update metadata for this transcode
            transcode_metadata = metadata.copy()
            transcode_metadata["format"], transcode_metadata["encoding"] = downconversion_format(task)
            transcode_metadata["encoding_vbr"] = {"320": False, "V0": True}[task["encoding"]]

            conversion = transcode(base_url, task["encoding"], with_source=True)
            _say_description(
                generate_t_description(
                    transcode_metadata,
                    track_data,
                    hybrid,
                    transcode_metadata.get("urls") or [],
                    spectral_urls,
                    spectral_ids,
                    lossy_comment,
                    source_url,
                    conversion,
                )
            )
            folder = await _placed_conversion(
                placed,
                base_path,
                task,
                transcoded_path,
                gazelle_site,
                transcode_metadata,
                source=source,
                max_path_length=max_path_length,
            )
            if folder is None:
                continue
            try:
                hybrid_note = _hybrid_note(gazelle_site, folder, source)
            except UploadError as e:
                click.secho(f"  {e}", fg="red", bold=True)
                continue

            # Upload the transcoded version
            torrent_id, group_id, torrent_path, torrent_content, new_url = await upload_and_report(
                gazelle_site,
                folder,
                group_id,
                transcode_metadata,
                cover_url,
                track_data,
                hybrid,
                lossy_master,
                spectral_urls,
                spectral_ids,
                lossy_comment,
                request_id,
                source_url,
                seedbox_uploader,
                source=source,
                conversion=conversion,
                override_lossy_comment=override_lossy_comment,
                torrent_notes=torrent_notes,
                # Held: the user files it by hand with the FLAC's report, printed once the torrent is up.
                hybrid_note=None if reports_held else hybrid_note,
            )
            uploaded.append(new_url)
            if reports_held:
                say_held_note(hybrid_note)
            if files is not None:
                placed.uploaded_for[transcoded_path] = files.paths

            click.secho(f"  ✓ {task['name']} transcode completed", fg="green")
