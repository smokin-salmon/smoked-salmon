"""Every tag of a FLAC, MP3 or DSD file as lines, and the edited lines written back (#1259)."""

from pathlib import Path

import pytest
from helpers.album_files import write_flac, write_mp3
from helpers.dsd import write_dsf
from helpers.tagger_multi_value_tags import _write_m4a
from mutagen import id3
from mutagen.dsf import DSF
from mutagen.flac import FLAC, Picture, VCFLACDict
from mutagen.mp3 import MP3

from salmon.sheet import parse_sheet
from salmon.tagger.tag_codecs import (
    FileTags,
    Format,
    grouped,
    is_salmon_key,
    key_error,
    legend,
    read_file_tags,
    salmon_rank,
    upload_form_field,
    value_error,
    write_file_tags,
)
from salmon.tagger.tag_sheet import album_sheet


def _picture() -> Picture:
    picture = Picture()
    picture.type = 3
    picture.mime = "image/jpeg"
    picture.width = picture.height = 600
    picture.data = b"j" * 3000
    return picture


def _flac(path: Path) -> Path:
    write_flac(path)
    tagged = FLAC(path)
    tagged["Title"] = "A"
    tagged["ARTIST"] = ["B", "C"]
    tagged["LYRICS"] = "x\r\ny"
    tagged["METADATA_BLOCK_PICTURE"] = "Q" * 40_000
    tagged.add_picture(_picture())
    tagged.save()
    return path


def _mp3(path: Path, v2_version: int = 4) -> Path:
    return write_mp3(
        path,
        id3.TIT2(encoding=3, text=["One"]),
        id3.TPE1(encoding=3, text=["Artist"]),
        id3.TXXX(encoding=3, desc="MOOD", text=["calm", "quiet"]),
        id3.COMM(encoding=3, desc="", lang="eng", text=["A review"]),
        id3.COMM(encoding=3, desc="iTunNORM", lang="eng", text=["0000"]),
        id3.USLT(encoding=3, desc="", lang="eng", text="la\nla"),
        id3.WOAR(url="https://a.test"),
        id3.WOAR(url="https://b.test"),
        id3.WXXX(encoding=3, desc="shop", url="https://shop.test"),
        id3.TIPL(encoding=3, people=[["producer", "P"]]),
        id3.APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=b"j" * 3000),
        v2_version=v2_version,
    )


def test_a_flac_reads_as_its_comments_with_pictures_fixed(tmp_path) -> None:
    tags = read_file_tags(str(_flac(tmp_path / "a.flac")))

    assert tags is not None and tags.format == "FLAC"
    assert tags.editable == (("Title", "A"), ("ARTIST", "B"), ("ARTIST", "C"), ("LYRICS", "x\r\ny"))
    assert [label for label, _ in tags.fixed] == ["METADATA_BLOCK_PICTURE", "picture"]
    assert tags.locked == {"METADATA_BLOCK_PICTURE"}
    assert all(len(summary) < 100 and "QQQ" not in summary for _, summary in tags.fixed)
    assert tags.fixed[1][1] == "front cover, image/jpeg, 600x600, 3 KB"


def test_an_mp3_reads_as_form_keys(tmp_path) -> None:
    tags = read_file_tags(str(_mp3(tmp_path / "a.mp3")))

    assert tags is not None and tags.format == "ID3"
    # mutagen orders frames its own way on save: compare without order.
    assert sorted(tags.editable) == sorted(
        [
            ("TIT2", "One"),
            ("TPE1", "Artist"),
            ("TXXX:MOOD", "calm"),
            ("TXXX:MOOD", "quiet"),
            ("COMM::eng", "A review"),
            ("COMM:iTunNORM:eng", "0000"),
            ("USLT::eng", "la\nla"),
            ("WOAR", "https://a.test"),
            ("WOAR", "https://b.test"),
            ("WXXX:shop", "https://shop.test"),
        ]
    )
    assert dict(tags.fixed) == {"TIPL": "producer: P", "APIC:": "front cover, image/jpeg, 3 KB"}


