import functools
import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from pprint import pprint

import asyncclick as click

from salmon.common import commandgroup
from salmon.common.files import AlbumPath
from salmon.constants import (
    ARTIST_IMPORTANCES,
    RELEASE_TYPES,
    SOURCES,
    TAG_ENCODINGS,
)
from salmon.errors import InvalidMetadataError, ScrapeError
from salmon.tagger.ai_review import review_metadata_with_ai
from salmon.tagger.audio_info import gather_audio_info
from salmon.tagger.cover import download_cover_if_nonexistent, offer_cover_rename
from salmon.tagger.foldername import remove_source_folder, rename_folder
from salmon.tagger.folderstructure import check_folder_structure
from salmon.tagger.metadata import get_metadata
from salmon.tagger.pre_data import construct_rls_data
from salmon.tagger.retagger import rename_files, tag_files
from salmon.tagger.review import review_metadata, suggest_release_type
from salmon.tagger.sources import NOT_SHOWN, run_metadata
from salmon.tagger.tag_review import keep_retag_artists, offer_tag_edit
from salmon.tagger.tags import check_tags, gather_tags, standardize_tags


def validate_source(ctx, param, value):
    try:
        return SOURCES[value.lower()]
    except KeyError:
        raise click.BadParameter(f"{value} is not a valid source.") from None
    except AttributeError:
        raise click.BadParameter(
            "You must provide a source. Possible sources are: " + ", ".join(SOURCES.values())
        ) from None


def validate_encoding(ctx, param, value):
    """Validate and convert encoding parameter.

    Args:
        ctx: Click context.
        param: Click parameter.
        value: The encoding value to validate.

    Returns:
        The validated encoding string or None if not provided.

    Raises:
        click.BadParameter: If the encoding is invalid.
    """
    if value is None:
        return None
    try:
        return TAG_ENCODINGS[value.upper()]
    except KeyError:
        raise click.BadParameter(f"{value} is not a valid encoding.") from None


@commandgroup.command()
@click.argument("path", type=AlbumPath(exists=True, file_okay=False))
@click.option(
    "--source",
    "-s",
    type=click.STRING,
    callback=validate_source,
    help=f"Source of files ({'/'.join(SOURCES.values())})",
)
@click.option(
    "--encoding",
    "-e",
    type=click.STRING,
    callback=validate_encoding,
    help="You must specify one of the following encodings if files aren't lossless: " + ", ".join(TAG_ENCODINGS.keys()),
)
@click.option(
    "--overwrite",
    "-ow",
    is_flag=True,
    help="Whether or not to use the original metadata.",
)
@click.option(
    "--auto-rename",
    "-n",
    is_flag=True,
    help="Rename files and folders automatically",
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
async def tag(
    path: str,
    source: str,
    encoding: str | None,
    overwrite: bool,
    auto_rename: bool,
    skip_initial_review: bool,
    apply_ai_suggestions: bool,
) -> None:
    """Interactively tag an album.

    Args:
        path: Path to the album folder.
        source: Media source.
        encoding: Audio encoding string or None if not specified.
        overwrite: Whether to overwrite metadata.
        auto_rename: Whether to auto-rename files.
        skip_initial_review: Skip the first manual metadata review before AI review.
        apply_ai_suggestions: Automatically apply AI review suggestions when present.
    """
    await run_tag(
        TagOptions(
            path=path,
            source=source,
            encoding=encoding,
            overwrite=overwrite,
            auto_rename=auto_rename,
            skip_initial_review=skip_initial_review,
            apply_ai_suggestions=apply_ai_suggestions,
        )
    )


@dataclass(frozen=True, kw_only=True)
class TagOptions:
    """What ``salmon tag`` tags, and how: its options once parsed.

    salmon web's tag job builds the same from its form, and runs the same ``run_tag``.

    Attributes:
        path: The album folder.
        source: The media source, as ``validate_source`` gives it.
        encoding: The lossy encoding, as ``validate_encoding`` gives it.
    """

    path: str
    source: str
    encoding: str | None = None
    overwrite: bool = False
    auto_rename: bool = False
    skip_initial_review: bool = False
    apply_ai_suggestions: bool = False


async def run_tag(options: TagOptions) -> str:
    """Tag an album folder as ``salmon tag`` does.

    An album in library_dirs, or one sharing files through a hardlink or symlink, is tagged as a copy, renamed into
    download_directory (``staged_source``), never in place.

    Returns:
        The folder as it ends up: the album's, or its copy's, under its new name after a rename.
    """
    # Imported here: salmon.uploader imports this module.
    from salmon.uploader.staging import staged_source

    click.secho(f"\nProcessing {options.path}", fg="cyan", bold=True)
    with staged_source(options.path, scratch=False) as (path, rename_into):
        staged = path
        original = options.path if staged != options.path else None
        standardize_tags(path)
        tags = gather_tags(path)
        audio_info = gather_audio_info(path)
        rls_data = await construct_rls_data(
            tags, audio_info, options.source, options.encoding, overwrite=options.overwrite
        )

        metadata, source_url = await get_metadata(path, tags, rls_data, overwrite=options.overwrite)
        durations = [info.get("duration") or 0 for info in audio_info.values()]
        metadata = await review_metadata_with_ai(
            metadata,
            rls_data,
            source_url,
            metadata_validator_base,
            functools.partial(
                review_metadata,
                rls_type_hint=suggest_release_type(rls_data.get("title"), durations, album_folder=options.path),
            ),
            skip_initial_review=options.skip_initial_review,
            apply_suggestions=options.apply_ai_suggestions,
        )
        tracks_by_file = await tag_files(path, tags, metadata, options.auto_rename)

        await offer_cover_rename(path)
        await download_cover_if_nonexistent(path, metadata["cover"])
        tags = await check_tags(path)
        # Before the renames, which read the files' tags: an edited title renames its file.
        if (edit := await offer_tag_edit(path)) is not None:
            tags = gather_tags(path)
            tracks_by_file = keep_retag_artists(tracks_by_file, edit)
        path = await rename_folder(
            path,
            metadata,
            options.auto_rename,
            parent=rename_into,
            original=original,
        )
        await rename_files(path, tags, metadata, options.auto_rename, None, tracks_by_file=tracks_by_file)
        await check_folder_structure(path, scene=False, album_itself=os.path.samefile(path, staged))
        await remove_source_folder(staged, path, original)
        click.secho(f"\nProcessed {path}", fg="cyan", bold=True)
        return path


@commandgroup.command()
@click.argument("url")
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False, writable=True),
    help="Save metadata as JSON to this file.",
)
async def meta(url: str, output: str | None = None) -> None:
    """Scrape metadata from release link.

    Args:
        url: URL to scrape metadata from.
        output: Optional file path to save the JSON metadata.
    """
    try:
        metadata = await run_metadata(url)
        for key in NOT_SHOWN:
            if isinstance(metadata, dict) and key in metadata:
                del metadata[key]
        if output:
            output_path = Path(output).resolve()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                dir=output_path.parent,
                prefix=".salmon-",
            ) as temp_dir:
                temp_path = Path(temp_dir) / "metadata.tmp"
                with temp_path.open("w", encoding="utf-8") as f:
                    json.dump(metadata, f, indent=2, ensure_ascii=False)
                if output_path.exists():
                    shutil.copymode(output_path, temp_path)
                os.replace(temp_path, output_path)
            click.secho(f"Metadata saved to {output}", fg="green")
        else:
            click.echo()
            pprint(metadata)
    except ScrapeError as e:
        click.secho(f"Scrape failed: {e}", fg="red")
        raise click.exceptions.Exit(1) from None


