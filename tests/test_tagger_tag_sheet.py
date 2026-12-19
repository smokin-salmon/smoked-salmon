"""An album's tags as one sheet, and the edited sheet read back with every check (#1259)."""

import random
from collections.abc import Callable

import pytest
from helpers.uploader_dry_run import METADATA

from salmon import cfg
from salmon.sheet import SheetError, parse_sheet
from salmon.tagger.retagger import collect_album_data
from salmon.tagger.tag_codecs import FileTags, Format, grouped
from salmon.tagger.tag_sheet import (
    ALL_FILES,
    album_sheet,
    change_summary,
    changed_files,
    others_summary,
    read_sheet,
    upload_form_warnings,
)

# Every character the text form escapes or must keep, and the separators str.splitlines() would split on.
_VALUE_CHARS = ["\n", "\r", "\\", "=", "#", "[", "]", " ", "\t", "\u2028", "\x85", "é", ":", *"abcXYZ019"]
_FLAC_KEYS = ["TITLE", "ARTIST", "ALBUM", "GENRE", "TRACKNUMBER", "COMMENT", "DATE", "LYRICS", "MOOD", "X_CUSTOM"]
_ID3_KEYS = ["TIT2", "TPE1", "TALB", "TCON", "TRCK", "COMM::eng", "TXXX:MOOD", "TXXX:ENCODER", "WOAR", "USLT::eng"]
# ID3 keys that take one value, or each value once.
_ONE_VALUE = {"USLT::eng"}
_UNIQUE = {"WOAR"}
_NAMES = ["01 - [Live] #1 = One.flac", "CD2/02 - x.flac", "03.flac", "a]b.flac", "[04].flac", " 05 .flac"]


def _value(rng: random.Random) -> str:
    return "".join(rng.choice(_VALUE_CHARS) for _ in range(rng.randrange(0, 100 if rng.random() < 0.1 else 12)))


def _values(rng: random.Random, key: str) -> list[str]:
    count = 1 if key in _ONE_VALUE else rng.randrange(1, 4)
    values = [_value(rng) for _ in range(count)]
    return list(dict.fromkeys(values)) if key in _UNIQUE else values


def _spelled(rng: random.Random, fmt: Format, key: str) -> str:
    if fmt == "ID3":
        return key
    return rng.choice([key, key.lower(), key.title()])


def _random_album(rng: random.Random) -> dict[str, FileTags]:
    fmt: Format = rng.choice(["FLAC", "ID3"])
    pool = _FLAC_KEYS if fmt == "FLAC" else _ID3_KEYS
    names = rng.sample(_NAMES, rng.randrange(1, 7))
    shared = {key: _values(rng, key) for key in rng.sample(pool, rng.randrange(0, 4))}
    fixed_shared = [("picture", "front cover, image/jpeg, 1 KB")] if rng.random() < 0.3 else []
    files: dict[str, FileTags] = {}
    for name in names:
        lines = [(_spelled(rng, fmt, key), value) for key, values in shared.items() for value in values]
        for key in rng.sample([key for key in pool if key not in shared], rng.randrange(0, 5)):
            lines += [(_spelled(rng, fmt, key), value) for value in _values(rng, key)]
        rng.shuffle(lines)
        fixed = fixed_shared + ([("NOTE", "bell")] if rng.random() < 0.2 else [])
        files[name] = FileTags(fmt, tuple(lines), tuple(fixed))
    return files


def _by_key(files: dict[str, FileTags], edited: dict[str, tuple[tuple[str, str], ...]]) -> tuple[dict, dict]:
    return (
        {name: grouped(tags.format, edited[name]) for name, tags in files.items()},
        {name: grouped(tags.format, tags.editable) for name, tags in files.items()},
    )


def test_an_album_reads_back_as_its_tags() -> None:
    rng = random.Random(1259)
    for _ in range(300):
        files = _random_album(rng)
        text = album_sheet(files).text()
        edited = read_sheet(parse_sheet(text), files)
        after, before = _by_key(files, edited)
        assert after == before, text
        assert changed_files(files, edited) == [], text
        assert read_sheet(parse_sheet(text.replace("\n", "\r\n")), files) == edited


def _flac(*lines: tuple[str, str], fixed: tuple[tuple[str, str], ...] = ()) -> FileTags:
    return FileTags("FLAC", lines, fixed, frozenset(key.upper() for key, _ in fixed if key != "picture"))


