"""Where salmon up and salmon tag offer every file's tags for a last edit (#1259): after the tag check, before the
renames, the tag rules and the upload question."""

import copy
import re
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import asyncclick as click
import pytest
from helpers.album_files import write_flac
from helpers.library_dirs import _run_tag
from helpers.tagger_tag_review import Recorder
from helpers.uploader_dry_run import METADATA, _returning, _returning_async

from salmon import cfg, interaction
from salmon.tagger.tag_review import offer_tag_edit
from salmon.tagger.tags import gather_tags
from salmon.uploader import metadata_review


@pytest.fixture(autouse=True)
def _dirs(monkeypatch, tmp_path) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(downloads))
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])


def _album(folder: Path) -> Path:
    for number, title in [(1, "One"), (2, "Two")]:
        write_flac(folder / f"0{number}.flac", TITLE=title, TRACKNUMBER=str(number), ALBUM="Album", ARTIST="Artist")
    return folder


def _recording(calls: list[str], name: str, result: Any = None):
    async def record(*_args: Any, **_kwargs: Any) -> Any:
        calls.append(name)
        return result

    return record


def _review(
    monkeypatch, folder: Path, metadata: dict[str, Any], calls: list[str], asks: Recorder | None = None, **fakes: Any
) -> None:
    """Run the metadata step of salmon up on `folder` once, recording the steps around the tag edit.

    `asks` answers its questions; without it, a test patches interaction.confirm for the upload question.
    """
    monkeypatch.setattr(cfg.upload, "yes_all", False)
    steps = {
        "review_metadata_with_ai": _returning_async(metadata),
        "tag_files": _returning_async({}),
        "check_tags": _recording(calls, "check_tags", {}),
        "offer_tag_edit": _recording(calls, "offer_tag_edit", None),
        "rename_folder": _recording(calls, "rename_folder", str(folder)),
        "rename_files": _recording(calls, "rename_files"),
        "check_folder_structure": _recording(calls, "check_folder_structure"),
        "gather_audio_info": _returning({}),
        **fakes,
    }
    for name, fake in steps.items():
        monkeypatch.setattr(metadata_review, name, fake)

    def process_tag_issues(*_args: Any, **_kwargs: Any) -> list[str]:
        calls.append("process_tag_issues")
        return []

    monkeypatch.setattr(metadata_review, "process_tag_issues", process_tag_issues)
    review = partial(
        metadata_review.edit_metadata,
        str(folder),
        {},
        metadata,
        None,
        "WEB",
        {},
        recompress=False,
        auto_rename=True,
        spectral_ids=None,
        skip_integrity_check=True,
    )

    async def run() -> None:
        with interaction.using(asks) if asks is not None else nullcontext():
            await review()

    anyio.run(run)


def _metadata(**changes: Any) -> dict[str, Any]:
    return {**copy.deepcopy(METADATA), "upc": None, **changes}


def _upload_question(calls: list[str]):
    async def confirm(text: str, **_kwargs: Any) -> bool:
        assert "upload the torrent" in text
        calls.append("upload question")
        return True

    return confirm


