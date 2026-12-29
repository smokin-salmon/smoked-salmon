"""The lineage of a vinyl or cassette rip (#1300): the file it is read from, the question, and each tracker's rule."""

import codecs
import os
from pathlib import Path
from typing import Any

import anyio
import pytest

from salmon import interaction
from salmon.trackers.base import TagRules
from salmon.trackers.dic import DICApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader.conversion_choice import (
    _unavailable_reason,
    choose_conversions,
    get_downconversion_options,
    prompt_downconversion_choice,
)
from salmon.uploader.description import ask_torrent_notes
from salmon.uploader.lineage import lineage_file, without_lineage

TEXT = "Technics SL-1200 > Ortofon 2M Blue > RME ADI-2 > Audacity"
OTHER = "Thanks to everyone."

# The file


@pytest.mark.parametrize(
    ("files", "opened"),
    [
        ({}, None),
        ({"info.txt": TEXT}, "info.txt"),
        ({"INFO.TXT": TEXT}, "INFO.TXT"),
        ({"a.txt": TEXT, "b.txt": OTHER}, None),
        ({"a.txt": OTHER, "My Lineage.txt": TEXT}, "My Lineage.txt"),
        ({"lineage a.txt": TEXT, "lineage b.txt": OTHER}, None),
        ({"lineage.log": TEXT}, None),
        ({"Docs/lineage.txt": TEXT}, "Docs/lineage.txt"),
        ({"Lineage/a.txt": TEXT, "b.txt": OTHER}, None),
        ({"._lineage.txt": OTHER, "info.txt": TEXT}, "info.txt"),
        ({"lineage.txt": " \n", "info.txt": TEXT}, "info.txt"),
    ],
    ids=[
        "none",
        "one",
        "upper case",
        "several",
        "one named lineage",
        "two named lineage",
        "not a text file",
        "sub-folder",
        "only its folder named lineage",
        "macOS metadata",
        "blank",
    ],
)
def test_which_file_the_editor_opens_on(tmp_path, files: dict[str, str], opened: str | None) -> None:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)

    assert lineage_file(str(tmp_path)) == (None if opened is None else (opened, TEXT))