def test_a_tag_the_form_cannot_write_faithfully_is_fixed_whole(tmp_path) -> None:
    path = write_flac(tmp_path / "a.flac")
    tagged = FLAC(path)
    tagged["NOTE"] = ["fine", "bell\x07"]
    tagged["#ODD"] = "x"
    tagged.save()
    mp3 = write_mp3(
        tmp_path / "a.mp3",
        id3.TXXX(encoding=3, desc="a=b", text=["x"]),
        id3.COMM(encoding=3, desc="a:b", lang="eng", text=["x"]),
        id3.TXXX(encoding=3, desc="trailing ", text=["x"]),
    )

    flac_tags = read_file_tags(str(path))
    mp3_tags = read_file_tags(str(mp3))

    assert flac_tags is not None and flac_tags.editable == ()
    assert [label for label, _ in flac_tags.fixed] == ["NOTE", "NOTE", "#ODD"]
    assert flac_tags.locked == {"NOTE", "#ODD"}
    assert mp3_tags is not None and mp3_tags.editable == ()
    assert sorted(label for label, _ in mp3_tags.fixed) == ["COMM:a:b:eng", "TXXX:a=b", "TXXX:trailing "]


def test_a_fixed_line_names_its_tag_on_one_line_without_a_colon_and_space(tmp_path) -> None:
    """A PRIV frame's mutagen key holds its binary data, an APIC's its description: neither may break the sheet."""
    mp3 = write_mp3(
        tmp_path / "a.mp3",
        id3.TIT2(encoding=3, text=["One"]),
        id3.PRIV(owner="WM/MediaClassPrimaryID", data=b"\n\r\x00\xbc: z"),
        id3.APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover: front", data=b"j" * 100),
    )
    path = write_flac(tmp_path / "a.flac")
    tagged = FLAC(path)
    tagged["A: B"] = "bell\x07"
    tagged.save()

    mp3_tags = read_file_tags(str(mp3))
    flac_tags = read_file_tags(str(path))

    assert mp3_tags is not None and sorted(label for label, _ in mp3_tags.fixed) == [
        "APIC:Cover:front",
        "PRIV:WM/MediaClassPrimaryID",
    ]
    assert flac_tags is not None and [label for label, _ in flac_tags.fixed] == ["A:B"]
    for tags in (mp3_tags, flac_tags):
        sheet = album_sheet({"01": tags})
        assert parse_sheet(sheet.text()).sheet.blocks == sheet.blocks


def _after(fmt: Format, before: FileTags) -> tuple[tuple[str, str], ...]:
    """One tag changed, one removed, one added with a line break and a carriage return in its value."""
    title, artist, added = ("TITLE", "ARTIST", "LYRICS") if fmt == "FLAC" else ("TIT2", "TPE1", "USLT:new:eng")
    kept = tuple((key, value) for key, value in before.editable if key.upper() not in (title, artist))
    return ((title, "Edited"), *kept, (added, "one\r\ntwo\nthree"))


@pytest.mark.parametrize("kind", ["flac", "mp3", "mp3 v2.3", "dsf", "flac without comments", "dsf without tags"])
def test_what_is_written_reads_back(tmp_path, kind: str) -> None:
    if kind == "flac":
        path = write_flac(tmp_path / "a.flac", TITLE="One", ARTIST="Artist", GENRE="Folk")
    elif kind == "flac without comments":
        path = write_flac(tmp_path / "a.flac")
        tagged = FLAC(path)
        tagged.metadata_blocks = [block for block in tagged.metadata_blocks if block.code != 4]
        tagged.tags = None
        tagged.save(deleteid3=True)
    elif kind.startswith("mp3"):
        path = _mp3(tmp_path / "a.mp3", v2_version=3 if "2.3" in kind else 4)
    elif kind == "dsf":
        path = write_dsf(tmp_path / "a.dsf", tags={"TIT2": "One", "TPE1": "Artist"})
    else:
        path = write_dsf(tmp_path / "a.dsf")
    before = read_file_tags(str(path))
    assert before is not None
    after = _after(before.format, before)

    write_file_tags(str(path), before, after)

    read = read_file_tags(str(path))
    assert read is not None
    assert grouped(before.format, read.editable) == grouped(before.format, after)
    assert read.fixed == before.fixed


