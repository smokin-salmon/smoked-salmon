"""Retagging writes ALBUMARTISTS, one value per main artist of the album, beside the joined ALBUMARTIST (#1234)."""

import anyio
import msgspec
import pytest
from helpers.tagger_multi_value_tags import (
    _flac_album,
    _gather,
    _metadata,
    _mp3_album,
    _trackmeta,
    _write_flac,
    _write_m4a,
)
from mutagen.flac import FLAC
from mutagen.id3 import TXXX
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

from salmon import cfg
from salmon.converter import transcoding
from salmon.tagger.retagger import collect_album_data, print_changes, tag_files
from salmon.tagger.tags import print_a_tag

DUO = [("Dree Low", "main"), ("Owen", "main")]
CROWD = [(name, "main") for name in ("A", "B", "C", "D")]


def _formatting(monkeypatch, **settings):
    monkeypatch.setattr(
        cfg.upload,
        "formatting",
        msgspec.structs.replace(cfg.upload.formatting, various_artist_threshold=4, **settings),
    )


@pytest.fixture(autouse=True)
def _default_formatting(monkeypatch):
    _formatting(monkeypatch)


def _tag(tmp_path, album_artists):
    metadata = {**_metadata(_trackmeta(album_artists)), "artists": album_artists}
    anyio.run(lambda: tag_files(str(tmp_path), _gather(tmp_path), metadata, auto_rename=True))


def test_flac_gets_one_albumartists_value_per_main_artist(tmp_path):
    path = _flac_album(tmp_path)

    _tag(tmp_path, [*DUO, ("Guest", "guest")])

    audio = FLAC(path)
    assert audio["albumartists"] == ["Dree Low", "Owen"]
    assert audio["albumartist"] == ["Dree Low & Owen"]


def test_mp3_gets_one_txxx_frame_and_replaces_a_stale_one_in_another_case(tmp_path):
    path = _mp3_album(tmp_path, TXXX(encoding=3, desc="albumartists", text=["Stale"]))

    _tag(tmp_path, DUO)

    tags = MP3(path).tags
    assert tags is not None
    assert [f.desc for f in tags.getall("TXXX") if f.desc.lower() == "albumartists"] == ["ALBUMARTISTS"]
    assert tags["TXXX:ALBUMARTISTS"].text == ["Dree Low", "Owen"]
    assert tags["TPE2"].text == ["Dree Low & Owen"]


def test_a_transcoded_mp3_carries_the_albumartists_frame(tmp_path):
    flac_dir, mp3_dir = tmp_path / "flac", tmp_path / "mp3"
    flac_dir.mkdir()
    mp3_dir.mkdir()
    flac_path = _flac_album(flac_dir)
    _tag(flac_dir, DUO)
    transcoded = _mp3_album(mp3_dir)
    MP3(transcoded).delete()

    flac_obj, tag_dict = transcoding._parse_flac_tags(flac_path)
    transcoding._copy_tags(tag_dict, flac_obj, transcoded)

    tags = MP3(transcoded).tags
    assert tags is not None
    assert [f.desc for f in tags.getall("TXXX") if f.desc.lower() == "albumartists"] == ["ALBUMARTISTS"]
    assert tags["TXXX:ALBUMARTISTS"].text == ["Dree Low", "Owen"]


@pytest.mark.parametrize("kind", ["flac", "mp3", "mp3 lowercase"])
def test_a_various_album_writes_none_and_removes_an_existing_one(tmp_path, kind):
    if kind == "flac":
        path = _flac_album(tmp_path, ALBUMARTISTS=["Old"])
    else:
        desc = "albumartists" if kind == "mp3 lowercase" else "ALBUMARTISTS"
        path = _mp3_album(tmp_path, TXXX(encoding=3, desc=desc, text=["Old"]))

    _tag(tmp_path, CROWD)

    if kind == "flac":
        assert "albumartists" not in FLAC(path)
        assert FLAC(path)["albumartist"] == [cfg.upload.formatting.various_artist_word]
    else:
        tags = MP3(path).tags
        assert tags is not None
        assert [f.desc for f in tags.getall("TXXX") if f.desc.lower() == "albumartists"] == []


@pytest.mark.parametrize("kind", ["flac", "mp3"])
def test_a_various_album_writes_every_main_artist_when_the_setting_is_on(tmp_path, monkeypatch, kind):
    _formatting(monkeypatch, album_artists_when_various=True)
    path = _flac_album(tmp_path) if kind == "flac" else _mp3_album(tmp_path)

    _tag(tmp_path, CROWD)

    if kind == "flac":
        assert FLAC(path)["albumartists"] == ["A", "B", "C", "D"]
        assert FLAC(path)["albumartist"] == [cfg.upload.formatting.various_artist_word]
    else:
        tags = MP3(path).tags
        assert tags is not None
        assert tags["TXXX:ALBUMARTISTS"].text == ["A", "B", "C", "D"]


def test_an_m4a_gets_no_albumartists(tmp_path):
    _write_m4a(tmp_path / "01.m4a", trkn=[(1, 0)])

    _tag(tmp_path, DUO)

    assert not [key for key in MP4(tmp_path / "01.m4a") if "albumartists" in key.lower()]