def _album() -> dict[str, FileTags]:
    shared = (("ALBUM", "Night Ferry"), ("ARTIST", "Harbour"), ("COMMENT", "From the store"))
    return {
        "01.flac": _flac(("TITLE", "One"), ("TRACKNUMBER", "1"), *shared, ("LYRICS", "la\nla")),
        "02.flac": _flac(("TITLE", "Two"), ("TRACKNUMBER", "2"), *shared, ("LYRICS", "lo")),
        "03.flac": _flac(("TITLE", "Three"), ("TRACKNUMBER", "3"), *shared, fixed=(("NOTE", "bell"),)),
    }


def test_file_names_with_brackets_hashes_and_equals_are_headings() -> None:
    files = {name: _flac(("TITLE", name)) for name in _NAMES}
    assert read_sheet(parse_sheet(album_sheet(files).text()), files).keys() == files.keys()


def test_a_block_lists_salmons_tags_first_then_the_others_long_values_last() -> None:
    tags = (("LYRICS", "a\nb"), ("MOOD", "calm"), ("TRACKNUMBER", "1"), ("TITLE", "x" * 81), ("ARTIST", "B"))
    text = album_sheet({"01.flac": _flac(*tags, fixed=(("picture", "front cover"),))}).text()

    # One file: no [all files]. Short before long in each group; the label between the groups; fixed lines last.
    assert [line for line in text.split("\n") if line and not line.startswith("# ")] == [
        "[01.flac]",
        "ARTIST=B",
        "TRACKNUMBER=1",
        "TITLE=" + "x" * 81,
        "MOOD=calm",
        "LYRICS=a\\nb",
        "#! picture: front cover",
    ]
    assert text.index("TITLE=") < text.index("# not written by salmon") < text.index("MOOD=")


def test_a_key_goes_in_all_files_only_with_the_same_values_in_the_same_order() -> None:
    files = {
        "01.flac": _flac(("Album", "A"), ("GENRE", "Folk"), ("GENRE", "Pop"), ("MOOD", "x")),
        "02.flac": _flac(("ALBUM", "A"), ("GENRE", "Pop"), ("GENRE", "Folk"), ("MOOD", "x")),
    }
    sheet = album_sheet(files)

    assert sheet.common == ALL_FILES
    assert [block.heading for block in sheet.blocks] == [ALL_FILES, "01.flac", "02.flac"]
    assert [(line.key, line.value) for line in sheet.blocks[0].lines if line.kind == "edit"] == [
        ("Album", "A"),
        ("MOOD", "x"),
    ]
    assert [(line.key, line.value) for line in sheet.blocks[2].lines] == [("GENRE", "Pop"), ("GENRE", "Folk")]


@pytest.mark.parametrize("review_as_comment_tag", [False, True])
def test_a_comment_edit_warns_only_when_the_review_is_written_as_the_comment(
    monkeypatch, review_as_comment_tag
) -> None:
    """With review_as_comment_tag off, the upload's review never comes from COMMENT: its edit parts nothing."""
    monkeypatch.setattr(cfg.upload.formatting, "review_as_comment_tag", review_as_comment_tag)
    files = {"01.flac": _flac(("ALBUM", "Night Ferry"), ("COMMENT", "Visit store.example"))}
    edited = {"01.flac": (("ALBUM", "Night Ferry"), ("COMMENT", "Ripped by me"))}
    album = collect_album_data({**METADATA, "upc": None, "title": "Night Ferry", "comment": "A fine review"})

    warnings = upload_form_warnings(files, edited, album)

    assert [w for w in warnings if w.startswith("COMMENT")] == (
        [
            "COMMENT is now 'Ripped by me' in 1 file; the upload's review is still 'A fine review'. "
            "To change both, answer No at the upload question and edit the metadata."
        ]
        if review_as_comment_tag
        else []
    )


def test_an_album_artist_edit_is_not_warned_when_the_upload_writes_no_album_artist() -> None:
    """A various artists album with an empty various word writes no ALBUMARTIST: the upload's artists are not empty."""
    files = {"01.flac": _flac(("ALBUM", "Night Ferry"))}
    edited = {"01.flac": (("ALBUM", "Night Ferry"), ("ALBUMARTIST", "Various Artists"))}

    assert upload_form_warnings(files, edited, {"album": "Night Ferry"}) == []
    assert len(upload_form_warnings(files, edited, {"album": "Night Ferry", "albumartist": "Harbour"})) == 1


