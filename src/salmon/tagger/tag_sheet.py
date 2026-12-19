"""An album's tags as one sheet, and the edited sheet read back with every check (#1259, ADR 0012).

The sheet has an ``[all files]`` block, for each tag every file has with the same values in the same order, then a
block per file with its own. A file's tags are its ``[all files]`` lines, then its own. In a block, salmon's tags come
first in the order salmon prints them, then the others under a ``not written by salmon`` label, by name; in each group
long values (lyrics) come last, so they do not push the short ones apart.
"""

import textwrap
from collections import Counter
from typing import Any, Literal

from salmon.sheet import ParsedSheet, Sheet, SheetBlock, SheetError, SheetLine
from salmon.tagger.tag_codecs import (
    Editable,
    FileTags,
    Format,
    grouped,
    is_salmon_key,
    key_error,
    legend,
    normal_key,
    required_keys,
    salmon_rank,
    upload_form_field,
    value_error,
)

ALL_FILES = "all files"
NOT_SALMONS = "not written by salmon"
# A value past this many characters, or with a line break, is long.
LONG_VALUE = 80
# How many items a summary names before "and N more".
_SHOWN = 6
_NOTES = (
    "Every tag of every file. Edit a value, delete a line to remove it, add KEY=value to add one.",
    "A tag on two lines holds two values. In a value, \\n is a line break, \\r a carriage return, \\\\ a backslash.",
    "[all files] applies to every file; a file's block adds to it. Lines starting #! can't be edited here.",
)
_LEGEND_WIDTH = 110
_GENRE = {"FLAC": "GENRE", "ID3": "TCON"}
# The name the upload gives each field a file tag may part from.
_UPLOAD_NAMES = {
    "album": "title",
    "albumartist": "artist",
    "date": "year",
    "label": "record label",
    "catno": "catalogue number",
    "genre": "tags",
    "comment": "review",
}
# The fields collect_album_data leaves out for a reason other than an empty upload field: "comment" when the review
# isn't written as a comment tag (review_as_comment_tag off), "albumartist" when no artist name is written (an empty
# various artists word). The upload's field is not empty then, so "still empty" would be wrong: no warning. The other
# fields are left out only when the upload's is empty, and their warning says so rightly.
_ONLY_WHEN_GIVEN = frozenset({"comment", "albumartist"})
_KINDS = {"removed": "removed from", "changed": "changed in", "added": "added to"}

Kind = Literal["removed", "changed", "added"]


def _long(values: list[str]) -> bool:
    return any("\n" in value or "\r" in value or len(value) > LONG_VALUE for value in values)


def _keys(fmt: Format, tags: Editable) -> dict[str, tuple[str, list[str]]]:
    """Each key's first spelling and its values, by normal key, in order of first appearance."""
    keys: dict[str, tuple[str, list[str]]] = {}
    for key, value in tags:
        keys.setdefault(normal_key(fmt, key), (key, []))[1].append(value)
    return keys


def _block(heading: str, fmt: Format, tags: Editable, fixed: list[tuple[str, str]]) -> SheetBlock:
    keys = list(_keys(fmt, tags).values())
    salmons = sorted(
        (key for key in keys if is_salmon_key(fmt, key[0])),
        key=lambda key: (_long(key[1]), salmon_rank(fmt, key[0])),
    )
    others = sorted(
        (key for key in keys if not is_salmon_key(fmt, key[0])), key=lambda key: (_long(key[1]), key[0].lower())
    )
    lines = [SheetLine(key, value) for key, values in salmons for value in values]
    if others:
        lines.append(SheetLine("", NOT_SALMONS, "label"))
        lines += [SheetLine(key, value) for key, values in others for value in values]
    lines += [SheetLine(label, summary, "fixed") for label, summary in fixed]
    return SheetBlock(heading, tuple(lines))


def _notes(fmt: Format, files: dict[str, FileTags]) -> tuple[str, ...]:
    if fmt != "ID3":
        return _NOTES
    keys = [key for tags in files.values() for key, _ in (*tags.editable, *tags.fixed)]
    named = legend(keys)
    return (*_NOTES, *textwrap.wrap(f"ID3 frames: {named}", _LEGEND_WIDTH)) if named else _NOTES