def test_only_the_changed_keys_are_rewritten(tmp_path) -> None:
    path = write_mp3(
        tmp_path / "a.mp3",
        id3.TIT2(encoding=3, text=["One"]),
        id3.TALB(encoding=0, text=["Album"]),
        id3.APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=b"j" * 3000),
    )
    before = read_file_tags(str(path))
    assert before is not None

    write_file_tags(str(path), before, (("TIT2", "Two"), ("TALB", "Album")))

    tags = MP3(path).tags
    assert tags is not None
    assert tags["TIT2"].text == ["Two"]
    assert tags["TALB"].encoding == 0
    assert tags["APIC:"].data == b"j" * 3000


def test_a_flac_key_is_rewritten_whatever_its_case(tmp_path) -> None:
    path = write_flac(tmp_path / "a.flac")
    tagged = FLAC(path)
    tagged["Title"] = "One"
    tagged.save()
    before = read_file_tags(str(path))
    assert before is not None

    write_file_tags(str(path), before, (("TITLE", "Two"),))

    tags = FLAC(path).tags
    assert isinstance(tags, VCFLACDict) and tags.as_dict() == {"title": ["Two"]}


def test_nothing_is_written_when_nothing_changed(tmp_path) -> None:
    path = write_dsf(tmp_path / "a.dsf", tags={"TIT2": "One"})
    before = read_file_tags(str(path))
    assert before is not None
    data, mtime = path.read_bytes(), path.stat().st_mtime_ns

    write_file_tags(str(path), before, before.editable)

    assert path.read_bytes() == data and path.stat().st_mtime_ns == mtime
    assert DSF(path).tags is not None


def test_an_m4a_is_not_read(tmp_path) -> None:
    _write_m4a(tmp_path / "a.m4a", **{"\xa9nam": "One"})
    assert read_file_tags(str(tmp_path / "a.m4a")) is None


@pytest.mark.parametrize(
    ("fmt", "key"),
    [
        ("FLAC", "É"),
        ("FLAC", "~TILDE"),
        ("FLAC", "METADATA_BLOCK_PICTURE"),
        ("FLAC", "coverart"),
        ("ID3", "TIPL"),
        ("ID3", "APIC"),
        ("ID3", "TZZZ"),
        ("ID3", "title"),
        ("ID3", "TXXX"),
        ("ID3", "TIT2:x"),
        ("ID3", "COMM:x:en"),
        ("ID3", "COMM:x"),
        ("ID3", "COMM:a:b:eng"),
        ("ID3", "WXXX"),
        ("ID3", "WOAR:https://a.test"),
        # ID3v2.3 frames: mutagen reads them as v2.4 ones, so one written would be gone on the next read.
        *[("ID3", frame) for frame in ("TYER", "TDAT", "TIME", "TRDA", "TORY", "IPLS", "TSIZ")],
    ],
)
def test_a_key_the_format_cannot_hold(fmt: Format, key: str) -> None:
    assert key_error(fmt, key) is not None


