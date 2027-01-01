"""The review of an upload's metadata, its retag and rename, and the dupe checks that follow it."""

import functools
import os
import shutil
from collections.abc import Awaitable, Callable, Sequence
from copy import deepcopy
from typing import TYPE_CHECKING, Any

import asyncclick as click

from salmon import cfg, interaction
from salmon.checks.integrity import resolve_integrity_for_upload
from salmon.checks.tag_rules import process_tag_issues
from salmon.common import tagify
from salmon.common.files import same_folder
from salmon.constants import ENCODINGS, FORMATS
from salmon.converter.conversions import carry_conversion
from salmon.errors import InvalidMetadataError, RequestError, UploadError
from salmon.tagger import metadata_validator_base
from salmon.tagger.ai_review import review_metadata_with_ai
from salmon.tagger.audio_info import gather_audio_info, recompress_path
from salmon.tagger.cover import (
    check_embedded_pictures,
    download_cover_if_nonexistent,
    embed_missing_cover,
    get_cover_from_path,
    has_flac_without_picture,
    offer_cover_rename,
    remove_embedded_pictures,
)
from salmon.tagger.foldername import rename_folder
from salmon.tagger.folderstructure import check_folder_structure
from salmon.tagger.retagger import collect_album_data, rename_files, tag_files
from salmon.tagger.review import confirm_unknown_years, review_metadata
from salmon.tagger.tag_review import keep_retag_artists, offer_tag_edit
from salmon.tagger.tags import check_tags, gather_tags
from salmon.uploader.dupe_checker import (
    NO_DUPE_SEARCH,
    can_check_site_log,
    check_existing_group,
    dupe_check_recent_torrents,
    generate_dupe_check_searchstrs,
    print_recent_upload_results,
)
from salmon.uploader.log_dupe_check import RipLogCheck
from salmon.uploader.upload_checks import _ask_to_tell_apart, _no_tracker_takes_the_years

if TYPE_CHECKING:
    from salmon.tagger.tagfile import TagFile