def album_sheet(files: dict[str, FileTags]) -> Sheet:
    """The sheet of an album's files, all of one format, in the dict's order."""
    fmt = next(iter(files.values())).format if files else "FLAC"
    notes = _notes(fmt, files)
    ignore_case = fmt == "FLAC"
    if len(files) < 2:
        blocks = tuple(_block(name, fmt, tags.editable, list(tags.fixed)) for name, tags in files.items())
        return Sheet(notes, blocks, keys_ignore_case=ignore_case)
    first = next(iter(files.values()))
    # A key every file has with the same values, in the same order; the first file's spelling.
    by_file = [grouped(fmt, tags.editable) for tags in files.values()]
    shared = {key for key, values in by_file[0].items() if all(other.get(key) == values for other in by_file[1:])}
    fixed_by_file = [_fixed_by_label(tags) for tags in files.values()]
    shared_fixed = {
        label for label, summaries in fixed_by_file[0].items() if all(o.get(label) == summaries for o in fixed_by_file)
    }
    common = _block(
        ALL_FILES,
        fmt,
        tuple(line for line in first.editable if normal_key(fmt, line[0]) in shared),
        [line for line in first.fixed if line[0] in shared_fixed],
    )
    blocks = [
        _block(
            name,
            fmt,
            tuple(line for line in tags.editable if normal_key(fmt, line[0]) not in shared),
            [line for line in tags.fixed if line[0] not in shared_fixed],
        )
        for name, tags in files.items()
    ]
    return Sheet(notes, (common, *blocks), common=ALL_FILES, keys_ignore_case=ignore_case)


def _fixed_by_label(tags: FileTags) -> dict[str, list[str]]:
    by_label: dict[str, list[str]] = {}
    for label, summary in tags.fixed:
        by_label.setdefault(label, []).append(summary)
    return by_label


# One edited line: its key, its value, its line in the text and its block's heading.
_Line = tuple[str, str, int, str]


def _edit_lines(parsed: ParsedSheet, files: dict[str, FileTags]) -> dict[str, list[_Line]]:
    """The edit lines of each block, by heading, after checking the headings."""
    sheet = parsed.sheet
    by_heading: dict[str, list[_Line]] = {}
    for block, header, numbers in zip(sheet.blocks, parsed.header_lines, parsed.line_numbers, strict=True):
        if block.heading != ALL_FILES and block.heading not in files:
            raise SheetError(f"[{block.heading}] names no file of the album", line=header, heading=block.heading)
        lines = by_heading[block.heading] = []
        for line, number in zip(block.lines, numbers, strict=True):
            if line.kind == "edit":
                lines.append((line.key, line.value, number, block.heading))
    for name in files:
        if name not in by_heading:
            raise SheetError("this file has no block: give it one, even with no line under it", heading=name)
    return by_heading


def _check_file(fmt: Format, name: str, tags: FileTags, lines: list[_Line], header: int) -> None:
    """Refuse a file's edited lines that its format can't hold, or that take a required tag away.

    Only the keys whose values the edit changes are checked: the others are not written, and a value as the file holds
    it (a timestamp mutagen reads, a comment in an odd language) is kept whatever these checks would say of it.
    """
    for key, _, number, heading in lines:
        if normal_key(fmt, key) in tags.locked:
            raise SheetError(f"{key} is read-only in {name}: it can't be edited here", line=number, heading=heading)
    before = grouped(fmt, tags.editable)
    after = grouped(fmt, ((line[0], line[1]) for line in lines))
    for key, (spelled, values) in _keys(fmt, tuple((line[0], line[1]) for line in lines)).items():
        if before.get(key) == after[key]:
            continue
        number, heading = next((line[2], line[3]) for line in reversed(lines) if normal_key(fmt, line[0]) == key)
        if why := key_error(fmt, spelled):
            raise SheetError(f"{spelled}: {why}", line=number, heading=heading)
        if why := value_error(fmt, spelled, values):
            raise SheetError(why, line=number, heading=heading)
    classical = _classical(before.get(_GENRE[fmt], []))
    for key in required_keys(fmt, classical=classical):
        if any(value.strip() for value in before.get(key, [])) and not any(v.strip() for v in after.get(key, [])):
            raise SheetError(f"{key} can't be removed: salmon needs it on every file", line=header, heading=name)


def _classical(genres: list[str]) -> bool:
    # Imported here: salmon.tagger.tags reads the config when it is imported.
    from salmon.tagger.tags import is_classical_genre

    return any(is_classical_genre(genre) for genre in genres)


def read_sheet(parsed: ParsedSheet, files: dict[str, FileTags]) -> dict[str, Editable]:
    """Each file's tags as the edited sheet gives them: its [all files] lines, then its own.

    Raises SheetError, naming the line or the block, for a sheet that can't be written as it is.
    """
    fmt = next(iter(files.values())).format if files else "FLAC"
    by_heading = _edit_lines(parsed, files)
    headers = dict(zip((block.heading for block in parsed.sheet.blocks), parsed.header_lines, strict=True))
    edited: dict[str, Editable] = {}
    for name, tags in files.items():
        lines = [*by_heading.get(ALL_FILES, []), *by_heading[name]]
        _check_file(fmt, name, tags, lines, headers[name])
        edited[name] = tuple((key, value) for key, value, _, _ in lines)
    return edited


