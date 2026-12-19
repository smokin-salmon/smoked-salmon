"""A sheet: blocks of KEY=value lines that an edit can carry (#1259, ADR 0006 as amended by #1259).

The terminal opens its text in the editor; salmon web draws it as cards and turns the cards back into the same text.
Either way the call site reads the text with `parse_sheet`, so there is one syntax and one parser:

    # A note.

    [heading]
    KEY=value
    #! key: shown, never written back
    # a label

A value is written verbatim but for three escapes: ``\\n`` a line feed, ``\\r`` a carriage return, ``\\\\`` a
backslash. Any other backslash is kept as typed. The text holds no carriage return of a value, so an editor or a
browser that rewrites line endings changes nothing: lines are split on line feeds only, and one carriage return at a
line's end is dropped.

What the lines mean (which keys, which blocks) is the call site's business. This module reads no config.
"""

from dataclasses import dataclass
from typing import Literal

import msgspec

# The line a refusal puts on top of the text it reopens.
_ERROR_PREFIX = "# Error: "
# How much of a line an error quotes.
_QUOTED_CHARS = 60


def escape(value: str) -> str:
    """`value` as it is written in the text: backslashes, line feeds and carriage returns escaped."""
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")


def unescape(text: str) -> str:
    """A value as typed in the text: ``\\n``, ``\\r`` and ``\\\\`` read back, any other backslash kept as typed."""
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        following = text[i + 1] if i + 1 < len(text) else ""
        if char == "\\" and following in ("\\", "n", "r"):
            out.append({"\\": "\\", "n": "\n", "r": "\r"}[following])
            i += 2
            continue
        out.append(char)
        i += 1
    return "".join(out)


def key_problem(key: str) -> str | None:
    """Why `key` can't be written as ``KEY=value`` and read back, if it can't."""
    if not key:
        return "the key is empty"
    if "=" in key:
        return "a key can't hold ="
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in key):
        return "the key holds a control character"
    if key[0] in "#[":
        return "a key can't start with # or ["
    if key != key.strip(" "):
        return "the key has a space at its start or end"
    return None


class SheetLine(msgspec.Struct, frozen=True):
    """One line of a block."""

    key: str
    value: str
    # edit: KEY=value. fixed: shown, never written back ("#! key: value"). label: a comment in a block ("# value").
    kind: Literal["edit", "fixed", "label"] = "edit"


class SheetBlock(msgspec.Struct, frozen=True):
    heading: str
    lines: tuple[SheetLine, ...] = ()


def _break(text: str) -> bool:
    return "\n" in text or "\r" in text


class Sheet(msgspec.Struct, frozen=True):
    """Notes, then blocks of lines. Building one that its text could not give back raises ValueError."""

    notes: tuple[str, ...] = ()
    blocks: tuple[SheetBlock, ...] = ()
    # The heading of the block whose lines every other block shares. Not in the text: whoever builds the sheet says.
    common: str | None = None
    # Whether two keys spelled in another case are one (Vorbis comments). Not in the text either.
    keys_ignore_case: bool = False

    def __post_init__(self) -> None:
        if any(_break(note) for note in self.notes):
            raise ValueError("A note holds a line break.")
        headings: set[str] = set()
        for block in self.blocks:
            if _break(block.heading):
                raise ValueError(f"The heading {block.heading!r} holds a line break.")
            if block.heading in headings:
                raise ValueError(f"The heading {block.heading!r} is given twice.")
            headings.add(block.heading)
            for line in block.lines:
                if line.kind == "edit" and (problem := key_problem(line.key)):
                    raise ValueError(f"{line.key!r}: {problem}.")
                if line.kind == "fixed" and (": " in line.key or _break(line.key)):
                    raise ValueError(f"The fixed key {line.key!r} holds ': ' or a line break.")
        if self.common is not None and self.common not in headings:
            raise ValueError(f"No block is headed {self.common!r}.")

    def text(self) -> str:
        """The sheet as the text an editor shows, which `parse_sheet` reads back."""
        out = [f"# {note}" if note else "#" for note in self.notes]
        for block in self.blocks:
            if out:
                out.append("")
            out.append(f"[{block.heading}]")
            out += [_written(line) for line in block.lines]
        return "\n".join(out) + "\n" if out else ""


def _written(line: SheetLine) -> str:
    if line.kind == "fixed":
        return f"#! {line.key}: {escape(line.value)}"
    if line.kind == "label":
        return f"# {escape(line.value)}"
    return f"{line.key}={escape(line.value)}"