def metadata_validator_base(metadata):
    """Validate that the provided metadata is not an issue."""
    artist_importances = set(i for _, i in metadata["artists"])
    if "main" not in artist_importances:
        raise InvalidMetadataError("You must have at least one main artist.")
    for track in chain.from_iterable([d.values() for d in metadata["tracks"].values()]):
        if "main" not in set(i for _, i in track["artists"]):
            raise InvalidMetadataError("You must have at least one main artist per track.")
    if not all(i in ARTIST_IMPORTANCES for i in artist_importances):
        raise InvalidMetadataError(
            "Invalid artist importance detected: {}.".format(
                ", ".join(i for i in artist_importances.difference(ARTIST_IMPORTANCES.values()))
            )
        )
    # An empty year is unknown: the upload asks whether the release prints none (confirm_unknown_years), never guesses.
    if metadata["year"] in (None, ""):
        metadata["year"] = None
    else:
        try:
            metadata["year"] = int(metadata["year"])
        except (ValueError, TypeError):
            raise InvalidMetadataError("Year is not an integer.") from None
    if metadata["rls_type"] not in RELEASE_TYPES:
        raise InvalidMetadataError("Invalid release type.")
    if not metadata["genres"]:
        raise InvalidMetadataError("You must specify at least one genre.")
    if metadata["source"] == "CD" and metadata["year"] is not None and metadata["year"] < 1982:
        raise InvalidMetadataError("You cannot have a CD upload from before 1982.")
    if metadata["source"] not in SOURCES.values():
        raise InvalidMetadataError(f"{metadata['source']} is not a valid source.")
    if metadata["label"] and (len(metadata["label"]) < 2 or len(metadata["label"]) > 80):
        raise InvalidMetadataError("Label must be over 2 and under 80 characters.")
    if metadata["label"] is not None and "records dk" in metadata["label"].lower():
        raise InvalidMetadataError(
            "Records DK is not a label. It's a platform for releasing albums. "
            "Please change the label (e.g Self Released)"
        )
    if metadata["catno"] and (len(metadata["catno"]) < 2 or len(metadata["catno"]) > 80):
        raise InvalidMetadataError("Catno must be over 2 and under 80 characters.")

    return metadata
