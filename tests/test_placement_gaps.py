"""Guards of placement and its claim that no other test saw switched off (#1056). They guard deletion of users' data."""

import errno
import os
import stat
from functools import partial
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers.album_files import album
from helpers.tracker_dirs import answer, contents, tracker_dirs
from helpers.uploader_dry_run import METADATA, _returning

import salmon.tagger.foldername
from salmon import placement
from salmon.converter import conversions
from salmon.converter.conversions import conversion_of, record_conversion
from salmon.placement import PlacedFolders, PlacementError
from salmon.tagger.foldername import rename_folder


@pytest.fixture
def dirs(monkeypatch, tmp_path) -> SimpleNamespace:
    found = tracker_dirs(monkeypatch, tmp_path)
    found.album = album(found.downloads / "Album")
    found.dest = found.red / "Album"
    return found


def test_an_undo_moves_out_only_the_folder_it_put_there(monkeypatch, dirs) -> None:
    third: dict[str, str] = {}

    def another_takes_the_name(*_args: Any) -> None:
        dirs.dest.rename(dirs.red / "moved away")
        third.update(contents(album(dirs.dest, tags={"album": "a third"})))
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(conversions, "copy_record", another_takes_the_name)

    with pytest.raises(PlacementError):
        anyio.run(PlacedFolders().place, str(dirs.album), "RED")

    assert contents(dirs.dest) == third  # Moved to the build folder, it would have been deleted with it


def test_a_move_that_fails_gives_the_folder_its_mode_back(monkeypatch, dirs) -> None:
    dirs.album.chmod(0o555)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(os, "rename", fail)
    try:
        with pytest.raises(OSError):
            placement._move(str(dirs.album), str(dirs.root / "to"))
        assert stat.S_IMODE(dirs.album.stat().st_mode) == 0o555
    finally:
        dirs.album.chmod(0o755)


def test_a_rename_into_the_folder_itself_carries_its_record(monkeypatch, dirs) -> None:
    folder = album(dirs.red / "New")
    given = dirs.root / "in" / "Given"  # Another path to the same folder
    given.parent.mkdir()
    given.symlink_to(folder, target_is_directory=True)
    record_conversion(str(given), source="/the/album", kind="transcode", bitrate="V0")
    monkeypatch.setattr(salmon.tagger.foldername, "generate_folder_name", _returning("New"))
    answer(monkeypatch)

    anyio.run(partial(rename_folder, str(given), dict(METADATA), True, parent=str(dirs.red)))

    assert (conversion_of(str(folder)) or {}).get("source") == "/the/album"
