"""The sheet an edit can carry (#1259): blocks of KEY=value lines, written as text and read back by one parser."""

import random
import string
from collections.abc import Callable

import msgspec
import pytest

from salmon.sheet import (
    Sheet,
    SheetBlock,
    SheetError,
    SheetLine,
    escape,
    key_problem,
    parse_sheet,
    reopened,
    unescape,
)

# What a value may hold: every character the text form has to escape or keep, and the line separators
# str.splitlines() would split on.
_VALUE_CHARS = ["\n", "\r", "\\", "=", "#", "[", "]", " ", "\t", "\u2028", "\x0b", "\x85", "é", ":", "!", *"abcXYZ019"]
_KEY_CHARS = string.ascii_letters + string.digits + "_:.-#[ ]!"


def _value(rng: random.Random) -> str:
    return "".join(rng.choice(_VALUE_CHARS) for _ in range(rng.randrange(0, 12)))


def _key(rng: random.Random) -> str:
    while True:
        key = "".join(rng.choice(_KEY_CHARS) for _ in range(rng.randrange(1, 10)))
        if key_problem(key) is None:
            return key


def _text(rng: random.Random, chars: str) -> str:
    """A note, heading or fixed key: no line break."""
    return "".join(rng.choice(chars) for _ in range(rng.randrange(0, 12)))


def _line(rng: random.Random) -> SheetLine:
    kind = rng.choice(["edit", "edit", "edit", "fixed", "label"])
    if kind == "edit":
        return SheetLine(_key(rng), _value(rng))
    if kind == "fixed":
        key = _text(rng, string.ascii_letters + " :-_")
        while ": " in key:
            key = key.replace(": ", ":")
        return SheetLine(key, _value(rng), "fixed")
    return SheetLine("", _value(rng), "label")


def _random_sheet(rng: random.Random) -> Sheet:
    notes = tuple(_text(rng, string.ascii_letters + " #!:=[]") for _ in range(rng.randrange(0, 4)))
    headings: list[str] = []
    while len(headings) < rng.randrange(0, 5):
        heading = _text(rng, string.ascii_letters + " -[]#=./")
        if heading not in headings:
            headings.append(heading)
    blocks = tuple(SheetBlock(h, tuple(_line(rng) for _ in range(rng.randrange(0, 6)))) for h in headings)
    return Sheet(notes, blocks, common=headings[0] if headings and rng.random() < 0.5 else None)


def test_a_sheet_reads_back_as_written() -> None:
    rng = random.Random(1259)
    for _ in range(500):
        sheet = _random_sheet(rng)
        read = msgspec.structs.replace(sheet, common=None)
        assert parse_sheet(sheet.text()).sheet == read, sheet.text()
        assert parse_sheet(sheet.text().replace("\n", "\r\n")).sheet == read, sheet.text()


def test_the_escapes_round_trip_any_value() -> None:
    rng = random.Random(1259)
    for _ in range(2000):
        value = _value(rng)
        assert "\n" not in escape(value) and "\r" not in escape(value)
        assert unescape(escape(value)) == value


@pytest.mark.parametrize("value", ["a\nb", "a\r\nb", "back\\slash", "\\n as typed", "\u2028", "ends with \\", "\t", ""])
def test_a_value_keeps_every_character(value: str) -> None:
    sheet = Sheet(blocks=(SheetBlock("a", (SheetLine("K", value),)),))
    assert "\r" not in sheet.text()
    assert parse_sheet(sheet.text()).sheet == sheet


def test_the_text_reads_as_the_design_shows_it() -> None:
    sheet = Sheet(
        notes=("Every tag.", ""),
        blocks=(
            SheetBlock("all files", (SheetLine("ALBUM", "Night Ferry"), SheetLine("picture", "front", "fixed"))),
            SheetBlock("01.flac", (SheetLine("", "not written by salmon", "label"), SheetLine("LYRICS", "a\nb"))),
        ),
    )
    assert sheet.text() == (
        "# Every tag.\n#\n\n"
        "[all files]\nALBUM=Night Ferry\n#! picture: front\n\n"
        "[01.flac]\n# not written by salmon\nLYRICS=a\\nb\n"
    )


def test_another_backslash_is_kept_as_typed() -> None:
    assert parse_sheet("[a]\nK=a\\tb\\").sheet.blocks[0].lines == (SheetLine("K", "a\\tb\\"),)