@pytest.mark.parametrize("m4a_first", [True, False], ids=["m4a first", "flac first"])
def test_the_preview_names_the_files_that_do_not_get_albumartists_whichever_is_first(tmp_path, capsys, m4a_first):
    # The preview read the first file for the whole folder: an M4A first hid the tag the FLAC gets, a FLAC first
    # showed the tag the M4A does not.
    _write_m4a(tmp_path / ("01.m4a" if m4a_first else "02.m4a"), trkn=[(1, 0)])
    _write_flac(tmp_path / ("02.flac" if m4a_first else "01.flac"), TRACKNUMBER="2", TITLE="Song")
    tags = _gather(tmp_path)
    assert list(tags)[0].endswith("m4a") is m4a_first
    metadata = {**_metadata(_trackmeta(DUO)), "artists": DUO}

    print_changes(collect_album_data(metadata), {}, next(iter(tags.values())), tags=tags)

    lines = [line for line in capsys.readouterr().out.splitlines() if "albumartists" in line]
    assert len(lines) == 1
    assert "Dree Low; Owen" in lines[0]
    assert "flac" not in lines[0]
    assert lines[0].endswith("(not 01.m4a)" if m4a_first else "(not 02.m4a)")


def _preview_line(tmp_path, capsys):
    tags = _gather(tmp_path)
    metadata = {**_metadata(_trackmeta(DUO)), "artists": DUO}
    print_changes(collect_album_data(metadata), {}, next(iter(tags.values())), tags=tags)
    (line,) = [line for line in capsys.readouterr().out.splitlines() if "albumartists" in line]
    return line


def test_the_preview_names_the_one_file_that_does_not_get_albumartists(tmp_path, capsys):
    for number in (1, 2, 3):
        _write_flac(tmp_path / f"0{number}.flac", TRACKNUMBER=str(number), TITLE="Song")
    _write_m4a(tmp_path / "05.m4a", trkn=[(5, 0)])

    line = _preview_line(tmp_path, capsys)

    assert line.endswith("(not 05.m4a)")
    assert "flac" not in line


def test_the_preview_names_three_files_that_do_not_get_albumartists_then_the_count(tmp_path, capsys):
    _write_flac(tmp_path / "01.flac", TRACKNUMBER="1", TITLE="Song")
    for number in range(5, 10):
        _write_m4a(tmp_path / f"0{number}.m4a", trkn=[(number, 0)])

    line = _preview_line(tmp_path, capsys)

    assert line.endswith("(not 05.m4a, 06.m4a, 07.m4a and 2 more)")


def test_albumartists_is_in_the_tag_printout_after_albumartist(tmp_path, capsys):
    path = _flac_album(tmp_path, ALBUMARTIST=["Dree Low & Owen"], ALBUMARTISTS=["Dree Low", "Owen"])

    print_a_tag(_gather(tmp_path)[path.name])

    keys = [line[2:].split(":")[0] for line in capsys.readouterr().out.splitlines() if line.startswith("> ")]
    assert keys.index("albumartists") == keys.index("albumartist") + 1


@pytest.mark.parametrize("kind", ["flac", "mp3"])
def test_no_main_artist_leaves_an_existing_albumartists(tmp_path, kind):
    if kind == "flac":
        path = _flac_album(tmp_path, ALBUMARTISTS=["Kept"])
    else:
        path = _mp3_album(tmp_path, TXXX(encoding=3, desc="ALBUMARTISTS", text=["Kept"]))

    _tag(tmp_path, [("Guest", "guest")])

    if kind == "flac":
        assert FLAC(path)["albumartists"] == ["Kept"]
    else:
        tags = MP3(path).tags
        assert tags is not None
        assert tags["TXXX:ALBUMARTISTS"].text == ["Kept"]


def test_a_various_album_with_an_empty_various_word_still_removes_an_existing_albumartists(tmp_path, monkeypatch):
    # The empty word leaves ALBUMARTIST unwritten too, but the album has main artists: it is various, not artist-less.
    _formatting(monkeypatch, various_artist_word="")
    path = _flac_album(tmp_path, ALBUMARTISTS=["Old"])

    _tag(tmp_path, CROWD)

    assert "albumartists" not in FLAC(path)


def test_no_main_artist_with_a_zero_threshold_writes_the_various_word_and_removes_albumartists(tmp_path, monkeypatch):
    # A threshold of 0 makes every album various, an artist-less one included: ALBUMARTIST is written, so this is the
    # various case, not the one that leaves both tags as they are.
    monkeypatch.setattr(
        cfg.upload, "formatting", msgspec.structs.replace(cfg.upload.formatting, various_artist_threshold=0)
    )
    path = _flac_album(tmp_path, ALBUMARTISTS=["Old"])

    _tag(tmp_path, [("Guest", "guest")])

    assert FLAC(path)["albumartist"] == [cfg.upload.formatting.various_artist_word]
    assert "albumartists" not in FLAC(path)