def test_a_flac_sheet_says_its_keys_ignore_case_and_an_id3_one_does_not() -> None:
    """The web's cards strike a tag from every file by its key: MOOD and mood are one in a FLAC, never in an MP3."""
    assert album_sheet(_album()).keys_ignore_case is True
    assert album_sheet({"01.flac": _flac(("TITLE", "One"))}).keys_ignore_case is True
    assert album_sheet({"01.mp3": FileTags("ID3", (("TIT2", "One"),), ())}).keys_ignore_case is False


def test_an_id3_sheet_names_its_frames() -> None:
    files = {"01.mp3": FileTags("ID3", (("TIT2", "One"), ("TXXX:MOOD", "calm")), ())}
    notes = " ".join(album_sheet(files).notes)
    assert "TIT2 title" in notes and "TXXX custom text" in notes


def _drop_block(text: str, heading: str) -> str:
    lines = text.split("\n")
    start = lines.index(f"[{heading}]")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
    return "\n".join(lines[:start] + lines[end:])


@pytest.mark.parametrize(
    ("edit", "marker", "heading", "fragment"),
    [
        (lambda t: t.replace("[02.flac]", "[02.flc]"), "[02.flc]", "02.flc", "names no file"),
        (lambda t: _drop_block(t, "02.flac"), None, "02.flac", "no block"),
        (lambda t: t + "BAD~KEY=x\n", "BAD~KEY=x", "03.flac", "BAD~KEY"),
        (lambda t: t + "NOTE=x\n", "NOTE=x", "03.flac", "read-only"),
        (lambda t: t.replace("TITLE=Two\n", ""), "[02.flac]", "02.flac", "TITLE"),
        (lambda t: t.replace("TITLE=Two\n", "TITLE= \n"), "[02.flac]", "02.flac", "TITLE"),
        (lambda t: t.replace("ALBUM=Night Ferry\n", ""), "[01.flac]", "01.flac", "ALBUM"),
    ],
)
def test_each_refusal_names_its_line_and_block(
    edit: Callable[[str], str], marker: str | None, heading: str, fragment: str
) -> None:
    files = _album()
    text = edit(album_sheet(files).text())

    with pytest.raises(SheetError) as refused:
        read_sheet(parse_sheet(text), files)

    assert refused.value.heading == heading
    assert fragment in refused.value.message
    assert refused.value.line == (text.split("\n").index(marker) + 1 if marker else None)


def test_an_id3_value_the_frame_cannot_hold_is_refused() -> None:
    files = {"01.mp3": FileTags("ID3", (("TIT2", "One"), ("TDRC", "2021")), ())}
    text = album_sheet(files).text().replace("TDRC=2021", "TDRC=May 2021")
    with pytest.raises(SheetError) as refused:
        read_sheet(parse_sheet(text), files)
    assert refused.value.line == text.split("\n").index("TDRC=May 2021") + 1


def test_a_tag_left_as_the_file_holds_it_is_never_refused() -> None:
    """Only a changed tag is checked: mutagen reads TDRC with a space, and a file may hold a comment in no language."""
    files = {
        "01.mp3": FileTags(
            "ID3", (("TIT2", "One"), ("TDRC", "2021-05-14 12:30"), ("COMM::123", "x"), ("TXXX:MOOD", "calm")), ()
        )
    }
    text = album_sheet(files).text().replace("TXXX:MOOD=calm", "TXXX:MOOD=quiet")

    edited = read_sheet(parse_sheet(text), files)

    assert dict(edited["01.mp3"])["TXXX:MOOD"] == "quiet"


def test_a_changed_tag_is_still_checked() -> None:
    files = {"01.mp3": FileTags("ID3", (("TIT2", "One"), ("COMM::123", "x")), ())}
    text = album_sheet(files).text().replace("COMM::123=x", "COMM::123=y")
    with pytest.raises(SheetError) as refused:
        read_sheet(parse_sheet(text), files)
    assert refused.value.line == text.split("\n").index("COMM::123=y") + 1
    assert "COMM::123" in refused.value.message


def test_composer_is_required_on_a_classical_release_only() -> None:
    def removing_composer(genre: str) -> None:
        files = {"01.flac": _flac(("TITLE", "One"), ("GENRE", genre), ("COMPOSER", "Bach"))}
        read_sheet(parse_sheet(album_sheet(files).text().replace("COMPOSER=Bach\n", "")), files)

    removing_composer("Folk")
    with pytest.raises(SheetError, match="COMPOSER"):
        removing_composer("Baroque")