async def edit_metadata(
    path: str,
    tags: dict[str, "TagFile"],
    metadata: dict[str, Any],
    source_url: str | None,
    source: str,
    rls_data: dict[str, Any],
    recompress: bool,
    auto_rename: bool,
    spectral_ids: dict[int, str] | None,
    skip_integrity_check: bool = False,
    essential_only: bool = False,
    skip_initial_review: bool = False,
    apply_ai_suggestions: bool = False,
    rename_into: str | None = None,
    original: str | None = None,
    max_path_length: int = 180,
    rls_type_hint: str | None = None,
    offer_other_results: bool = False,
    prepare_pictures: bool = False,
    trackers: Sequence[str] = (),
    edition_from_flac: bool = False,
    year_from_flac: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
) -> tuple[str, dict[str, Any], dict[str, "TagFile"], dict[str, dict[str, Any]]]:
    """Edit release metadata in an interactive loop until the user confirms.

    Repeatedly prompts the user to review and edit metadata, then applies tags,
    renames files and folder, checks integrity, and confirms readiness for upload.

    Args:
        path: Path to the release directory.
        tags: Mapping of filename to TagFile objects.
        metadata: Release metadata dictionary.
        source: Source string (e.g. "WEB", "CD").
        rls_data: Release data dictionary from pre_data construction.
        recompress: Whether to recompress audio files after tagging.
        auto_rename: Whether to automatically rename files and folder.
        spectral_ids: Mapping of track index to spectral image ID, or None.
        skip_integrity_check: Whether to skip the integrity check step.
        essential_only: If True, only essential extensions are allowed.
        skip_initial_review: Skip the first manual metadata review before AI review.
        apply_ai_suggestions: Automatically apply AI review suggestions when present.
        rename_into: The directory the renamed folder goes into, instead of download_directory.
        original: The folder the user gave, when path is a copy of it: no pass of the folder rename may replace it.
        max_path_length: The longest in-torrent path the folder structure check allows.
        rls_type_hint: The release type prompt's default, when the release type has to be asked.
        offer_other_results: Offer [b]ack to the metadata results at the reviews before the files are first written.
        prepare_pictures: Check the embedded pictures and embed a missing cover (prepare_embedded_pictures) before the
            upload question, so the answer is given on the files that go up. Never for a scene release.
        trackers: The run's trackers: when none can take the release for a year, it stops before the files are
            written. Empty checks nothing.
        edition_from_flac: The run uploads transcodes of a FLAC on the tracker, which may give their edition: one with
            nothing to tell it by is then not stopped here, but once that edition is taken.
        year_from_flac: Whether such a FLAC may give the reviewed metadata the edition year it has none of
            (_held_flac_gives_year): the run is then not stopped here for the year.

    Returns:
        A tuple of (path, metadata, tags, audio_info) after editing is complete.

    Raises:
        click.exceptions.Exit: If a year is missing and the user has not said so, no tracker can take the release
            without it, or nothing tells its edition apart.
        click.Abort: If a scene release fails the integrity check, a file does not decode, or the rename into a
            tracker's directory was declined (see rename_folder).
        PickOtherResults: If the user went back to the metadata results, before anything was written.
    """
    given = path
    # The metadata as the pick gave it: going back drops every change since, the AI review's included.
    picked = deepcopy(metadata) if offer_other_results else None
    written: dict[str, Any] = {}  # The album fields the passes that retagged the files wrote; tag_files keeps it
    kept: set[str] = set()  # The tags the user keeps as the files have them, remembered from pass to pass (#1240)
    while True:
        metadata = await review_metadata_with_ai(
            metadata,
            rls_data,
            source_url,
            metadata_validator,
            functools.partial(review_metadata, rls_type_hint=rls_type_hint, picked=picked),
            skip_initial_review=skip_initial_review,
            apply_suggestions=apply_ai_suggestions,
        )
        if not await _review_allows_upload(metadata, trackers, edition_from_flac, year_from_flac):
            raise click.exceptions.Exit(1)
        tracks_by_file = None
        if not metadata["scene"]:
            # The first pass removes nothing: only what an earlier pass wrote can go.
            clear = {}
            if written:
                album = collect_album_data(metadata)
                clear = {tag: value for tag, value in written.items() if tag not in album}
            tracks_by_file = await tag_files(path, tags, metadata, auto_rename, clear=clear, kept=kept, written=written)

        tags = await check_tags(path)
        # After the retag and before the tag rules, the renames and the upload question, which then see the edits.
        if not metadata["scene"] and (edit := await offer_tag_edit(path, metadata=metadata)) is not None:
            tags = gather_tags(path)
            tracks_by_file = keep_retag_artists(tracks_by_file, edit)
        tag_messages = process_tag_issues(
            path,
            gather_audio_info(path),
            scene=metadata["scene"],
            recompress=recompress and not metadata["scene"],
        )
        if tag_messages:
            click.secho("\nTag notes:", fg="yellow", bold=True)
            for message in tag_messages:
                click.secho(f"  - {message}", fg="yellow")
        if not metadata["scene"] and recompress:
            try:
                await recompress_path(path)
            except UploadError as e:
                raise UploadError(f"{e} Rerun without -c.") from e
        renamed = await rename_folder(path, metadata, auto_rename, parent=rename_into, original=original, source=given)
        if (
            renamed != path
            and cfg.upload.formatting.remove_source_dir
            and os.path.isdir(path)
            # By the folder, not its name: a pass that renames the album into itself can spell it another way.
            and not same_folder(path, given)
            and not os.path.samefile(path, renamed)
            and not cfg.directory.protects(path)
        ):
            # Made by an earlier pass of this loop, not the user's: the source itself is removed when the run ends.
            shutil.rmtree(path)
            carry_conversion(path, renamed)
        path = renamed
        if not metadata["scene"]:
            await rename_files(path, tags, metadata, auto_rename, spectral_ids, source, tracks_by_file=tracks_by_file)
        await check_folder_structure(
            path,
            metadata["scene"],
            essential_only=essential_only,
            max_path_length=max_path_length,
            # Neither a copy of the album (original) nor a rename out of it: the folder the user gave.
            album_itself=original is None and os.path.samefile(path, given),
        )

        if not skip_integrity_check:
            await resolve_integrity_for_upload(
                path, scene=metadata["scene"], assume_yes=await interaction.assume_defaults()
            )

        added = None
        if prepare_pictures:
            # Of a copy (original), the folder given is the run's own: nothing of the user's to give a cover to.
            added = await prepare_embedded_pictures(path, metadata, source=given if original is None else None)

        if await interaction.assume_defaults() or await interaction.confirm(
            click.style("\nWould you like to upload the torrent? (No to re-run metadata section)", fg="magenta"),
            default=True,
            labels=("Upload", "Re-run the metadata step"),
        ):
            metadata["tags"] = convert_genres(metadata["genres"], metadata.get("group_year"))
            break

        if added is not None:
            # The re-run's pick may have another cover: this pass's must not stand for it.
            undo_embedded_cover(path, added)
        # Refresh tags to accomodate differences in file structure.
        tags = gather_tags(path)
        # The files now carry this pick: going back would leave its album tags in them.
        picked = None

    tags = gather_tags(path)
    audio_info = gather_audio_info(path)
    return path, metadata, tags, audio_info


