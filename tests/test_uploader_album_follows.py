"""salmon up with per-tracker directories (#1056): an album the first tracker refuses follows the upload into the next
tracker's folder, by a rename on one filesystem, and stays where it is otherwise."""

import errno
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from helpers.checks_do_not_upload import write_lists
from helpers.tracker_dirs import contents, inodes
from helpers.uploader_dry_run import RENAMED, _album
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see images)
)
from test_uploader_tracker_dirs import (
    _RefusingRed,
    _up,
    dirs,  # noqa: F401 (a fixture)
    images,  # noqa: F401 (a fixture)
    seen,  # noqa: F401 (a fixture)
)

from salmon import cfg
from salmon.trackers.ops import OpsApi
from salmon.uploader.spectrals import SpectralUploads, create_specs_folder, get_spectrals_path

# Covers and spectrals go to the fake image host.
pytestmark = pytest.mark.usefixtures("images")

ARTIST = "[[entry]]\nartist = 'Artist'\nnote = 'Fakes only.'\n"


def _refused_by(monkeypatch, tmp_path: Path, *codes: str) -> None:
    """The release is on each of codes' Do-Not-Upload lists."""
    write_lists(monkeypatch, tmp_path / "lists", **dict.fromkeys(codes, ARTIST))


def _renames_fail(monkeypatch, src: Path, code: int = errno.EXDEV) -> None:
    """os.rename of src fails with code, as across two filesystems; every other rename works."""
    real = os.rename

    def rename(old: Any, new: Any, *args: Any, **kwargs: Any) -> None:
        if os.fspath(old) == str(src):
            raise OSError(code, os.strerror(code), str(old))
        real(old, new, *args, **kwargs)

    monkeypatch.setattr(os, "rename", rename)


def test_an_album_the_first_tracker_refuses_moves_into_the_next_ones_folder(monkeypatch, tmp_path, dirs, seen) -> None:  # noqa: F811
    _refused_by(monkeypatch, tmp_path, "RED")
    source = _album(dirs.root / "in" / "Album")

    run, status = _up(monkeypatch, dirs, source, "RED", "OPS", real_seedbox_queue=True)

    assert (run.result.exit_code, status) == (0, 3), run.result.output  # RED's refusal: the run isn't complete
    output = run.result.output
    assert f"Moved {dirs.red / RENAMED} to {dirs.ops / RENAMED}, as no torrent seeds it in RED's folder." in output
    assert not (dirs.red / RENAMED).exists()
    assert [(code, path) for code, path, _ in seen.torrents] == [("OPS", dirs.ops / RENAMED)]
    assert seen.saved == [("OPS", RENAMED, str(dirs.ops))]
    # Moved, not copied: the files the rename linked from the album the run started from, the tracks renamed.
    assert sorted(inodes(dirs.ops / RENAMED).values()) == sorted(inodes(source).values())
    assert "Nothing was uploaded" not in output


def test_across_filesystems_it_stays_and_the_next_folder_is_made_as_before(monkeypatch, tmp_path, dirs, seen) -> None:  # noqa: F811
    _refused_by(monkeypatch, tmp_path, "RED")
    _renames_fail(monkeypatch, dirs.red / RENAMED)

    run, status = _up(monkeypatch, dirs, _album(dirs.root / "in" / "Album"), "RED", "OPS")

    assert (run.result.exit_code, status) == (0, 3), run.result.output
    assert (
        f"Not moving {dirs.red / RENAMED} to {dirs.ops / RENAMED}: it is on another filesystem. It stays in RED's "
        "folder, where no torrent seeds it."
    ) in run.result.output
    assert [(code, path) for code, path, _ in seen.torrents] == [("OPS", dirs.ops / RENAMED)]
    assert inodes(dirs.ops / RENAMED) == inodes(dirs.red / RENAMED)  # Placed by a link, as before


