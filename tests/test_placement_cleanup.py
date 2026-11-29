"""A placement that is stopped while it cleans up names what it leaves behind, as the names are hidden (#1056)."""

import os
import shutil
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers.album_files import album
from helpers.tracker_dirs import tracker_dirs

from salmon import placement
from salmon.placement import PlacedFolders


@pytest.fixture
def dirs(monkeypatch, tmp_path) -> SimpleNamespace:
    found = tracker_dirs(monkeypatch, tmp_path)
    found.album = album(found.downloads / "Album")
    return found


def _interrupted(prefix: str) -> Callable[..., None]:
    rmtree = shutil.rmtree

    def remove(path: str, *args: Any, **kwargs: Any) -> None:
        if prefix in os.path.basename(path):
            raise KeyboardInterrupt
        rmtree(path, *args, **kwargs)

    return remove


def test_an_interrupted_cleanup_names_what_is_left(monkeypatch, dirs, capsys) -> None:
    monkeypatch.setattr(shutil, "rmtree", _interrupted(placement.BUILDING_PREFIX))

    with pytest.raises(KeyboardInterrupt):
        anyio.run(PlacedFolders().place, str(dirs.album), "RED")

    [left] = dirs.red.glob(f"{placement.BUILDING_PREFIX}*")
    assert str(left) in capsys.readouterr().out