async def _review_allows_upload(
    metadata: dict[str, Any],
    trackers: Sequence[str],
    edition_from_flac: bool,
    year_from_flac: Callable[[dict[str, Any]], Awaitable[bool]] | None,
) -> bool:
    """Whether the upload goes on with the reviewed years and edition."""
    # An empty year goes up as one the release does not print: only when the user said so.
    if not await confirm_unknown_years(metadata, metadata_validator):
        return False
    exempt = year_from_flac is not None and await year_from_flac(metadata)
    if not exempt and _no_tracker_takes_the_years(trackers, metadata):
        return False
    return edition_from_flac or await _ask_to_tell_apart(metadata, metadata_validator)


async def prepare_embedded_pictures(
    path: str, metadata: dict[str, Any], source: str | None = None
) -> tuple[list[str], str | None]:
    """Check the files' embedded pictures, and embed a missing cover when configured to.

    `source` is the folder path was made from, for check_embedded_pictures.

    Returns:
        What undo_embedded_cover takes out: the FLACs the cover was embedded in, and the cover file downloaded for
        it, if it was kept in the folder.
    """
    # Before the upload question and before any torrent or transcode is made, so they all get the same files.
    await offer_cover_rename(path)
    check_embedded_pictures(path, source)
    if not cfg.image.embed_missing_cover:
        return [], None
    cover_path, downloaded = None, False
    if metadata["cover"] and has_flac_without_picture(path) and not get_cover_from_path(path):
        cover_path, downloaded = await download_cover_if_nonexistent(path, metadata["cover"])
    embedded = embed_missing_cover(path, cover_path)
    if not (downloaded and cover_path):
        return embedded, None
    if cfg.image.remove_auto_downloaded_cover_image:
        # Not in the torrents; the cover upload downloads it again.
        os.remove(cover_path)
        return embedded, None
    return embedded, cover_path


def undo_embedded_cover(path: str, added: tuple[list[str], str | None]) -> None:
    """Take out the cover prepare_embedded_pictures embedded, and the file it downloaded for it.

    Pictures the files had before are kept, and so is a strip of oversized ones: neither depends on the metadata.
    """
    embedded, downloaded = added
    remove_embedded_pictures(path, embedded)
    if downloaded and os.path.exists(downloaded):
        os.remove(downloaded)


async def recheck_dupe(gazelle_site, searchstrs, metadata, *, rip_logs: RipLogCheck | None = None):
    """Rechecks for a dupe if the artist, album or catno have changed.

    With no search string before the review or after it, asks for a group with nothing searched; -yyy stops instead.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Original search strings.
        metadata: Release metadata.
        rip_logs: The run's rip log comparison, shown at the group question (see _confirm_group_id).

    Returns:
        Group ID if found, None otherwise.
    """
    new_searchstrs = generate_dupe_check_searchstrs(metadata["artists"], metadata["title"], metadata["catno"])
    if not searchstrs and not new_searchstrs:
        # No search string before the review or after it (#931): the group question has not been asked yet.
        if await interaction.assume_defaults():
            click.secho(
                f"\n{NO_DUPE_SEARCH} Not uploading with -yyy (upload.yes_all): give --group-id, or run without -yyy, "
                "and with upload.yes_all off.",
                fg="red",
                bold=True,
            )
            raise click.exceptions.Exit(1)
        return await check_existing_group(
            gazelle_site, [], our_title=metadata["title"], release=metadata, offer_missing=True, rip_logs=rip_logs
        )
    if searchstrs and any(n not in searchstrs for n in new_searchstrs) or not searchstrs and new_searchstrs:
        click.secho(
            f"\nRechecking for dupes on {gazelle_site.site_string} due to metadata changes...",
            fg="cyan",
            bold=True,
            nl=False,
        )
        return await check_existing_group(
            gazelle_site,
            new_searchstrs,
            our_title=metadata["title"],
            release=metadata,
            offer_missing=True,
            rip_logs=rip_logs,
        )
    return None