def test_a_symlink_is_never_read(tmp_path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("not for a tracker")
    album = tmp_path / "Album"
    album.mkdir()
    (album / "lineage.txt").symlink_to(secret)
    (album / "Docs").symlink_to(tmp_path, target_is_directory=True)

    assert lineage_file(str(album)) is None


def test_a_pipe_is_not_waited_on(tmp_path) -> None:
    os.mkfifo(tmp_path / "lineage.txt")

    assert lineage_file(str(tmp_path)) is None


@pytest.mark.parametrize(("size", "read"), [(20_000, True), (20_001, False)])
def test_a_big_file_is_skipped(tmp_path, size: int, read: bool) -> None:
    (tmp_path / "lineage.txt").write_text("x" * size)

    assert (lineage_file(str(tmp_path)) is not None) is read


CAFE = "Café deck\nOrtofon\n"


@pytest.mark.parametrize(
    "data",
    [
        CAFE.encode(),
        codecs.BOM_UTF8 + CAFE.encode(),
        CAFE.encode("cp1252"),
        codecs.BOM_UTF16_LE + CAFE.encode("utf-16-le"),
        codecs.BOM_UTF16_BE + CAFE.encode("utf-16-be"),
        CAFE.replace("\n", "\r\n").encode(),
    ],
    ids=["UTF-8", "UTF-8 with a BOM", "cp1252", "UTF-16 LE", "UTF-16 BE", "CRLF"],
)
def test_the_encodings_read(tmp_path, data: bytes) -> None:
    file = tmp_path / "lineage.txt"
    file.write_bytes(data)

    assert lineage_file(str(tmp_path)) == ("lineage.txt", CAFE)
    assert file.read_bytes() == data


@pytest.mark.parametrize(
    "data",
    [b"deck\x00\x01", codecs.BOM_UTF16_LE + b"a", codecs.BOM_UTF32_LE + "deck".encode("utf-32-le"), b"\x81\x8d"],
    ids=["binary", "cut UTF-16", "UTF-32", "no encoding"],
)
def test_a_file_that_is_no_text_is_said_and_skipped(tmp_path, capsys, data: bytes) -> None:
    (tmp_path / "lineage.txt").write_bytes(data)
    (tmp_path / "info.txt").write_text(TEXT)

    assert lineage_file(str(tmp_path)) == ("info.txt", TEXT)
    assert "Could not read lineage.txt" in capsys.readouterr().out


def test_a_file_that_cannot_be_read_is_said_and_skipped(tmp_path, capsys) -> None:
    file = tmp_path / "lineage.txt"
    file.write_text(TEXT)
    file.chmod(0)
    if os.access(file, os.R_OK):
        pytest.skip("running as a user that reads any file")

    assert lineage_file(str(tmp_path)) is None
    assert "Could not read lineage.txt" in capsys.readouterr().out


# The question


class _User(interaction.TerminalInteraction):
    """Answers yes to the notes question, `edited` to the editor, and `as_it_is` to using the file unchanged."""

    def __init__(self, edited: str | None, as_it_is: bool | None = None) -> None:
        self.edited, self.as_it_is = edited, as_it_is
        self.asked: list[tuple[str, bool | None]] = []
        self.opened: list[str] = []

    async def confirm(self, text: str, *, default: bool | None = False, **_kwargs: Any) -> bool:
        self.asked.append((text, default))
        if "as it is?" not in text:
            return True
        assert self.as_it_is is not None, text
        return self.as_it_is

    async def edit(self, text: str, **_kwargs: Any) -> str | None:
        self.opened.append(text)
        return self.edited


def _asked(user: _User, source: str, album: Path) -> str | None:
    async def ask() -> str | None:
        with interaction.using(user):
            return await ask_torrent_notes(source, str(album))

    return anyio.run(ask)


@pytest.mark.parametrize(
    ("file", "edited", "as_it_is", "notes"),
    [
        (TEXT, "typed", None, "typed"),
        (TEXT, None, True, TEXT),
        (TEXT, None, False, None),
        (TEXT, "  \n", None, None),
        (None, "typed", None, "typed"),
        (None, None, None, None),
    ],
    ids=["edited", "used as it is", "not used", "emptied", "typed", "left empty"],
)
def test_the_lineage_the_editor_gives(tmp_path, capsys, file, edited, as_it_is, notes) -> None:
    if file is not None:
        (tmp_path / "Lineage.txt").write_text(file)
    user = _User(edited, as_it_is)

    given = _asked(user, "Vinyl", tmp_path)

    assert given == notes
    assert user.opened == [file or ""]
    assert ("Lineage.txt" in capsys.readouterr().out) is (file is not None)
    assert "lineage" in user.asked[0][0]
    assert user.asked[0][1] is False
    assert user.asked[1:] == ([] if as_it_is is None else [("Use the text of Lineage.txt as it is?", True)])


@pytest.mark.parametrize("source", ["Vinyl", "Cassette", "WEB", "CD", "Soundboard"])
def test_only_an_analog_rip_is_asked_for_its_lineage(tmp_path, source: str) -> None:
    (tmp_path / "Lineage.txt").write_text(TEXT)
    user = _User("typed")

    _asked(user, source, tmp_path)

    analog = source in ("Vinyl", "Cassette")
    assert user.opened == [TEXT if analog else ""]
    assert (user.asked[0][0] == "Would you like to add notes to the torrent description?") is not analog


# The rule


@pytest.mark.parametrize("media", ["Vinyl", "Cassette", "WEB", "Soundboard"])
@pytest.mark.parametrize("own_source", [True, False], ids=["own FLAC", "cites a torrent"])
@pytest.mark.parametrize("notes", [None, TEXT], ids=["no lineage", "lineage"])
@pytest.mark.parametrize(
    ("site", "rules", "rule"),
    [("OPS", OpsApi.TAG_RULES, True), ("RED", RedApi.TAG_RULES, False), ("DIC", DICApi.TAG_RULES, None)],
    ids=["OPS", "RED", "DIC"],
)
def test_what_a_tracker_makes_of_a_rip_with_no_lineage(site, rules, rule, notes, own_source, media) -> None:
    verdict = without_lineage(site, rules, media, own_source=own_source, notes=notes)

    held_to_it = own_source and notes is None and media in ("Vinyl", "Cassette")
    assert (verdict and verdict.refused) is (rule if held_to_it else None)
    assert verdict is None or (site in verdict.reason and "lineage" in verdict.reason)


def test_a_tracker_with_no_known_rule_says_nothing() -> None:
    assert without_lineage("NEW", TagRules(), "Vinyl", own_source=True, notes=None) is None


VINYL = {"source": "Vinyl", "format": "FLAC", "encoding": "24bit Lossless"}
TRACKS = {"01.flac": {"sample rate": 192000}}


def test_a_refused_conversion_is_offered_nowhere_and_every_place_gives_the_reason(capsys) -> None:
    refused = {"rules": OpsApi.TAG_RULES, "no_lossless": "no lineage."}
    options = get_downconversion_options(VINYL, TRACKS, **refused)

    assert [option["name"] for option in options] == ["MP3 320", "MP3 V0"]
    assert _unavailable_reason("16bit", VINYL, TRACKS, **refused) == "no lineage."
    # One the release could not give anyway keeps its own reason.
    at_96 = {"01.flac": {"sample rate": 96000}}
    assert "sample rate is 96 kHz" in _unavailable_reason("24bit", VINYL, at_96, **refused)

    listed: list[list[str]] = []

    class Picker(interaction.TerminalInteraction):
        async def prompt(self, text: str, *, options: Any = None, **_kwargs: Any) -> str:
            listed.append([option.label for option in options.items])
            return "0"

    async def pick() -> None:
        with interaction.using(Picker()):
            await prompt_downconversion_choice(VINYL, TRACKS, **refused)
            await choose_conversions(VINYL, TRACKS, options, ask_first=False, **refused)

    anyio.run(pick)
    assert listed == [["MP3 320", "MP3 V0", "All formats", "None"]] * 2

    # A held one that is not offered is no dupe risk.
    held = {"16bit 48.0 kHz"}
    made = anyio.run(lambda: choose_conversions(VINYL, TRACKS, options, held, ("16bit", "320"), **refused))
    assert [task["name"] for task in made] == ["MP3 320"]
    assert "DUPE RISK" not in capsys.readouterr().out

    none = anyio.run(lambda: choose_conversions(VINYL, TRACKS, options, conversions=("16bit",), **refused))
    assert none == []
    assert "16bit: no lineage." in capsys.readouterr().out
    none = anyio.run(lambda: choose_conversions(VINYL, TRACKS, options, held, ("16bit",), **refused))
    assert none == []
    assert "16bit: this edition already has it." in capsys.readouterr().out