@pytest.mark.parametrize(
    ("fmt", "key"),
    [
        ("FLAC", "TITLE"),
        ("FLAC", "lyrics"),
        ("ID3", "TIT2"),
        ("ID3", "TXXX:MOOD"),
        ("ID3", "TXXX:"),
        ("ID3", "COMM::eng"),
        ("ID3", "USLT:x:fra"),
        ("ID3", "WOAR"),
        ("ID3", "WXXX:shop"),
        ("ID3", "MVNM"),
    ],
)
def test_a_key_the_format_holds(fmt: Format, key: str) -> None:
    assert key_error(fmt, key) is None


@pytest.mark.parametrize(
    ("key", "values"),
    [("USLT::eng", ["a", "b"]), ("WXXX:x", ["u", "v"]), ("WOAR", ["u", "u"]), ("TDRC", ["May 2021"])],
)
def test_values_an_id3_frame_cannot_hold(key: str, values: list[str]) -> None:
    assert value_error("ID3", key, values) is not None


@pytest.mark.parametrize(
    ("key", "values"),
    [
        # mutagen saves a URL frame in Latin-1, and fails on any other character.
        ("WOAR", ["https://x.test/\u6c34"]),
        ("WXXX:shop", ["https://x.test/\u6c34"]),
        ("WOAR", [""]),
        # mutagen drops an empty value of a text frame, or the whole frame.
        ("TXXX:MOOD", [""]),
        ("TPE1", ["", "b"]),
        ("COMM::eng", [""]),
        # A NUL cuts a USLT short on saving.
        ("USLT::eng", ["a\x00b"]),
    ],
)
def test_values_an_mp3_would_not_give_back(key: str, values: list[str]) -> None:
    assert value_error("ID3", key, values) is not None


def test_a_control_character_is_refused_in_a_flac_too() -> None:
    assert value_error("FLAC", "TITLE", ["a\x00b"]) is not None
    assert value_error("FLAC", "TITLE", [""]) is None
    assert value_error("ID3", "USLT::eng", [""]) is None
    assert value_error("ID3", "WOAR", ["https://x.test/\u00e9"]) is None


@pytest.mark.parametrize(
    ("key", "values"),
    [
        ("TDRC", ["2021"]),
        ("TDRC", ["2021-05-14T10:30"]),
        ("TDRC", ["2021-05-14 10:30:05"]),
        ("WOAR", ["u", "v"]),
        ("TIT2", ["a", "a"]),
    ],
)
def test_values_an_id3_frame_holds(key: str, values: list[str]) -> None:
    # TDRC with a time after a space is what mutagen reads; it writes it back as it is.
    assert value_error("ID3", key, values) is None
    assert value_error("FLAC", key, values) is None


def test_salmons_keys_rank_in_its_print_order() -> None:
    assert salmon_rank("FLAC", "title") == 0 < salmon_rank("FLAC", "ARTIST")  # type: ignore[operator]
    assert salmon_rank("ID3", "TIT2") == 0
    assert is_salmon_key("ID3", "COMM::eng") and not is_salmon_key("ID3", "COMM:iTunNORM:eng")
    assert is_salmon_key("FLAC", "Comment") and not is_salmon_key("FLAC", "LYRICS")
    assert salmon_rank("FLAC", "MOOD") is None


@pytest.mark.parametrize(
    ("fmt", "key", "field"),
    [
        ("FLAC", "album", "album"),
        ("FLAC", "CATALOGNUMBER", "catno"),
        ("FLAC", "TITLE", None),
        ("ID3", "TPE2", "albumartist"),
        ("ID3", "TDRC", "date"),
        ("ID3", "COMM::eng", "comment"),
        ("ID3", "COMM:iTunNORM:eng", None),
    ],
)
def test_the_fields_the_upload_form_is_built_from(fmt: Format, key: str, field: str | None) -> None:
    assert upload_form_field(fmt, key) == field


def test_the_legend_names_each_frame_once() -> None:
    assert legend(["TIT2", "TXXX:A", "TXXX:B", "TPE2", "TBPM", "bogus"]) == (
        "TIT2 title, TXXX custom text, TPE2 album artist, TBPM beats per minute"
    )