def test_up_offers_it_after_the_tag_check_and_before_the_rules_renames_and_upload_question(
    monkeypatch, tmp_path
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(interaction, "confirm", _upload_question(calls))

    _review(monkeypatch, _album(tmp_path), _metadata(), calls)

    assert calls == [
        "check_tags",
        "offer_tag_edit",
        "process_tag_issues",
        "rename_folder",
        "rename_files",
        "check_folder_structure",
        "upload question",
    ]


def test_up_never_offers_it_for_a_scene_release(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    monkeypatch.setattr(interaction, "confirm", _upload_question(calls))

    _review(monkeypatch, _album(tmp_path), _metadata(scene=True), calls)

    assert "check_tags" in calls and "offer_tag_edit" not in calls


def test_up_renames_from_the_edited_tags(monkeypatch, tmp_path) -> None:
    """The real step, its edit written: rename_files gets the files' new tags."""
    monkeypatch.setattr(cfg.upload, "edit_file_tags", "always")
    renamed_from: list[dict[str, Any]] = []

    async def rename_files(_path: str, tags: dict[str, Any], *_args: Any, **_kwargs: Any) -> None:
        renamed_from.append(tags)

    # Yes to the write, then the upload question's default.
    asks = Recorder(answers=[lambda text: text.replace("TITLE=One", "TITLE=Edited")], yes=[True], defaults=True)

    _review(
        monkeypatch,
        _album(tmp_path),
        _metadata(),
        [],
        asks,
        offer_tag_edit=offer_tag_edit,
        rename_files=rename_files,
        gather_tags=gather_tags,
    )

    [tags] = renamed_from
    assert tags["01.flac"].title == "Edited"
    assert "upload the torrent" in click.unstyle(asks.confirms[-1].text)


def test_up_names_a_file_whose_artist_was_edited_by_its_new_artist(monkeypatch, tmp_path) -> None:
    """The retag's track would make a file's {artist} the various artists word: an edited ARTIST wins over it."""
    monkeypatch.setattr(cfg.upload, "edit_file_tags", "always")
    tracks = {"01.flac": {"artists": [("A", "main")]}, "02.flac": {"artists": [("B", "main")]}}
    renamed_with: list[Any] = []

    async def rename_files(*_args: Any, tracks_by_file: Any = None, **_kwargs: Any) -> None:
        renamed_with.append(tracks_by_file)

    asks = Recorder(
        answers=[
            lambda text: (
                text.replace("ARTIST=Artist\n", "")
                .replace("[01.flac]\n", "[01.flac]\nARTIST=Solo\n")
                .replace("[02.flac]\n", "[02.flac]\nARTIST=Artist\n")
            )
        ],
        yes=[True],
        defaults=True,
    )

    _review(
        monkeypatch,
        _album(tmp_path),
        _metadata(),
        [],
        asks,
        offer_tag_edit=offer_tag_edit,
        tag_files=_returning_async(tracks),
        rename_files=rename_files,
        gather_tags=gather_tags,
    )

    assert asks.edits, "the step was not offered"
    assert renamed_with == [{"02.flac": tracks["02.flac"]}]


def test_tag_offers_it_after_the_tag_check_and_the_rename_follows_an_edited_title(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cfg.upload, "edit_file_tags", "always")
    renamed_from: list[dict[str, Any]] = []
    checked: list[str] = []

    async def rename_files(_path: str, tags: dict[str, Any], *_args: Any, **_kwargs: Any) -> None:
        renamed_from.append(tags)

    async def check_tags(_path: str) -> dict[str, Any]:
        checked.append("check_tags")
        return {}

    def edit(text: str) -> str:
        # The tag check ran before the editor opened.
        assert checked == ["check_tags"]
        return text.replace("TITLE=One", "TITLE=Edited")

    asks = Recorder(answers=[edit], yes=[True], defaults=True)

    result = _run_tag(
        monkeypatch,
        _album(tmp_path / "album"),
        asks=asks,
        check_tags=check_tags,
        gather_tags=gather_tags,
        rename_files=rename_files,
    )

    assert result.exit_code == 0, result.output
    [tags] = renamed_from
    assert tags["01.flac"].title == "Edited"


@pytest.mark.parametrize("command", ["up", "tag"])
def test_the_upload_form_warning_is_given_in_up_only(monkeypatch, tmp_path, capsys, command: str) -> None:
    monkeypatch.setattr(cfg.upload, "edit_file_tags", "always")
    folder = _album(tmp_path / "album")
    # The fake retag of salmon tag writes "album" in lower case.
    asks = Recorder(
        answers=[lambda text: re.sub(r"(?mi)^album=Album$", "ALBUM=Album Live", text)], yes=[True], defaults=True
    )

    if command == "up":
        _review(monkeypatch, folder, _metadata(), [], asks, offer_tag_edit=offer_tag_edit)
        output = capsys.readouterr().out
    else:
        result = _run_tag(monkeypatch, folder, asks=asks)
        assert result.exit_code == 0, result.output
        output = result.output

    assert "Wrote the tags of 2 files." in output
    assert ("ALBUM is now 'Album Live' in 2 files" in output) is (command == "up")