class SheetError(Exception):
    """A text the call site refuses, with where: its line in the text, its block."""

    def __init__(self, message: str, *, line: int | None = None, heading: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.line = line
        self.heading = heading

    def __str__(self) -> str:
        where = []
        if self.line is not None:
            where.append(f"line {self.line}")
        if self.heading is not None:
            where.append(f"in [{self.heading}]")
        return f"{', '.join(where)}: {self.message}" if where else self.message


@dataclass(frozen=True)
class ParsedSheet:
    sheet: Sheet
    # The 1-based line of each block's header, and of each of its lines, in the text parsed.
    header_lines: tuple[int, ...]
    line_numbers: tuple[tuple[int, ...], ...]


def quoted(line: str) -> str:
    """A line as an error quotes it: escaped, so it never carries a line break into the note it becomes; cut."""
    shown = escape(line)
    return shown if len(shown) <= _QUOTED_CHARS else shown[: _QUOTED_CHARS - 3] + "..."


def _comment(line: str, marker: str) -> str:
    """A comment's text: after its marker and one space."""
    rest = line[len(marker) :]
    return rest[1:] if rest.startswith(" ") else rest


class _Reader:
    """Reads a sheet's text line by line."""

    def __init__(self) -> None:
        self.notes: list[str] = []
        self.blocks: list[tuple[str, list[SheetLine]]] = []
        self.header_lines: list[int] = []
        self.line_numbers: list[list[int]] = []

    def read(self, number: int, line: str) -> None:
        heading = self.blocks[-1][0] if self.blocks else None
        if line.startswith("[") and line.endswith("]") and len(line) > 1:
            self._header(number, line[1:-1])
        elif not line.strip(" \t"):
            return
        elif heading is None:
            if not line.startswith("#"):
                raise SheetError(f"this line comes before the first [block]: '{quoted(line)}'", line=number)
            note = _comment(line, "#")
            if "\r" in note:
                raise SheetError("a carriage return in the middle of the line", line=number)
            self.notes.append(note)
        else:
            self._line(number, line, heading)

    def _header(self, number: int, heading: str) -> None:
        if "\r" in heading:
            raise SheetError("a carriage return in the middle of the line", line=number)
        for (seen, _), first in zip(self.blocks, self.header_lines, strict=True):
            if seen == heading:
                raise SheetError(f"[{heading}] is given twice (first on line {first})", line=number)
        self.blocks.append((heading, []))
        self.header_lines.append(number)
        self.line_numbers.append([])

    def _line(self, number: int, line: str, heading: str) -> None:
        if line.startswith("#!"):
            key, colon, value = _comment(line, "#!").partition(": ")
            if not colon:
                key, value = "", key
            if "\r" in key:
                raise SheetError("a carriage return in the middle of the line", line=number, heading=heading)
            parsed = SheetLine(key, unescape(value), "fixed")
        elif line.startswith("#"):
            parsed = SheetLine("", unescape(_comment(line, "#")), "label")
        elif "=" in line:
            key, _, value = line.partition("=")
            if problem := key_problem(key):
                raise SheetError(f"{problem}: '{quoted(line)}'", line=number, heading=heading)
            parsed = SheetLine(key, unescape(value))
        else:
            raise SheetError(f"no = in '{quoted(line)}'", line=number, heading=heading)
        self.blocks[-1][1].append(parsed)
        self.line_numbers[-1].append(number)


def parse_sheet(text: str) -> ParsedSheet:
    """Read a sheet's text. Raises SheetError, naming the line, for a text that is not one."""
    text = text.removeprefix("\ufeff")
    reader = _Reader()
    for number, raw in enumerate(text.split("\n"), start=1):
        reader.read(number, raw.removesuffix("\r"))
    try:
        sheet = Sheet(
            tuple(reader.notes),
            tuple(SheetBlock(heading, tuple(lines)) for heading, lines in reader.blocks),
        )
    except ValueError as e:  # The reader refuses what the struct would: this is a safety net.
        raise SheetError(str(e)) from None
    return ParsedSheet(sheet, tuple(reader.header_lines), tuple(tuple(numbers) for numbers in reader.line_numbers))


def _error_lines(text: str) -> tuple[list[str], int]:
    """The text's lines, and how many error lines an earlier refusal put on top."""
    lines = text.removeprefix("\ufeff").split("\n")
    dropped = 0
    while dropped < len(lines) and lines[dropped].startswith(_ERROR_PREFIX):
        dropped += 1
    return lines, dropped


def without_errors(text: str) -> str:
    """`text` without the error lines an earlier refusal put on top: for a text saved without an error."""
    lines, dropped = _error_lines(text)
    return "\n".join(lines[dropped:])


def reopened(text: str, error: SheetError) -> str:
    """`text` with `error` on top, as a comment naming its line in the text returned.

    The error lines an earlier refusal put on top are dropped first, so they never pile up.
    """
    lines, dropped = _error_lines(text)
    line = error.line - dropped + 1 if error.line is not None else None
    shown = SheetError(error.message, line=line, heading=error.heading)
    return "\n".join([f"{_ERROR_PREFIX}{shown}", *lines[dropped:]])
