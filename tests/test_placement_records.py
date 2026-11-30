"""Whatever stops a placement, no folder is left with another's conversion record (#1056).

A FLAC with a transcode's record is uploaded with a false description, so each way of stopping has a case.
"""

import errno
import json
import os
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers.album_files import album
from helpers.tracker_dirs import answer, contents, tracker_dirs

from salmon import placement
from salmon.converter import conversions
from salmon.converter.conversions import record_conversion
from salmon.placement import PlacedFolders, PlacementError

RECORDS = ["none", "source", "old", "both"]


def _world(monkeypatch, root: Path, records: str) -> SimpleNamespace:
    """An album to place, with the records named; "old" is a stale one at the destination's name, with no folder."""
    found = tracker_dirs(monkeypatch, root)
    found.album = album(found.downloads / "Album")
    found.dest = found.red / "Album"
    found.new = contents(found.album)
    found.red.mkdir(parents=True)
    if records in ("source", "both"):
        record_conversion(str(found.album), source="/new", kind="transcode", bitrate="V0")
    if records in ("old", "both"):
        record_conversion(str(found.dest), source="/old", kind="transcode", bitrate="320")
    found.new_source = "/new" if records in ("source", "both") else None
    found.old_source = "/old" if records in ("old", "both") else None
    answer(monkeypatch, True)
    return found


def _place(world: SimpleNamespace) -> None:
    anyio.run(PlacedFolders().place, str(world.album), "RED")


def _recorded(dest: Path) -> str | None:
    """The source in the record at dest's name, whether or not a folder is there."""
    try:
        return json.loads((dest.parent / ".salmon-conversions" / f"{dest.name}.json").read_text())["source"]
    except FileNotFoundError:
        return None


def _stopping_at(real: Callable[..., Any], failing: int, calls: list[int], how: str) -> Callable[..., Any]:
    """`real`, whose call number `failing` fails, or is interrupted as it returns."""

    def call(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) != failing:
            return real(*args, **kwargs)
        if how == "error":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        real(*args, **kwargs)
        raise KeyboardInterrupt

    return call


@pytest.mark.parametrize("records", RECORDS)
@pytest.mark.parametrize("how", ["error", "Ctrl-C"])
@pytest.mark.parametrize("call", ["rename", "replace", "remove", "lstat"], ids=lambda call: f"os.{call}")
def test_whichever_call_stops_it_the_folder_has_its_own_record(
    monkeypatch, tmp_path, call: str, how: str, records: str
) -> None:
    real = getattr(os, call)
    failing = 0
    while True:  # Each of this call that a placement makes stops a run of its own
        failing += 1
        root = tmp_path / str(failing)
        root.mkdir()
        world = _world(monkeypatch, root, records)
        calls: list[int] = []

        with monkeypatch.context() as faulty:
            faulty.setattr(os, call, _stopping_at(real, failing, calls, how))
            with suppress(PlacementError, OSError, KeyboardInterrupt):
                _place(world)

        if world.dest.exists():
            assert contents(world.dest) == world.new, f"call {failing}"
            assert _recorded(world.dest) in (None, world.new_source), f"call {failing}"
        else:  # A stale record with no folder may stay: the next placement there clears it
            assert _recorded(world.dest) in (None, world.old_source), f"call {failing}"
        if len(calls) < failing:
            return


@pytest.mark.parametrize("records", RECORDS)
@pytest.mark.parametrize("killed", ["stale record cleared", "moved in", "record written"])
def test_a_kill_leaves_no_folder_with_anothers_record(monkeypatch, tmp_path, killed: str, records: str) -> None:
    world = _world(monkeypatch, tmp_path, records)
    rename, clear_stale, copy_record = os.rename, conversions.PlacedRecord.clear_stale, conversions.copy_record

    def killed_after_clearing(record: conversions.PlacedRecord) -> None:
        clear_stale(record)
        if killed == "stale record cleared":
            raise KeyboardInterrupt

    def killed_after_rename(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        rename(src, dst, *args, **kwargs)
        if killed == "moved in" and placement.BUILDING_PREFIX in str(src):
            raise KeyboardInterrupt

    def killed_after_record(src: str, dst: str) -> None:
        copy_record(src, dst)
        if killed == "record written":
            raise KeyboardInterrupt

    monkeypatch.setattr(conversions.PlacedRecord, "clear_stale", killed_after_clearing)
    monkeypatch.setattr(os, "rename", killed_after_rename)
    monkeypatch.setattr(conversions, "copy_record", killed_after_record)
    monkeypatch.setattr(placement, "_undo", lambda *_args: None)  # A kill runs none of it

    with suppress(KeyboardInterrupt):
        _place(world)

    if world.dest.exists():
        assert contents(world.dest) == world.new
        assert _recorded(world.dest) in (None, world.new_source)
    else:
        assert _recorded(world.dest) is None


def test_an_undo_that_cannot_finish_leaves_no_false_record(monkeypatch, tmp_path) -> None:
    world = _world(monkeypatch, tmp_path, "source")
    rename, replace = os.rename, os.replace
    sidecar = str(world.red / ".salmon-conversions" / "Album.json")

    def interrupted_at_the_record(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        replace(src, dst, *args, **kwargs)
        if str(dst) == sidecar:
            raise KeyboardInterrupt

    def cannot_undo(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        if str(src) == str(world.dest) and placement.BUILDING_PREFIX in str(dst):
            raise OSError(errno.EIO, "I/O error")
        rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", interrupted_at_the_record)
    monkeypatch.setattr(os, "rename", cannot_undo)
    with pytest.raises(KeyboardInterrupt):
        _place(world)

    assert contents(world.dest) == world.new
    assert _recorded(world.dest) in (None, "/new")


def test_a_placement_done_leaves_only_its_own_record(monkeypatch, tmp_path) -> None:
    world = _world(monkeypatch, tmp_path, "both")

    _place(world)

    assert [file.name for file in (world.red / ".salmon-conversions").iterdir()] == ["Album.json"]
    assert _recorded(world.dest) == "/new"


@pytest.mark.parametrize("stopped", [False, True], ids=["placed", "undone"])
def test_a_record_folder_both_directories_share_keeps_the_albums_record(monkeypatch, tmp_path, stopped: bool) -> None:
    world = _world(monkeypatch, tmp_path, "source")
    (world.red / ".salmon-conversions").symlink_to(world.album.parent / ".salmon-conversions")
    if stopped:
        rename = os.rename

        def fail_as_it_moves_in(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
            rename(src, dst, *args, **kwargs)
            if placement.BUILDING_PREFIX in str(src):
                raise KeyboardInterrupt

        monkeypatch.setattr(os, "rename", fail_as_it_moves_in)

    with suppress(KeyboardInterrupt):
        _place(world)

    assert _recorded(world.album) == "/new"  # Clearing the destination's stale one would remove this one