def test_a_fixed_line_with_an_empty_key_reads_back_whole() -> None:
    sheet = Sheet(blocks=(SheetBlock("a", (SheetLine("", "x: y", "fixed"),)),))
    assert sheet.text() == "[a]\n#! : x: y\n"
    assert parse_sheet(sheet.text()).sheet == sheet


def test_a_fixed_line_typed_without_a_key_is_read_as_its_value() -> None:
    assert parse_sheet("[a]\n#! front cover\n").sheet.blocks[0].lines == (SheetLine("", "front cover", "fixed"),)


def test_a_byte_order_mark_is_dropped() -> None:
    assert parse_sheet("\ufeff# note\n[a]\nK=v\n").sheet.notes == ("note",)


def test_the_lines_are_numbered_as_in_the_text() -> None:
    parsed = parse_sheet("# note\n\n[a]\nK=v\n# label\n\n[b]\nL=w\n")
    assert parsed.header_lines == (3, 7)
    assert parsed.line_numbers == ((4, 5), (8,))


@pytest.mark.parametrize(
    ("text", "line", "fragment"),
    [
        ("# n\nK=v\n[a]\n", 2, "before the first ["),
        ("[a]\nTITEL Night Ferry\n", 2, "no = in 'TITEL Night Ferry'"),
        ("[a]\nTITEL a\rb\n", 2, "no = in 'TITEL a\\rb'"),
        ("[a]\n=v\n", 2, "empty"),
        ("[a]\n TITLE=x\n", 2, "space"),
        ("[a]\n#TITLE=x\n", None, None),
        ("[a]\n[b]\n[a]\n", 3, "[a] is given twice"),
        ("# a\rb\n[a]\n", 1, "carriage return"),
    ],
)
def test_a_line_the_sheet_cannot_read_is_refused_with_its_number(text: str, line: int | None, fragment: str) -> None:
    if line is None:
        # A comment, not a key: nothing to refuse.
        assert parse_sheet(text).sheet.blocks[0].lines == (SheetLine("", "TITLE=x", "label"),)
        return
    with pytest.raises(SheetError) as refused:
        parse_sheet(text)
    assert refused.value.line == line
    assert fragment in str(refused.value)


def test_an_error_names_its_line_and_block() -> None:
    assert str(SheetError("no = in 'x'", line=23, heading="03.flac")) == "line 23, in [03.flac]: no = in 'x'"
    assert str(SheetError("no block", heading="03.flac")) == "in [03.flac]: no block"
    assert str(SheetError("bad", line=2)) == "line 2: bad"


@pytest.mark.parametrize("key", ["", "#K", "[K", " K", "K ", "K\x01", "A\nB", "A=B", "K\x7f"])
def test_key_problem_refuses(key: str) -> None:
    assert key_problem(key) is not None


@pytest.mark.parametrize("key", ["TITLE", "TXXX:MOOD", "COMM::eng", "A B", "K#", "K]"])
def test_key_problem_accepts(key: str) -> None:
    assert key_problem(key) is None


def test_reopened_puts_one_error_on_top_with_the_line_renumbered() -> None:
    first = "# note\n[a]\nbad\n"
    with pytest.raises(SheetError) as refused:
        parse_sheet(first)
    again = reopened(first, refused.value)
    assert again.split("\n")[0] == "# Error: line 4, in [a]: no = in 'bad'"
    assert again.split("\n")[3] == "bad"
    with pytest.raises(SheetError) as refused_again:
        parse_sheet(again)
    assert reopened(again, refused_again.value) == again


def test_a_reopened_text_reads_its_error_as_the_first_note() -> None:
    text = reopened("[a]\nK=v\n", SheetError("no block", heading="b"))
    assert parse_sheet(text).sheet.notes == ("Error: in [b]: no block",)


@pytest.mark.parametrize(
    "build",
    [
        lambda: Sheet(blocks=(SheetBlock("a", (SheetLine("#K", "v"),)),)),
        lambda: Sheet(blocks=(SheetBlock("a", (SheetLine("a: b", "v", "fixed"),)),)),
        lambda: Sheet(blocks=(SheetBlock("a", (SheetLine("a\nb", "v", "fixed"),)),)),
        lambda: Sheet(notes=("a\nb",)),
        lambda: Sheet(blocks=(SheetBlock("a\rb"),)),
        lambda: Sheet(blocks=(SheetBlock("a"), SheetBlock("a"))),
        lambda: Sheet(blocks=(SheetBlock("a"),), common="x"),
    ],
)
def test_a_sheet_that_could_not_be_read_back_is_refused(build: Callable[[], Sheet]) -> None:
    with pytest.raises(ValueError):
        build()