def test_another_rename_error_leaves_it_too(monkeypatch, tmp_path, dirs, seen) -> None:  # noqa: F811
    _refused_by(monkeypatch, tmp_path, "RED")
    _renames_fail(monkeypatch, dirs.red / RENAMED, errno.EACCES)

    run, _status = _up(monkeypatch, dirs, _album(dirs.root / "in" / "Album"), "RED", "OPS")

    assert run.result.exit_code == 0, run.result.output
    assert f"Not moving {dirs.red / RENAMED} to {dirs.ops / RENAMED}: [Errno 13]" in run.result.output
    assert (dirs.red / RENAMED).is_dir()
    assert [(code, path) for code, path, _ in seen.torrents] == [("OPS", dirs.ops / RENAMED)]


def test_when_every_tracker_refuses_it_stays_in_the_first_ones_folder(monkeypatch, tmp_path, dirs, seen) -> None:  # noqa: F811
    _refused_by(monkeypatch, tmp_path, "RED", "OPS")

    run, _status = _up(monkeypatch, dirs, _album(dirs.root / "in" / "Album"), "RED", "OPS")

    output = run.result.output
    assert "Moved " not in output and "Not moving " not in output
    assert (dirs.red / RENAMED).is_dir()
    assert not (dirs.ops / RENAMED).exists()
    assert seen.torrents == []
    assert (
        f"Nothing was uploaded: {dirs.red / RENAMED} is left in a tracker's download_directory, where no torrent "
        "seeds it."
    ) in output


def test_a_folder_at_the_next_trackers_name_is_never_replaced(monkeypatch, tmp_path, dirs, seen) -> None:  # noqa: F811
    _refused_by(monkeypatch, tmp_path, "RED")
    (dirs.ops / RENAMED).mkdir(parents=True)  # Empty: a plain rename would silently replace it

    run, status = _up(monkeypatch, dirs, _album(dirs.root / "in" / "Album"), "RED", "OPS")

    assert status == 1, run.result.output
    assert f"Not moving {dirs.red / RENAMED} to {dirs.ops / RENAMED}: a folder is there already." in run.result.output
    assert "Skipping upload to OPS" in run.result.output
    assert (dirs.red / RENAMED).is_dir()
    assert list((dirs.ops / RENAMED).iterdir()) == []
    assert seen.torrents == []


def test_a_next_folder_that_cannot_be_made_skips_that_tracker(monkeypatch, tmp_path, dirs, seen) -> None:  # noqa: F811
    _refused_by(monkeypatch, tmp_path, "RED")
    dirs.ops.parent.mkdir(parents=True)
    dirs.ops.write_bytes(b"")  # A file where OPS's directory goes: it can't be made, as root either

    run, status = _up(monkeypatch, dirs, _album(dirs.root / "in" / "Album"), "RED", "OPS")

    assert status == 1, run.result.output
    output = run.result.output
    assert f"Not moving {dirs.red / RENAMED} to {dirs.ops / RENAMED}: Could not create {dirs.ops}" in output
    assert "Skipping upload to OPS" in output
    assert (dirs.red / RENAMED).is_dir()
    assert seen.torrents == []
    # The run ends as any other, rather than with the error out of the tracker loop.
    assert f"Nothing was uploaded: {dirs.red / RENAMED} is left in a tracker's download_directory" in output


def test_the_folder_the_user_gave_never_moves(monkeypatch, tmp_path, dirs, seen) -> None:  # noqa: F811
    # Already named as the rename names it, in RED's folder: no folder is made, and it may be seeding.
    _refused_by(monkeypatch, tmp_path, "RED")
    given = _album(dirs.red / RENAMED)

    run, _status = _up(monkeypatch, dirs, given, "RED", "OPS")

    assert run.result.exit_code == 0, run.result.output
    assert "Moved " not in run.result.output
    assert given.is_dir()
    assert [(code, path) for code, path, _ in seen.torrents] == [("OPS", dirs.ops / RENAMED)]
    assert inodes(dirs.ops / RENAMED) == inodes(given)


