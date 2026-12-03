"""Where `salmon up` runs the user's scripts (#1225, ADR 0010), and what it does when one fails or goes too far.

The runs go against the local fake tracker and image host of helpers.uploader_dry_run, with real scripts. How a script
is run is in test_uploader_user_scripts.py.
"""

from pathlib import Path
from typing import Any

import pytest
from helpers.uploader_dry_run import RENAMED, Run, _album, _returning_async, _run_up, _snapshot
from helpers.user_scripts import Script, configure
from test_uploader_dry_run import (
    dirs,  # noqa: F401 (a fixture)
    image_uploads,  # noqa: F401 (a fixture)
)
from torf import Torrent

# Covers and spectrals go to the fake image host.
pytestmark = pytest.mark.usefixtures("image_uploads")

ADD_A_FILE = "(folder / 'mine.txt').write_text('mine')\n"


def _torrents(run: Run) -> list[tuple[str, list[str]]]:
    """Each torrent uploaded, in order: its folder, and the files in it."""
    torrents = []
    for sent in run.tracker.sent:
        content = dict(sent.fields).get("file_input")
        if content is not None:
            torrent = Torrent.read_stream(content[1])
            torrents.append((str(torrent.name), sorted("/".join(file.parts[1:]) for file in torrent.files)))
    return torrents


def _posts(run: Run) -> list[str]:
    return [sent.path for sent in run.tracker.not_gets()]


# pre_upload


def test_pre_upload_runs_once_before_the_files_are_read_and_its_changes_go_up(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_upload=script.command)
    read: list[bool] = []

    def gather_audio_info(path: str) -> dict[str, Any]:
        read.append(Path(path, "mine.txt").exists())
        return {}

    run = _run_up(monkeypatch, album, torrents, gather_audio_info=gather_audio_info)

    assert run.result.exit_code == 0, run.result.output
    assert [ran["argv"][-1] for ran in script.runs] == [str(album)]
    assert script.runs[0]["files"] == ["01 - one.flac", "02 - two.flac", "cover.jpg"]
    assert script.runs[0]["env"]["SALMON_SOURCE"] == "WEB"
    assert read and all(read)
    uploaded = _torrents(run)
    assert [name for name, _files in uploaded].count(RENAMED) == 2  # RED's and OPS's
    assert all("mine.txt" in files for name, files in uploaded if name == RENAMED)


def test_a_failed_pre_upload_sends_nothing(monkeypatch, dirs, image_uploads) -> None:  # noqa: F811
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", "sys.exit(1)")
    configure(monkeypatch, pre_upload=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents)

    assert "pre_upload failed: it exited with code 1." in str(run.result.exception)
    assert run.tracker.sent == []
    assert image_uploads == []


def test_pre_upload_works_on_the_copy_of_a_library_album(monkeypatch, dirs) -> None:
    library, downloads, torrents = dirs
    album = _album(library / "Artist" / "Album")
    before = _snapshot(album)
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_upload=script.command)

    run = _run_up(monkeypatch, album, torrents)

    assert run.result.exit_code == 0, run.result.output
    assert _snapshot(album) == before
    (ran,) = script.runs
    assert Path(ran["argv"][-1]).is_relative_to(downloads)
    assert "mine.txt" in dict(_torrents(run))[RENAMED]


@pytest.mark.parametrize("stage", ["pre_upload", "pre_torrent"])
def test_a_missing_program_stops_the_run_before_it_asks_or_sends_anything(monkeypatch, dirs, stage: str) -> None:
    _library, downloads, torrents = dirs
    configure(monkeypatch, **{stage: [str(downloads / "missing.py")]})
    asked: list[Any] = []

    async def confirm_group_upload(*args: Any) -> None:
        asked.append(args)

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=("-g", "55"),
        confirm_group_upload=confirm_group_upload,
    )

    assert f"upload.scripts.{stage}" in str(run.result.exception)
    assert run.tracker.sent == asked == []


def test_a_scene_release_runs_no_script_and_needs_no_program(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py")
    configure(monkeypatch, pre_upload=script.command, pre_torrent=[str(downloads / "missing.py")])
    metadata = {"scene": True}

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=("--scene",),
        review_metadata_with_ai=_scene_review(metadata),
    )

    assert run.result.exit_code == 0, run.result.output
    assert script.runs == []
    assert "Not running pre_upload: this is a scene release" in run.result.output


def _scene_review(changes: dict[str, Any]):
    async def review(metadata: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        metadata.update(changes)
        return metadata

    return review
