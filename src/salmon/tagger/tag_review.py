"""One last look at every tag of every file before the torrent is made, to edit or remove any (#1259, ADR 0012).

`[upload] edit_file_tags` turns it on: "ask" asks first, "always" opens the editor (salmon web's cards) at once. The
text is an album's sheet (`tag_sheet`); a save is read back with every check, refused saves reopen at once with the
error on top, and a save that changes anything says what it will write and asks before writing. Only the files whose
tags change are written. Never under -yyy, never for a folder that may hold a library album, never for M4A files.
"""

import os
from dataclasses import dataclass
from typing import Any

import asyncclick as click
import msgspec

from salmon import cfg, interaction
from salmon.common import get_audio_files
from salmon.sheet import Sheet, SheetError, parse_sheet, reopened, without_errors
from salmon.tagger.mutation import abort_partial
from salmon.tagger.retagger import collect_album_data
from salmon.tagger.tag_codecs import Editable, FileTags, grouped, read_file_tags, write_file_tags
from salmon.tagger.tag_sheet import (
    ALL_FILES,
    album_sheet,
    change_summary,
    changed_files,
    others_summary,
    read_sheet,
    upload_form_warnings,
)

_ASK_LABELS = ("Edit the tags", "Leave them")
_WRITE_LABELS = ("Write them", "Back to the editor")
_NOT_OFFERED = "Not offering to edit the tags"
_ARTIST = {"FLAC": "ARTIST", "ID3": "TPE1"}


@dataclass(frozen=True)
class WrittenEdit:
    """What an edit wrote: `artist_changed`, the files (as get_audio_files names them) whose ARTIST it changed."""

    artist_changed: frozenset[str]


def keep_retag_artists(tracks_by_file: dict[str, Any] | None, edit: WrittenEdit) -> dict[str, Any] | None:
    """tag_files' tracks without the files whose ARTIST the edit changed: rename_files then names those by their
    edited ARTIST, never by the various artists word the retag's track would give them."""
    if tracks_by_file is None:
        return None
    return {name: track for name, track in tracks_by_file.items() if name not in edit.artist_changed}


def _album_files(path: str) -> dict[str, FileTags] | None:
    """Every audio file's tags, or None (said in a line) when the step does not cover the album."""
    names = get_audio_files(path)
    if any("\n" in name or "\r" in name for name in names):
        click.secho(f"{_NOT_OFFERED}: a file name holds a line break.", fg="yellow")
        return None
    files: dict[str, FileTags] = {}
    for name in names:
        try:
            tags = read_file_tags(os.path.join(path, name))
        except Exception as e:
            click.secho(f"{_NOT_OFFERED}: the tags of {name} can't be read ({e}).", fg="yellow")
            return None
        if tags is None:
            click.secho(f"{_NOT_OFFERED}: the step covers FLAC, MP3 and DSD files, not {name}.", fg="yellow")
            return None
        files[name] = tags
    if len({tags.format for tags in files.values()}) > 1:
        click.secho(f"{_NOT_OFFERED}: the album mixes FLAC files with MP3 or DSD files.", fg="yellow")
        return None
    return files or None


def _sheet_of(text: str, first: Sheet) -> Sheet | None:
    """The sheet a text reads as, for the web to draw again, or None for a text that is not one. What the text doesn't
    hold (which block every file shares, whether keys ignore case) is taken from the album's `first` sheet."""
    try:
        sheet = parse_sheet(text).sheet
    except SheetError:
        return None
    common = ALL_FILES if any(block.heading == ALL_FILES for block in sheet.blocks) else None
    return msgspec.structs.replace(sheet, common=common, keys_ignore_case=first.keys_ignore_case)


async def _wants_edit(files: dict[str, FileTags]) -> bool:
    if cfg.upload.edit_file_tags == "always":
        return True
    count = len(files)
    return await interaction.confirm(
        click.style(
            f"\nEdit every file's tags? {count} file{'' if count == 1 else 's'}. {others_summary(files)}",
            fg="magenta",
        ),
        default=False,
        labels=_ASK_LABELS,
    )


async def _edited_tags(files: dict[str, FileTags]) -> dict[str, Editable] | None:
    """Each file's tags as the user saved them and agreed to write, or None when nothing is to be written."""
    first = album_sheet(files)
    sheet: Sheet | None = first
    text = first.text()
    while True:
        saved = await interaction.edit(text, editor=cfg.upload.default_editor, sheet=sheet)
        if saved is None:
            click.echo("Tags left as they were.")
            return None
        try:
            edited = read_sheet(parse_sheet(saved), files)
        except SheetError as e:
            # Straight back to the editor, the error on top: that is where it is fixed.
            click.secho(f"The tags can't be written as saved: {e}", fg="red")
            text = reopened(saved, e)
            sheet = _sheet_of(text, first)
            continue
        if not changed_files(files, edited):
            click.echo("No tag changed.")
            return None
        if await interaction.confirm(
            click.style(f"\n{change_summary(files, edited)} Write them?", fg="magenta"),
            default=True,
            labels=_WRITE_LABELS,
        ):
            return edited
        # Back to the edits as saved; an error an earlier refusal put on top no longer holds.
        text = without_errors(saved)
        sheet = _sheet_of(text, first)


def _write(path: str, files: dict[str, FileTags], edited: dict[str, Editable]) -> None:
    names = changed_files(files, edited)
    done: list[str] = []
    for index, name in enumerate(names):
        try:
            write_file_tags(os.path.join(path, name), files[name], edited[name])
        except Exception as e:
            abort_partial("Writing the edited tags", done, name, names[index + 1 :], e)
        done.append(name)
    click.secho(f"Wrote the tags of {len(done)} file{'' if len(done) == 1 else 's'}.", fg="green")


def _artist_changed(files: dict[str, FileTags], edited: dict[str, Editable]) -> frozenset[str]:
    return frozenset(
        name
        for name in changed_files(files, edited)
        if grouped(files[name].format, files[name].editable).get(_ARTIST[files[name].format])
        != grouped(files[name].format, edited[name]).get(_ARTIST[files[name].format])
    )


async def offer_tag_edit(path: str, *, metadata: dict[str, Any] | None = None) -> WrittenEdit | None:
    """Offer every file's tags for editing, as `edit_file_tags` says, and write the edited ones. None if it wrote none.

    `metadata` is the reviewed metadata, in salmon up: an edit that parts the files from the upload form, which is built
    from it, is then named.
    """
    if cfg.upload.edit_file_tags == "never" or await interaction.assume_defaults():
        return None
    if cfg.directory.protects(path):
        click.secho(f"Not editing the tags of {path}: it may hold an album in library_dirs.", fg="red")
        return None
    files = _album_files(path)
    if files is None or not await _wants_edit(files):
        return None
    edited = await _edited_tags(files)
    if edited is None:
        return None
    _write(path, files, edited)
    if metadata is not None:
        for warning in upload_form_warnings(files, edited, collect_album_data(metadata)):
            click.secho(warning, fg="yellow")
    return WrittenEdit(_artist_changed(files, edited))