def test_a_required_tag_a_file_never_had_is_not_asked_for() -> None:
    files = {"01.flac": _flac(("MOOD", "calm"))}
    assert read_sheet(parse_sheet(album_sheet(files).text()), files) == {"01.flac": (("MOOD", "calm"),)}


def test_all_files_lines_come_first_and_add_to_the_files_own() -> None:
    files = _album()
    text = album_sheet(files).text().replace("[01.flac]\n", "[01.flac]\nARTIST=Guest\n")

    edited = read_sheet(parse_sheet(text), files)

    assert grouped("FLAC", edited["01.flac"])["ARTIST"] == ["Harbour", "Guest"]
    assert changed_files(files, edited) == ["01.flac"]


def test_a_case_or_an_order_of_keys_is_no_change() -> None:
    files = {"01.flac": _flac(("Title", "One"), ("ARTIST", "B"))}
    assert changed_files(files, {"01.flac": (("ARTIST", "B"), ("TITLE", "One"))}) == []
    assert changed_files(files, {"01.flac": (("Title", "One"), ("ARTIST", "B"), ("ARTIST", "C"))}) == ["01.flac"]


def test_the_summary_says_what_is_written() -> None:
    files = _album()
    text = album_sheet(files).text().replace("COMMENT=From the store\n", "").replace("TITLE=Two", "TITLE=Deux")
    text = text.replace("[03.flac]\n", "[03.flac]\nMOOD=calm\n")

    edited = read_sheet(parse_sheet(text), files)

    assert change_summary(files, edited) == (
        "Writing 3 files: COMMENT removed from 3, TITLE changed in 1, MOOD added to 1."
    )


def test_a_long_summary_is_cut() -> None:
    files = {"01.flac": _flac(("TITLE", "One"))}
    edited = {"01.flac": (("TITLE", "One"), *((f"K{i}", "v") for i in range(9)))}
    assert change_summary(files, edited) == (
        "Writing 1 file: K0 added to 1, K1 added to 1, K2 added to 1, K3 added to 1, K4 added to 1, K5 added to 1, "
        "and 3 more."
    )


def test_the_ask_list_names_the_tags_salmon_does_not_write() -> None:
    files = _album()
    files["03.flac"] = _flac(("TITLE", "Three"), ("Mood", "calm"))
    assert others_summary(files) == "Not written by salmon: LYRICS (2 files), MOOD (1)."
    assert others_summary({"01.flac": _flac(("TITLE", "One"))}) == "Every tag was written by salmon."


def test_the_upload_form_warning_names_an_edit_that_parts_the_files_from_the_upload() -> None:
    files = {
        "01.flac": _flac(("ALBUM", "Night Ferry"), ("LABEL", "Kept")),
        "02.flac": _flac(("ALBUM", "Night Ferry"), ("LABEL", "Kept")),
    }
    album = {"album": "Night Ferry", "label": "Store Label", "genre": ["Folk", "Pop"]}

    def warned(edited: dict[str, tuple[tuple[str, str], ...]]) -> list[str]:
        return upload_form_warnings(files, edited, album)

    # ALBUM edited in both files: one line naming it, the count and the upload's title.
    [line] = warned({name: (("ALBUM", "Night Ferry Live"), ("LABEL", "Kept")) for name in files})
    assert "ALBUM" in line and "2 files" in line and "'Night Ferry'" in line and "answer No" in line
    # A LABEL that already differed (kept by #1240) and was not edited: nothing.
    assert warned({name: tags.editable for name, tags in files.items()}) == []
    # LABEL edited to the upload's: nothing.
    assert warned({name: (("ALBUM", "Night Ferry"), ("LABEL", "Store Label")) for name in files}) == []
    # GENRE added in the upload's order or another: nothing.
    assert warned({name: (*tags.editable, ("GENRE", "Pop"), ("GENRE", "Folk")) for name, tags in files.items()}) == []
    # ALBUM removed from one file: named as removed.
    [removed] = warned({"01.flac": (("LABEL", "Kept"),), "02.flac": files["02.flac"].editable})
    assert "ALBUM" in removed and "removed" in removed and "1 file" in removed
    # ALBUM edited to two values: a line for each, each counting its own files.
    first, second = warned(
        {"01.flac": (("ALBUM", "A"), ("LABEL", "Kept")), "02.flac": (("ALBUM", "B"), ("LABEL", "Kept"))}
    )
    assert "'A' in 1 file" in first and "'B' in 1 file" in second
