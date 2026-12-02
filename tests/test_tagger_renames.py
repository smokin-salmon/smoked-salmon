"""Renaming a batch without replacing a file: the plan before the first rename, and the check at each."""

import errno
import os
import zlib

import pytest

from salmon.tagger import renames
from salmon.tagger.renames import RenameStopped, plan_renames, rename_all


def _files(root, *names):
    for name in names:
        (root / name).write_text(name)
    return [str(root / name) for name in names]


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


@pytest.mark.parametrize("refusal", ["EACCES", "EPERM", "EROFS", "EBUSY"])
def test_a_file_whose_old_name_cannot_go_keeps_only_that_name(tmp_path, monkeypatch, refusal: str) -> None:
    (a,) = _files(tmp_path, "a")
    unlink = renames.os.unlink

    def unlink_but_not_a(path):
        if path == a:
            raise OSError(getattr(errno, refusal), "Refused", path)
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


# What os.stat_result takes by name beside its tuple, whose fields are these then three times in whole seconds.
_IN_THE_TUPLE = {"st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid", "st_size"}
_NOT_IN_THE_TUPLE = {name for name in dir(os.stat_result) if name.startswith("st_")} - _IN_THE_TUPLE


def _an_inode_per_name(monkeypatch, root, *, like_sshfs: bool = False) -> None:
    """Make the volume under root give each name of a file its own inode number.

    As a FUSE filesystem without use_ino does (mergerfs with inodecalc=path-hash), or CIFS mounted with noserverino.
    ``like_sshfs``: it also reports one link for every file, and times in whole seconds (SFTP sends nothing finer).
    """
    lstat = os.lstat

    def per_name(path, *args, **kwargs):
        found = lstat(path, *args, **kwargs)
        if not os.fspath(path).startswith(str(root)):
            return found
        fields = list(found)
        fields[1] = zlib.crc32(os.fsencode(path))
        others = {name: getattr(found, name) for name in _NOT_IN_THE_TUPLE}
        if like_sshfs:
            fields[3] = 1
            for time in ("st_atime", "st_mtime", "st_ctime"):
                seconds = others[f"{time}_ns"] // 1_000_000_000
                others |= {time: float(seconds), f"{time}_ns": seconds * 1_000_000_000}
        return os.stat_result(fields, others)

    monkeypatch.setattr(renames.os, "lstat", per_name)


def _links_made(monkeypatch) -> list[str]:
    """The name of every link made from here on."""
    made: list[str] = []
    link = renames.os.link

    def recorded(old, new):
        link(old, new)
        made.append(str(new))

    monkeypatch.setattr(renames.os, "link", recorded)
    return made