def test_an_album_the_first_tracker_takes_stays_in_its_folder(monkeypatch, dirs, seen) -> None:  # noqa: F811
    run, status = _up(monkeypatch, dirs, _album(dirs.root / "in" / "Album"), "RED", "OPS")

    assert (run.result.exit_code, status) == (0, 0), run.result.output
    assert "Moved " not in run.result.output
    assert [(code, path) for code, path, _ in seen.torrents] == [
        ("RED", dirs.red / RENAMED),
        ("OPS", dirs.ops / RENAMED),
    ]


def test_an_album_whose_first_upload_fails_stays_in_its_folder(monkeypatch, dirs, seen) -> None:  # noqa: F811
    # Not a refusal: the upload was sent, and RED may have it (an unknown outcome) or a retry may.
    run, status = _up(
        monkeypatch,
        dirs,
        _album(dirs.root / "in" / "Album"),
        "RED",
        "OPS",
        classes={"RED": _RefusingRed, "OPS": OpsApi},
    )

    assert status == 3, run.result.output
    assert "Moved " not in run.result.output
    assert (dirs.red / RENAMED).is_dir()
    assert seen.torrents[-1][:2] == ("OPS", dirs.ops / RENAMED)
    assert inodes(dirs.ops / RENAMED) == inodes(dirs.red / RENAMED)


def test_a_dry_run_moves_nothing(monkeypatch, tmp_path, dirs) -> None:  # noqa: F811
    _refused_by(monkeypatch, tmp_path, "RED")
    source = _album(dirs.root / "in" / "Album")
    (dirs.downloads / ".salmon-staging").mkdir()  # Where a dry run's own directory comes and goes
    before = contents(dirs.root)

    run, _status = _up(monkeypatch, dirs, source, "RED", "OPS", args=("--dry-run",))

    assert run.result.exit_code == 0, run.result.output
    assert "Moved " not in run.result.output and "Not moving " not in run.result.output
    assert contents(dirs.root) == before


# --- The spectrals follow the album ----------------------------------------------------------------------------------


@pytest.fixture
def moved(tmp_path) -> SimpleNamespace:
    """An album with salmon's spectrals for it, the uploads made of it, then the album moved to another folder."""
    old, new = tmp_path / "red" / "Album", tmp_path / "ops" / "Album"
    old.mkdir(parents=True)
    new.parent.mkdir()
    return SimpleNamespace(old=old, new=new)


def _move(found: SimpleNamespace, uploads: SpectralUploads) -> None:
    old_real = os.path.realpath(found.old)
    os.rename(found.old, found.new)
    uploads.album_moved(old_real, str(found.new))


def test_spectrals_inside_the_album_are_found_where_it_moved(monkeypatch, moved) -> None:
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    specs = Path(create_specs_folder(str(moved.old)))  # Empty: salmon's by this process's claim only
    assert specs.parent == moved.old
    uploads = SpectralUploads(str(moved.old), ["OPS"])

    _move(moved, uploads)

    assert uploads._path == str(moved.new / "Spectrals")
    assert get_spectrals_path(str(moved.new)) == uploads._path  # Still taken for salmon's


def test_spectrals_outside_the_album_move_to_its_new_name(monkeypatch, tmp_path, moved) -> None:
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(cfg.directory, "tmp_dir", str(tmp_path / "tmp"))
    specs = Path(create_specs_folder(str(moved.old)))
    (specs / "01 Full.png").write_bytes(b"png")
    uploads = SpectralUploads(str(moved.old), ["OPS"])

    _move(moved, uploads)

    assert uploads._path == get_spectrals_path(str(moved.new)) != str(specs)
    assert not specs.exists()
    assert (Path(uploads._path) / "01 Full.png").read_bytes() == b"png"