def _changes(files: dict[str, FileTags], edited: dict[str, Editable]) -> dict[str, list[tuple[str, Kind]]]:
    """The (key, kind) changes of each file that changes."""
    found: dict[str, list[tuple[str, Kind]]] = {}
    for name, tags in files.items():
        before, after = grouped(tags.format, tags.editable), grouped(tags.format, edited[name])
        changes: list[tuple[str, Kind]] = []
        for key in dict.fromkeys([*before, *after]):
            if key not in after:
                changes.append((key, "removed"))
            elif key not in before:
                changes.append((key, "added"))
            elif before[key] != after[key]:
                changes.append((key, "changed"))
        if changes:
            found[name] = changes
    return found


def changed_files(files: dict[str, FileTags], edited: dict[str, Editable]) -> list[str]:
    """The files whose values change: the case of a key and the order of different keys are no change."""
    return list(_changes(files, edited))


def _cut(items: list[str]) -> str:
    shown = items[:_SHOWN]
    if len(items) > _SHOWN:
        shown.append(f"and {len(items) - _SHOWN} more")
    return ", ".join(shown)


def _files(count: int) -> str:
    return f"{count} file{'' if count == 1 else 's'}"


def change_summary(files: dict[str, FileTags], edited: dict[str, Editable]) -> str:
    """What a write would change: "Writing 5 files: COMMENT removed from 5, TITLE changed in 1, MOOD added to 1."."""
    changes = _changes(files, edited)
    counts = Counter(change for file_changes in changes.values() for change in file_changes)
    order = list(_KINDS)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], order.index(item[0][1]), item[0][0]))
    parts = [f"{key} {_KINDS[kind]} {count}" for (key, kind), count in ranked]
    return f"Writing {_files(len(changes))}: {_cut(parts)}."


def others_summary(files: dict[str, FileTags]) -> str:
    """The tags salmon does not write, and how many files have each: "Not written by salmon: LYRICS (2 files)."."""
    counts = Counter(
        key
        for tags in files.values()
        for key in grouped(tags.format, tags.editable)
        if not is_salmon_key(tags.format, key)
    )
    if not counts:
        return "Every tag was written by salmon."
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    parts = [f"{key} ({_files(count) if i == 0 else count})" for i, (key, count) in enumerate(ranked)]
    return f"Not written by salmon: {_cut(parts)}."


def _field_values(fmt: Format, tags: Editable, field: str) -> tuple[str | None, list[str]]:
    """The first key holding the upload form's field, and the values of every key holding it."""
    keys = [key for key, _ in tags if upload_form_field(fmt, key) == field]
    return (keys[0] if keys else None), [value for key, value in tags if upload_form_field(fmt, key) == field]


def _expected(field: str, value: Any) -> list[str]:
    if not value:
        return []
    return sorted(str(item) for item in value) if field == "genre" else [str(value)]


def upload_form_warnings(files: dict[str, FileTags], edited: dict[str, Editable], album: dict[str, Any]) -> list[str]:
    """A line per album field the upload form is built from that this edit parted the files from.

    `album` is collect_album_data's: what the upload says. A difference the files had before the edit (a tag the user
    kept, #1240) is not named again, nor an edit that brings a file back to the upload's value.
    """
    warnings: list[str] = []
    for field, name in _UPLOAD_NAMES.items():
        if field in _ONLY_WHEN_GIVEN and field not in album:
            continue
        expected = _expected(field, album.get(field))
        parted: list[tuple[str, list[str]]] = []
        for file, tags in files.items():
            old_key, before = _field_values(tags.format, tags.editable, field)
            new_key, after = _field_values(tags.format, edited[file], field)
            same = sorted(after) == expected if field == "genre" else after == expected
            if after != before and not same:
                parted.append((new_key or old_key or field.upper(), after))
        # One line per value the files now hold, in the order the files give them.
        by_value: dict[tuple[str, ...], tuple[str, int]] = {}
        for key, after in parted:
            first, count = by_value.get(tuple(after), (key, 0))
            by_value[tuple(after)] = (first, count + 1)
        upload = f"'{'; '.join(expected)}'" if expected else "empty"
        for after, (key, count) in by_value.items():
            now = f"removed from {_files(count)}" if not after else f"'{'; '.join(after)}' in {_files(count)}"
            warnings.append(
                f"{key} is now {now}; the upload's {name} is still {upload}. "
                "To change both, answer No at the upload question and edit the metadata."
            )
    return warnings
