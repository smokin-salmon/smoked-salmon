"""Renaming a batch without replacing a file: the plan before the first rename, and the check at each."""

import errno
import os
import zlib
from types import SimpleNamespace

import pytest

from salmon.tagger import renames
from salmon.tagger.renames import RenameStopped, plan_renames, rename_all


def _files(root, *names):
    for name in names:
        (root / name).write_text(name)
    return [str(root / name) for name in names]


@pytest.fixture
def two_cases_are_two_files(tmp_path) -> None:
    if renames._folds_case(str(tmp_path)):
        pytest.skip("this volume ignores case: the two names would be one file")


def test_plan_puts_a_file_moving_away_before_the_one_taking_its_name(tmp_path) -> None:
    a, b = _files(tmp_path, "a", "b")
    c = str(tmp_path / "c")

    assert plan_renames([(a, b), (b, c)]) == ([(b, c), (a, b)], [])


def test_plan_names_a_new_name_given_twice_or_held_by_a_file_left_in_place(tmp_path) -> None:
    a, b, c = _files(tmp_path, "a", "b", "c")
    d = str(tmp_path / "d")

    assert plan_renames([(a, d), (b, d)])[1] == [d]
    assert plan_renames([(a, c)])[1] == [c]


def test_plan_names_a_swap(tmp_path) -> None:
    a, b = _files(tmp_path, "a", "b")

    assert plan_renames([(a, b), (b, a)])[1] == [b, a]


def test_plan_compares_names_without_case_on_a_volume_that_ignores_it(tmp_path, monkeypatch) -> None:
    a, b = _files(tmp_path, "a", "b")
    upper, lower = str(tmp_path / "X"), str(tmp_path / "x")

    monkeypatch.setattr(renames, "_folds_case", lambda _path: False)
    assert plan_renames([(a, upper), (b, lower)])[1] == []
    monkeypatch.setattr(renames, "_folds_case", lambda _path: True)
    assert plan_renames([(a, upper), (b, lower)])[1] == [upper, lower]


def test_rename_all_stops_at_a_name_in_use_and_reports_the_rest(tmp_path) -> None:
    a, b, c = _files(tmp_path, "a", "b", "c")
    d, e = str(tmp_path / "d"), str(tmp_path / "e")
    (tmp_path / "e").write_text("someone else's")

    with pytest.raises(RenameStopped) as stopped:
        rename_all([(a, d), (b, e), (c, str(tmp_path / "f"))])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["b", "c", "d", "e"]
    assert (tmp_path / "e").read_text() == "someone else's"
    assert stopped.value.report(str(tmp_path)).splitlines()[1:] == ["Renamed: a >>> d", "Not renamed: b, c"]


def test_rename_all_never_replaces_a_file_made_after_the_check(tmp_path, monkeypatch) -> None:
    a, taken = _files(tmp_path, "a", "taken")
    monkeypatch.setattr(renames.os.path, "lexists", lambda _path: False)

    with pytest.raises(RenameStopped):
        rename_all([(a, taken)])

    assert (tmp_path / "taken").read_text() == "taken"
    assert (tmp_path / "a").read_text() == "a"