def test_a_file_is_renamed_on_a_volume_giving_each_name_its_own_inode(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    _an_inode_per_name(monkeypatch, tmp_path)

    rename_all([(a, str(tmp_path / "b"))])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["b"]
    assert (tmp_path / "b").read_text() == "a"


@pytest.mark.parametrize(
    ("an_inode_per_name", "file_keeps_its_links", "content", "later_ns"),
    [(True, True, "someone else's", 0), (True, True, "z", 1_000_000_000), (True, False, "z", 0), (False, True, "z", 0)],
    ids=["inode-per-name-other-size", "inode-per-name-other-time", "inode-per-name-one-link-less", "other-inode-only"],
)
def test_a_file_replaced_during_its_rename_is_kept_and_both_names_given(
    tmp_path, monkeypatch, an_inode_per_name: bool, file_keeps_its_links: bool, content: str, later_ns: int
) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    renames.os.link(a, tmp_path / "seeding")  # Two links before the rename, as a file also seeding has
    if an_inode_per_name:
        _an_inode_per_name(monkeypatch, tmp_path)
    link = renames.os.link

    def link_then_swap(old, new):
        link(old, new)
        linked = os.stat(old)
        if file_keeps_its_links:
            renames.os.rename(old, tmp_path / "moved away")
        else:
            renames.os.unlink(old)
        (tmp_path / "a").write_text(content)
        for other_name in ("a's second name", "a's third name"):  # The file put there has as many links
            link(old, tmp_path / other_name)
        os.utime(old, ns=(linked.st_atime_ns, linked.st_mtime_ns + later_ns))

    monkeypatch.setattr(renames.os, "link", link_then_swap)

    with pytest.raises(RenameStopped, match="changed during its rename") as stopped:
        rename_all([(a, b)])

    assert (tmp_path / "a").read_text() == content
    assert (tmp_path / "b").read_text() == "a"
    assert repr(b) in str(stopped.value)


def test_a_new_name_replaced_after_the_link_never_costs_the_file_its_old_one(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    link = renames.os.link

    def link_then_replace_new(old, new):
        link(old, new)
        linked = os.stat(new)
        (tmp_path / "other").write_text("z")
        os.utime(tmp_path / "other", ns=(linked.st_atime_ns, linked.st_mtime_ns))
        os.replace(tmp_path / "other", new)

    monkeypatch.setattr(renames.os, "link", link_then_replace_new)

    with pytest.raises(RenameStopped, match="changed during its rename"):
        rename_all([(a, b)])

    assert (tmp_path / "a").read_text() == "a"


def test_a_file_left_under_both_names_is_reported_under_both(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")

    def no_unlink(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(renames.os, "unlink", no_unlink)

    with pytest.raises(RenameStopped, match="left under both names") as stopped:
        rename_all([(a, b)])

    assert repr(b) in str(stopped.value)


def test_a_file_is_renamed_on_a_volume_counting_no_links(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    _an_inode_per_name(monkeypatch, tmp_path, like_sshfs=True)

    rename_all([(a, str(tmp_path / "b"))])

    assert [path.name for path in tmp_path.iterdir()] == ["b"]
    assert (tmp_path / "b").read_text() == "a"


@pytest.mark.parametrize("an_inode_per_name", [False, True], ids=["normal-volume", "inode-per-name"])
def test_a_rename_that_goes_well_makes_no_link_but_the_new_name(tmp_path, monkeypatch, an_inode_per_name: bool) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    if an_inode_per_name:
        _an_inode_per_name(monkeypatch, tmp_path)
    made = _links_made(monkeypatch)

    rename_all([(a, b)])

    assert made == [b]


@pytest.mark.parametrize(
    ("content", "later_ns"), [("someone else's", 0), ("z", 1_000_000_000)], ids=["other-size", "other-time"]
)
@pytest.mark.parametrize("replaced_after", ["the new name", "the probe"])
def test_a_file_replaced_on_a_volume_counting_no_links_is_kept(
    tmp_path, monkeypatch, replaced_after: str, content: str, later_ns: int
) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    _an_inode_per_name(monkeypatch, tmp_path, like_sshfs=True)
    link = renames.os.link

    def link_then_swap(old, new):
        link(old, new)
        if (new == b) == (replaced_after == "the new name"):
            linked = os.stat(old)
            renames.os.unlink(old)
            (tmp_path / "a").write_text(content)
            os.utime(old, ns=(linked.st_atime_ns, linked.st_mtime_ns + later_ns))

    monkeypatch.setattr(renames.os, "link", link_then_swap)

    with pytest.raises(RenameStopped, match="changed during its rename") as stopped:
        rename_all([(a, b)])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["a", "b"]
    assert (tmp_path / "a").read_text() == content
    assert (tmp_path / "b").read_text() == "a"
    assert repr(b) in str(stopped.value)


def test_a_link_count_too_low_is_refused_where_the_volume_counts_links(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    os.utime(a, (1_000_000_000, 1_000_000_000))  # Whole seconds, as on sshfs: only the link count tells them apart
    _an_inode_per_name(monkeypatch, tmp_path)
    made = _links_made(monkeypatch)
    link = renames.os.link

    def link_then_replace_new(old, new):
        link(old, new)
        if new == b:
            (tmp_path / "other").write_text("z")
            os.utime(tmp_path / "other", (1_000_000_000, 1_000_000_000))
            os.replace(tmp_path / "other", new)

    monkeypatch.setattr(renames.os, "link", link_then_replace_new)

    with pytest.raises(RenameStopped, match="changed during its rename"):
        rename_all([(a, b)])

    assert len(made) == 2  # The new name, then the probe
    assert sorted(path.name for path in tmp_path.iterdir()) == ["a", "b"]
    assert (tmp_path / "a").read_text() == "a"


@pytest.mark.parametrize("error", [PermissionError(errno.EACCES, "Denied"), FileNotFoundError(errno.ENOENT, "Gone")])
@pytest.mark.parametrize("failing", ["link", "lstat"])
def test_a_probe_that_tells_nothing_leaves_both_names(tmp_path, monkeypatch, failing: str, error: OSError) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    _an_inode_per_name(monkeypatch, tmp_path, like_sshfs=True)
    does = getattr(os, failing)
    probed: list[str] = []

    def but_not_the_probe(*paths):
        if paths[-1] not in (a, b):
            probed.append(paths[-1])
            raise error
        return does(*paths)

    monkeypatch.setattr(renames.os, failing, but_not_the_probe)

    with pytest.raises(RenameStopped, match="changed during its rename") as stopped:
        rename_all([(a, b)])

    assert len(probed) == 1
    assert sorted(path.name for path in tmp_path.iterdir()) == ["a", "b"]
    assert repr(b) in str(stopped.value)


def test_an_old_name_gone_at_the_probe_leaves_the_rename_made(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    _an_inode_per_name(monkeypatch, tmp_path, like_sshfs=True)
    link = renames.os.link

    def link_once_the_old_name_went(old, new):
        if new != b:
            renames.os.unlink(old)
        link(old, new)

    monkeypatch.setattr(renames.os, "link", link_once_the_old_name_went)

    rename_all([(a, b)])

    assert [path.name for path in tmp_path.iterdir()] == ["b"]


@pytest.mark.parametrize("probe_made", [True, False])
def test_a_new_name_gone_at_the_probe_is_no_rename(tmp_path, monkeypatch, probe_made: bool) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    _an_inode_per_name(monkeypatch, tmp_path, like_sshfs=True)
    link = renames.os.link

    def link_once_the_new_name_went(old, new):
        if new != b:
            renames.os.unlink(b)
            monkeypatch.setattr(renames.os.path, "lexists", lambda _path: True)  # As if b went just after such a look
            if not probe_made:
                raise PermissionError(errno.EACCES, "Permission denied")
        link(old, new)

    monkeypatch.setattr(renames.os, "link", link_once_the_new_name_went)

    with pytest.raises(RenameStopped):
        rename_all([(a, b)])

    assert [path.name for path in tmp_path.iterdir()] == ["a"]


def test_a_new_name_gone_right_after_the_link_is_no_rename(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    link = renames.os.link

    def link_then_lose_the_new_name(old, new):
        link(old, new)
        renames.os.unlink(new)

    monkeypatch.setattr(renames.os, "link", link_then_lose_the_new_name)

    with pytest.raises(RenameStopped, match="it may be left under both names") as stopped:
        rename_all([(a, b)])

    assert stopped.value.done == []
    assert [path.name for path in tmp_path.iterdir()] == ["a"]


def test_an_old_name_gone_right_after_the_link_leaves_the_rename_made(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    link = renames.os.link

    def link_then_lose_the_old_name(old, new):
        link(old, new)
        renames.os.unlink(old)

    monkeypatch.setattr(renames.os, "link", link_then_lose_the_old_name)

    rename_all([(a, str(tmp_path / "b"))])

    assert [path.name for path in tmp_path.iterdir()] == ["b"]


@pytest.mark.parametrize("removed", [True, False])
def test_an_unsure_removal_of_the_old_name_never_costs_the_new_one(tmp_path, monkeypatch, removed: bool) -> None:
    # A network mount can lose the reply of a removal the server made.
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    unlink = os.unlink

    def unlink_and_lose_the_reply(path):
        if path == a:
            if removed:
                unlink(path)
            raise OSError(errno.EIO, "Input/output error", path)
        unlink(path)

    monkeypatch.setattr(renames.os, "unlink", unlink_and_lose_the_reply)

    with pytest.raises(RenameStopped) as stopped:
        rename_all([(a, b)])

    assert sorted(path.name for path in tmp_path.iterdir()) == (["b"] if removed else ["a", "b"])
    assert (tmp_path / "b").read_text() == "a"
    for name in ("Input/output error; the file may be left under both names", repr(a), repr(b)):
        assert name in str(stopped.value)


def test_an_old_name_gone_before_its_removal_never_costs_the_new_one(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    unlink = os.unlink

    def unlink_once_the_old_name_went(path):
        if path == a:
            unlink(a)
        unlink(path)

    monkeypatch.setattr(renames.os, "unlink", unlink_once_the_old_name_went)

    rename_all([(a, str(tmp_path / "b"))])

    assert [path.name for path in tmp_path.iterdir()] == ["b"]


def test_a_probe_made_by_a_link_that_failed_is_removed(tmp_path, monkeypatch) -> None:
    # A network mount can lose the reply of a link the server made.
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    _an_inode_per_name(monkeypatch, tmp_path, like_sshfs=True)
    link = renames.os.link

    def link_and_lose_the_reply_for_the_probe(old, new):
        link(old, new)
        if new != b:
            raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(renames.os, "link", link_and_lose_the_reply_for_the_probe)

    with pytest.raises(RenameStopped, match="changed during its rename"):
        rename_all([(a, b)])

    assert sorted(path.name for path in tmp_path.iterdir()) == ["a", "b"]


def test_a_probe_that_cannot_be_removed_stops_the_rename_and_is_named(tmp_path, monkeypatch) -> None:
    (a,) = _files(tmp_path, "a")
    b = str(tmp_path / "b")
    _an_inode_per_name(monkeypatch, tmp_path, like_sshfs=True)
    unlink = os.unlink

    def unlink_but_not_the_probe(path):
        if path not in (a, b):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        unlink(path)

    monkeypatch.setattr(renames.os, "unlink", unlink_but_not_the_probe)

    with pytest.raises(RenameStopped, match="Permission denied") as stopped:
        rename_all([(a, b)])

    names = {path.name for path in tmp_path.iterdir()}
    assert names > {"a", "b"}
    (probe,) = names - {"a", "b"}
    for name in (a, b, str(tmp_path / probe)):
        assert repr(name) in str(stopped.value)