async def last_min_dupe_check(gazelle_site, searchstrs, our_title=None):
    """Check for dupes in the log one last time before upload.

    Helpful if you are uploading something in race like conditions.

    Args:
        gazelle_site: The tracker API instance.
        searchstrs: Search strings for dupe checking.
        our_title: Our release's title, passed through to dupe_check_recent_torrents.
    """
    if not searchstrs or not can_check_site_log(gazelle_site):
        return
    # Should really avoid asking if already shown the same releases from the log.
    click.secho(f"Last Minute Dupe Check on {gazelle_site.site_code}", fg="cyan")
    try:
        recent_uploads = await dupe_check_recent_torrents(gazelle_site, searchstrs, our_title)
    except RequestError as e:
        click.secho(f"Could not read the {gazelle_site.site_string} site log: {e}", fg="red", bold=True)
        # -yyy takes the question's default, no: the confirm below would wait for an answer.
        if await interaction.assume_defaults():
            raise UploadError(
                f"Not uploading to {gazelle_site.site_string} without the last-minute dupe check with -yyy "
                "(upload.yes_all): run again once its site log can be read, or without -yyy to choose."
            ) from None
        if not await interaction.confirm(
            click.style("\nUpload without the last-minute dupe check?", fg="red", bold=True),
            default=False,
        ):
            raise click.Abort from None
        return
    if recent_uploads:
        print_recent_upload_results(gazelle_site, recent_uploads, " / ".join(searchstrs))
        if not await interaction.confirm(
            click.style(
                "\nWould you still like to upload?",
                fg="red",
                bold=True,
            ),
            default=False,
        ):
            raise click.Abort
    else:
        click.secho(f"Nothing found on {gazelle_site.site_code}", fg="green")


def metadata_validator(metadata):
    """Validate that the provided metadata is not an issue."""
    metadata = metadata_validator_base(metadata)
    if metadata["format"] not in FORMATS.values():
        raise InvalidMetadataError(f"{metadata['format']} is not a valid format.")
    if metadata["encoding"] not in ENCODINGS:
        raise InvalidMetadataError(f"{metadata['encoding']} is not a valid encoding.")

    return metadata


# Gazelle's upload_handle.php refuses a new group's tags past this many bytes (strlen): OPS's and What.CD's.
_MAX_TAGS_BYTES = 200


def convert_genres(genres, year: str | int | None = None):
    """Convert the weirdly spaced genres to RED-compliant genres, with add_decade_tag year's decade if it fits."""
    tags = [t for t in (tagify(g) for g in genres) if t]
    decade = _decade_tag(year) if cfg.upload.add_decade_tag else None
    if not decade or decade in tags:
        return ",".join(tags)
    if len(",".join([*tags, decade]).encode()) > _MAX_TAGS_BYTES:
        click.secho(
            f"Not adding the {decade} tag: a new group's tags take at most {_MAX_TAGS_BYTES} bytes.", fg="yellow"
        )
        return ",".join(tags)
    return ",".join([*tags, decade])


def _decade_tag(year: str | int | None) -> str | None:
    """The decade of a year from 1000 to 9999 ("1990s"), or None for any other value."""
    if year is None:
        return None
    try:
        number = int(year)
    except (TypeError, ValueError):
        return None
    return f"{number // 10 * 10}s" if 1000 <= number <= 9999 else None
