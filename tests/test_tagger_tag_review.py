"""The step that offers every file's tags for one last edit before the torrent (#1259)."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import asyncclick as click
import msgspec
import pytest
from helpers.album_files import write_flac, write_mp3
from helpers.dsd import write_dsf
from helpers.tagger_multi_value_tags import _write_m4a
from helpers.tagger_tag_review import Recorder
from mutagen import id3
from mutagen.flac import FLAC
from mutagen.mp3 import MP3

from salmon import cfg, interaction
from salmon.config.validations import Upload
from salmon.errors import UploadError
from salmon.tagger import tag_review
from salmon.tagger.tag_review import offer_tag_edit


@pytest.fixture(autouse=True)
def _config(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "yes_all", False)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])


def _mode(monkeypatch, mode: str) -> None:
    monkeypatch.setattr(cfg.upload, "edit_file_tags", mode)


def _run(folder: Path, asks: Recorder, metadata: dict[str, Any] | None = None) -> bool:
    """Whether the step wrote anything."""

    async def run() -> bool:
        with interaction.using(asks):
            return await offer_tag_edit(str(folder), metadata=metadata) is not None

    return anyio.run(run)


def _flac_album(folder: Path) -> Path:
    for number, title, lyrics in [(1, "One", "la\nla"), (2, "Two", "lo"), (3, "Three", None)]:
        path = write_flac(
            folder / f"0{number}.flac",
            TITLE=title,
            TRACKNUMBER=str(number),
            ALBUM="Night Ferry",
            ARTIST="Harbour",
            COMMENT="From the store",
        )
        if lyrics:
            tagged = FLAC(path)
            tagged["LYRICS"] = lyrics
            tagged.save()
    return folder


def _mp3_album(folder: Path, v2_version: int = 4) -> Path:
    for number, title in enumerate(["One", "Two"], start=1):
        write_mp3(
            folder / f"0{number}.mp3",
            id3.TIT2(encoding=3, text=[title]),
            id3.TPE1(encoding=1, text=["Harbour"]),
            id3.TALB(encoding=0, text=["Night Ferry"]),
            id3.TRCK(encoding=3, text=[str(number)]),
            id3.TDRC(encoding=3, text=["2021"]),
            id3.TXXX(encoding=3, desc="MOOD", text=["calm"]),
            id3.APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=b"j" * 2000),
            v2_version=v2_version,
        )
    return folder


def _album_of(kind: str, folder: Path) -> Path:
    if kind == "flac":
        return _flac_album(folder)
    if kind == "flac with Title and TITLE":
        _flac_album(folder)
        tagged = FLAC(folder / "01.flac")
        del tagged["TITLE"]
        tagged["Title"] = "One"
        tagged.save()
        return folder
    if kind.startswith("mp3"):
        return _mp3_album(folder, v2_version=3 if "2.3" in kind else 4)
    write_dsf(folder / "01.dsf", tags={"TIT2": "One", "TPE1": "Harbour", "TALB": "Night Ferry", "TRCK": "1"})
    write_dsf(folder / "02.dsf", tags={"TIT2": "Two", "TPE1": "Harbour", "TALB": "Night Ferry", "TRCK": "2"})
    return folder


def _files(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in sorted(folder.iterdir())}


# --- When it runs -------------------------------------------------------------------------------------------------


def test_the_shipped_config_never_offers_the_step(tmp_path) -> None:
    asks = Recorder()
    assert cfg.upload.edit_file_tags == "never"
    assert _run(_flac_album(tmp_path), asks) is False
    assert asks.edits == [] and asks.confirms == []


def test_the_config_refuses_another_value() -> None:
    assert msgspec.convert({"edit_file_tags": "ask"}, Upload).edit_file_tags == "ask"
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({"edit_file_tags": "sometimes"}, Upload)


@pytest.mark.parametrize("yes", [True, False])
def test_ask_asks_once_naming_the_other_tags_and_opens_only_on_yes(monkeypatch, tmp_path, yes: bool) -> None:
    _mode(monkeypatch, "ask")
    asks = Recorder(answers=[None], yes=[yes])

    _run(_flac_album(tmp_path), asks)

    [asked] = asks.confirms
    assert "Edit every file's tags? 3 files." in asked.text
    assert "Not written by salmon: LYRICS (2 files)." in asked.text
    assert asked.default is False and asked.labels == ("Edit the tags", "Leave them")
    assert len(asks.edits) == (1 if yes else 0)


def test_always_opens_without_asking_with_the_sheet_of_the_text(monkeypatch, tmp_path) -> None:
    _mode(monkeypatch, "always")
    asks = Recorder(answers=[None])

    _run(_flac_album(tmp_path), asks)

    assert asks.confirms == []
    [edit] = asks.edits
    assert edit.sheet is not None and edit.sheet.text() == edit.text
    assert edit.sheet.common == "all files" and edit.sheet.keys_ignore_case is True
    assert "[all files]\nTITLE" not in edit.text and "ALBUM=Night Ferry" in edit.text


@pytest.mark.parametrize("mode", ["ask", "always"])
@pytest.mark.parametrize("how", ["assuming_defaults", "yes_all"])
def test_nothing_is_asked_or_opened_when_the_run_takes_defaults(monkeypatch, tmp_path, mode: str, how: str) -> None:
    _mode(monkeypatch, mode)
    asks = Recorder()
    folder = _flac_album(tmp_path)
    if how == "yes_all":
        monkeypatch.setattr(cfg.upload, "yes_all", True)

    async def run() -> bool:
        with interaction.using(asks), interaction.assuming_defaults(how == "assuming_defaults"):
            return await offer_tag_edit(str(folder)) is not None

    assert anyio.run(run) is False
    assert asks.edits == [] and asks.confirms == []


# --- What a save does ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["flac", "flac with Title and TITLE", "mp3 v2.3", "mp3 v2.4", "dsf"])
@pytest.mark.parametrize(
    "save",
    [lambda text: text, lambda text: text.replace("\n", "\r\n"), lambda text: "\ufeff" + text],
    ids=["as is", "with CRLF", "with a BOM"],
)
def test_an_unchanged_save_rewrites_no_file(
    monkeypatch, tmp_path, capsys, kind: str, save: Callable[[str], str]
) -> None:
    _mode(monkeypatch, "always")
    folder = _album_of(kind, tmp_path)
    before = _files(folder)
    asks = Recorder(answers=[save])

    assert _run(folder, asks) is False

    assert _files(folder) == before
    assert asks.confirms == []
    assert "No tag changed." in capsys.readouterr().out


def test_leaving_without_saving_changes_nothing(monkeypatch, tmp_path, capsys) -> None:
    _mode(monkeypatch, "always")
    folder = _flac_album(tmp_path)
    before = _files(folder)

    assert _run(folder, Recorder(answers=[None])) is False
    assert _files(folder) == before
    assert "Tags left as they were." in capsys.readouterr().out


def test_a_refused_save_reopens_with_the_error_on_its_line_and_quitting_keeps_the_files(monkeypatch, tmp_path) -> None:
    _mode(monkeypatch, "always")
    folder = _flac_album(tmp_path)
    before = _files(folder)
    asks = Recorder(answers=[lambda text: text.replace("TITLE=One", "TITEL One"), None])

    assert _run(folder, asks) is False

    second = asks.edits[1].text
    found = re.match(r"# Error: line (\d+), in \[01\.flac\]: no = in 'TITEL One'\n", second)
    assert found is not None
    assert second.split("\n")[int(found[1]) - 1] == "TITEL One"
    # The text does not read as a sheet: the web shows it in its text box.
    assert asks.edits[1].sheet is None
    assert asks.confirms == [] and _files(folder) == before


def test_a_refused_check_comes_back_as_cards_with_the_error_first(monkeypatch, tmp_path) -> None:
    _mode(monkeypatch, "always")
    asks = Recorder(answers=[lambda text: text.replace("TITLE=Two\n", ""), None])

    _run(_flac_album(tmp_path), asks)

    sheet = asks.edits[1].sheet
    # What the text doesn't say is kept from the album's sheet: the web's cards compare FLAC keys ignoring case.
    assert sheet is not None and sheet.common == "all files" and sheet.keys_ignore_case is True
    assert sheet.notes[0].startswith("Error: line ") and "TITLE can't be removed" in sheet.notes[0]
    assert sheet.text() == asks.edits[1].text


def _edited(text: str) -> str:
    text = text.replace("COMMENT=From the store\n", "").replace("TITLE=Two", "TITLE=Deux")
    return text.replace("[03.flac]\n", "[03.flac]\nMOOD=calm\n")


def test_the_summary_asks_and_no_goes_back_to_the_edits(monkeypatch, tmp_path) -> None:
    _mode(monkeypatch, "always")
    folder = _flac_album(tmp_path)
    asks = Recorder(answers=[_edited, lambda text: text], yes=[False, True])

    assert _run(folder, asks) is True

    first, second = asks.confirms
    assert click.unstyle(first.text).endswith(
        "Writing 3 files: COMMENT removed from 3, TITLE changed in 1, MOOD added to 1. Write them?"
    )
    assert first.default is True and first.labels == ("Write them", "Back to the editor")
    assert asks.edits[1].text == _edited(asks.edits[0].text)
    assert second == first
    tags = {name: FLAC(folder / name).tags.as_dict() for name in ("01.flac", "02.flac", "03.flac")}  # type: ignore[union-attr]
    assert all("comment" not in file_tags for file_tags in tags.values())
    assert tags["02.flac"]["title"] == ["Deux"]
    assert tags["03.flac"]["mood"] == ["calm"]
    assert tags["01.flac"]["lyrics"] == ["la\nla"]


def test_back_to_the_editor_drops_the_error_of_an_earlier_refusal(monkeypatch, tmp_path) -> None:
    """The save the summary asks about was accepted: the error line the refusal before it put on top no longer holds."""
    _mode(monkeypatch, "always")
    asks = Recorder(
        answers=[
            lambda text: text.replace("TITLE=Two\n", ""),
            lambda text: text.replace("[02.flac]\n", "[02.flac]\nTITLE=Deux\n"),
            lambda text: text,
        ],
        yes=[False, True],
    )

    assert _run(_flac_album(tmp_path), asks) is True

    # What each edit opened with: the sheet, the refused text with its error on top, then the accepted text again.
    _, refused, back = (edit.text for edit in asks.edits)
    accepted = refused.replace("[02.flac]\n", "[02.flac]\nTITLE=Deux\n")
    assert refused.startswith("# Error: ") and accepted.startswith("# Error: ")
    assert back == accepted.split("\n", 1)[1]
    assert asks.edits[2].sheet is not None and not asks.edits[2].sheet.notes[0].startswith("Error:")


def test_an_edit_reaches_an_mp3_and_only_the_changed_file_is_written(monkeypatch, tmp_path) -> None:
    _mode(monkeypatch, "always")
    folder = _mp3_album(tmp_path)
    before = _files(folder)
    asks = Recorder(answers=[lambda text: text.replace("TIT2=One", "TIT2=Uno")], yes=[True])

    assert _run(folder, asks) is True

    tags = MP3(folder / "01.mp3").tags
    assert tags is not None and tags["TIT2"].text == ["Uno"] and tags["TALB"].encoding == 0
    assert _files(folder)["02.mp3"] == before["02.mp3"]


def test_a_library_folder_is_never_written(monkeypatch, tmp_path, capsys) -> None:
    _mode(monkeypatch, "always")
    folder = _flac_album(tmp_path / "library" / "album")
    monkeypatch.setattr(cfg.directory, "library_dirs", [str(tmp_path / "library")])
    asks = Recorder()

    assert _run(folder, asks) is False
    assert asks.edits == []
    assert "library_dirs" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["m4a", "flac and mp3", "a name with a line break"])
def test_an_album_the_step_does_not_cover_is_skipped_with_a_line(monkeypatch, tmp_path, capsys, kind: str) -> None:
    _mode(monkeypatch, "always")
    if kind == "m4a":
        _write_m4a(tmp_path / "01.m4a", **{"\xa9nam": "One"})
    elif kind == "flac and mp3":
        write_flac(tmp_path / "01.flac", TITLE="One")
        write_mp3(tmp_path / "02.mp3", id3.TIT2(encoding=3, text=["Two"]))
    else:
        write_flac(tmp_path / "01\nOne.flac", TITLE="One")
    asks = Recorder()

    assert _run(tmp_path, asks) is False
    assert asks.edits == []
    assert "Not offering to edit the tags" in capsys.readouterr().out


def test_a_write_that_fails_part_way_stops_the_run(monkeypatch, tmp_path, capsys) -> None:
    _mode(monkeypatch, "always")
    folder = _flac_album(tmp_path)
    written: list[str] = []
    real = tag_review.write_file_tags

    def failing(path: str, *args: Any) -> None:
        if written:
            raise OSError("disk full")
        written.append(path)
        real(path, *args)

    monkeypatch.setattr(tag_review, "write_file_tags", failing)
    asks = Recorder(answers=[_edited], yes=[True])

    with pytest.raises(UploadError, match="disk full"):
        _run(folder, asks)
    out = capsys.readouterr().out
    assert "Already changed: 01.flac." in out and "May be partially changed: 02.flac." in out


def test_the_upload_form_warning_is_printed_when_the_metadata_is_given(monkeypatch, tmp_path, capsys) -> None:
    _mode(monkeypatch, "always")
    folder = _flac_album(tmp_path)
    asks = Recorder(answers=[lambda text: text.replace("ALBUM=Night Ferry", "ALBUM=Night Ferry Live")], yes=[True])

    metadata = {
        "title": "Night Ferry",
        "edition_title": None,
        "genres": [],
        "group_year": None,
        "label": None,
        "catno": None,
        "artists": [("Harbour", "main")],
        "upc": None,
        "comment": None,
    }

    assert _run(folder, asks, metadata) is True

    assert "ALBUM is now 'Night Ferry Live' in 3 files; the upload's title is still 'Night Ferry'" in (
        capsys.readouterr().out
    )