def test_a_file_replaced_during_its_rename_is_not_deleted(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    link = renames.os.link

    def link_then_swap(old, new):
        link(old, new)
        renames.os.rename(old, tmp_path / "moved away")
        (tmp_path / "a").write_text("someone else's")

    monkeypatch.setattr(renames.os, "link", link_then_swap)

    with pytest.raises(RenameStopped, match="changed during its rename"):
        rename_all([(a, str(tmp_path / "b"))])

    assert (tmp_path / "a").read_text() == "someone else's"
    assert (tmp_path / "b").read_text() == "a"


def test_rename_all_renames_where_the_volume_has_no_hard_links(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")

    def no_links(_old, _new):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(renames.os, "link", no_links)

    rename_all([(a, str(tmp_path / "b"))])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["b"]


@pytest.mark.parametrize(("winerror", "renamed"), [(1, True), (None, False)], ids=["fat-on-windows", "other-einval"])
def test_einval_means_no_hard_links_only_as_windows_error_1(
    tmp_path, monkeypatch, winerror: int | None, renamed: bool
) -> None:
    (a,) = _files(tmp_path, "a")

    def refused(_old, _new):
        # CPython gives Windows' ERROR_INVALID_FUNCTION the errno EINVAL, and keeps it as winerror.
        e = OSError(errno.EINVAL, "Incorrect function")
        if winerror is not None:
            setattr(e, "winerror", winerror)  # noqa: B010
        raise e

    monkeypatch.setattr(renames.os, "link", refused)

    if renamed:
        rename_all([(a, str(tmp_path / "b"))])
        assert sorted(path.name for path in tmp_path.iterdir()) == ["b"]
    else:
        with pytest.raises(RenameStopped, match="Incorrect function"):
            rename_all([(a, str(tmp_path / "b"))])
        assert sorted(path.name for path in tmp_path.iterdir()) == ["a"]


def test_a_link_refused_for_another_reason_renames_nothing(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")

    def denied(_old, _new):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(renames.os, "link", denied)

    with pytest.raises(RenameStopped, match="Permission denied"):
        rename_all([(a, str(tmp_path / "b"))])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["a"]


def test_a_file_whose_old_name_cannot_go_keeps_only_that_name(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    unlink = renames.os.unlink

    def unlink_but_not_a(path):
        if path == a:
            raise PermissionError(13, "Permission denied", path)
        unlink(path)

    monkeypatch.setattr(renames.os, "unlink", unlink_but_not_a)

    with pytest.raises(RenameStopped):
        rename_all([(a, str(tmp_path / "b"))])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["a"]


def test_rename_all_keeps_a_symlink_a_symlink(tmp_path) -> None:
    (target,) = _files(tmp_path, "target")
    (tmp_path / "a").symlink_to(target)

    rename_all([(str(tmp_path / "a"), str(tmp_path / "b"))])

    assert (tmp_path / "b").is_symlink()
    assert not (tmp_path / "a").is_symlink()


def test_rename_all_renames_a_folder_with_what_it_holds(tmp_path) -> None:
    (tmp_path / "Disc 1").mkdir()
    (tmp_path / "Disc 1" / "01.flac").write_text("audio")

    rename_all([(str(tmp_path / "Disc 1"), str(tmp_path / "CD1"))])

    assert (tmp_path / "CD1" / "01.flac").read_text() == "audio"
    assert not (tmp_path / "Disc 1").exists()


@pytest.mark.parametrize("taken", ["empty folder", "folder", "file"])
def test_a_folder_is_never_renamed_onto_a_name_in_use(tmp_path, taken: str) -> None:
    (tmp_path / "Disc 1").mkdir()
    (tmp_path / "Disc 1" / "01.flac").write_text("audio")
    if taken == "file":
        (tmp_path / "CD1").write_text("theirs")
    else:
        (tmp_path / "CD1").mkdir()
    if taken == "folder":
        (tmp_path / "CD1" / "notes.txt").write_text("theirs")

    with pytest.raises(RenameStopped):
        rename_all([(str(tmp_path / "Disc 1"), str(tmp_path / "CD1"))])

    assert (tmp_path / "Disc 1" / "01.flac").read_text() == "audio"
    assert not (tmp_path / "CD1" / "01.flac").exists()


def test_rename_all_changes_only_the_case_of_a_name_on_a_volume_that_ignores_it(tmp_path) -> None:
    (a,) = _files(tmp_path, "a.FLAC")
    if not renames._folds_case(a):
        pytest.skip("this volume keeps names apart by case")

    rename_all([(a, str(tmp_path / "a.flac"))])

    assert [path.name for path in tmp_path.iterdir()] == ["a.flac"]


def test_a_second_hard_link_to_the_file_is_not_the_file_itself(tmp_path) -> None:
    # os.rename onto another link to the same file does nothing and leaves both names.
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    renames.os.link(a, b)

    assert plan_renames([(a, b)])[1] == [b]
    with pytest.raises(RenameStopped):
        rename_all([(a, b)])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["a", "b"]


def test_a_file_left_under_both_names_is_reported_so(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")

    def no_unlink(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(renames.os, "unlink", no_unlink)

    with pytest.raises(RenameStopped, match="left under both names"):
        rename_all([(a, str(tmp_path / "b"))])


def _an_inode_per_name(monkeypatch, *, like_sshfs: bool = False) -> None:
    """Give each name of a file its own inode number; ``like_sshfs``: one link for every file and whole seconds too."""
    lstat = os.lstat

    def per_name(path):
        found = lstat(path)
        return SimpleNamespace(
            st_mode=found.st_mode,
            st_dev=found.st_dev,
            st_ino=zlib.crc32(os.fsencode(path)),
            st_nlink=1 if like_sshfs else found.st_nlink,
            st_size=found.st_size,
            st_mtime_ns=found.st_mtime_ns // 10**9 * 10**9 if like_sshfs else found.st_mtime_ns,
        )

    monkeypatch.setattr(renames.os, "lstat", per_name)


@pytest.mark.parametrize("like_sshfs", [False, True], ids=["links-counted", "sshfs"])
def test_a_file_is_renamed_where_each_name_has_its_own_inode(tmp_path, monkeypatch, like_sshfs: bool) -> None:
    (a,) = _files(tmp_path, "a")
    _an_inode_per_name(monkeypatch, like_sshfs=like_sshfs)

    rename_all([(a, str(tmp_path / "b"))])

    assert [path.name for path in tmp_path.iterdir()] == ["b"]
    assert (tmp_path / "b").read_text() == "a"


@pytest.mark.parametrize(
    ("inode_per_name", "content", "later"),
    [(True, "longer", 0), (True, "x", 1), (False, "x", 0)],
    ids=["other-size", "other-time", "other-inode"],
)
def test_another_file_at_the_old_name_is_kept_and_both_names_given(
    tmp_path, monkeypatch, inode_per_name: bool, content: str, later: int
) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    link, mtime = os.link, os.stat(a).st_mtime_ns

    def link_then_swap(old, new):
        link(old, new)
        os.rename(old, tmp_path / "moved away")
        (tmp_path / "a").write_text(content)
        os.utime(old, ns=(mtime, mtime + later))

    monkeypatch.setattr(renames.os, "link", link_then_swap)
    if inode_per_name:
        _an_inode_per_name(monkeypatch)

    with pytest.raises(RenameStopped, match="changed during its rename") as stopped:
        rename_all([(a, b)])

    assert (stopped.value.error.filename, stopped.value.error.filename2) == (a, b)
    assert (tmp_path / "a").read_text() == content
    assert (tmp_path / "b").read_text() == "a"


@pytest.mark.parametrize(("failing", "left"), [("unlink", ["a", "b"]), ("rename", ["a"])])
def test_a_file_whose_names_have_their_own_inodes_survives_a_failed_rename(
    tmp_path, monkeypatch, failing: str, left: list[str]
) -> None:
    (a,) = _files(tmp_path, "a")
    _an_inode_per_name(monkeypatch)

    def refused(*_paths):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(renames.os, failing, refused)

    with pytest.raises(RenameStopped, match="Permission denied"):
        rename_all([(a, str(tmp_path / "b"))])

    assert sorted(path.name for path in tmp_path.iterdir()) == left
    assert (tmp_path / "a").read_text() == "a"


def _a_share_ignoring_case(monkeypatch) -> None:
    """A CIFS share with server inode numbers off: lookups ignore case, and each looked-up name has its own inode."""
    real = SimpleNamespace(lstat=os.lstat, rename=os.rename, link=os.link, unlink=os.unlink)

    def resolve(path):
        path = os.fspath(path)
        directory, name = os.path.split(path)
        try:
            real.lstat(path)
            return path
        except OSError:
            pass
        for entry in os.listdir(directory or "."):
            if entry.casefold() == name.casefold():
                return os.path.join(directory, entry)
        return path

    def lstat(path):
        found = real.lstat(resolve(path))
        return SimpleNamespace(
            st_mode=found.st_mode,
            st_dev=found.st_dev,
            st_ino=zlib.crc32(os.fsencode(os.fspath(path))),
            st_nlink=found.st_nlink,
            st_size=found.st_size,
            st_mtime_ns=found.st_mtime_ns,
        )

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "rename", lambda old, new: real.rename(resolve(old), new))
    monkeypatch.setattr(os, "link", lambda old, new: real.link(resolve(old), new))
    monkeypatch.setattr(os, "unlink", lambda path: real.unlink(resolve(path)))


def test_a_case_only_rename_is_made_on_a_share_giving_each_name_its_own_inode(tmp_path, monkeypatch) -> None:
    (track,) = _files(tmp_path, "track.flac")
    _a_share_ignoring_case(monkeypatch)

    rename_all([(track, str(tmp_path / "Track.flac"))])

    assert os.listdir(tmp_path) == ["Track.flac"]


def test_a_case_only_rename_is_no_clash_on_a_share_giving_each_name_its_own_inode(tmp_path, monkeypatch) -> None:
    (track,) = _files(tmp_path, "track.flac")
    new = str(tmp_path / "Track.flac")
    _a_share_ignoring_case(monkeypatch)

    assert plan_renames([(track, new)]) == ([(track, new)], [])


def test_a_share_giving_each_name_its_own_inode_is_found_to_ignore_case(tmp_path, monkeypatch) -> None:
    (track,) = _files(tmp_path, "track.flac")
    _a_share_ignoring_case(monkeypatch)

    assert renames._folds_case(track)


@pytest.mark.usefixtures("two_cases_are_two_files")
def test_a_file_with_the_new_name_in_another_case_is_kept_where_each_name_has_its_own_inode(
    tmp_path, monkeypatch
) -> None:
    track, upper = _files(tmp_path, "track.flac", "Track.flac")
    _an_inode_per_name(monkeypatch)

    with pytest.raises(RenameStopped, match="Another file already has the new name"):
        rename_all([(track, upper)])

    assert sorted(os.listdir(tmp_path)) == ["Track.flac", "track.flac"]


@pytest.mark.usefixtures("two_cases_are_two_files")
def test_a_file_in_a_folder_spelled_in_another_case_is_kept_where_each_name_has_its_own_inode(
    tmp_path, monkeypatch
) -> None:
    for folder in ("cd01", "CD01"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "song.flac").write_text(folder)
    _an_inode_per_name(monkeypatch)

    with pytest.raises(RenameStopped, match="Another file already has the new name"):
        rename_all([(str(tmp_path / "cd01" / "song.flac"), str(tmp_path / "CD01" / "song.flac"))])

    assert (tmp_path / "cd01" / "song.flac").read_text() == "cd01"
    assert (tmp_path / "CD01" / "song.flac").read_text() == "CD01"
