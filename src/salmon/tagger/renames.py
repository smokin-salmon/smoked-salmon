"""Renaming a batch of files without replacing one that exists: os.rename replaces an existing file silently on POSIX.

A batch is planned before its first rename (``plan_renames``), then renamed one file at a time, each checked
right before it is renamed (``rename_all``). A rename that fails stops the batch; nothing is undone.
"""

import errno
import os
import secrets
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence

from salmon.hardlinks import no_hard_links

Rename = tuple[str, str]

# What os.unlink raises when it refuses: the name is still there. After another error (EIO, ENOTCONN) it may have gone.
# On sshfs EPERM is less sure: it also stands for any error of the server that SFTP has no code for, its EIO included.
_REFUSALS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS, errno.EBUSY})


class RenameStopped(Exception):
    """A rename of a batch failed: the ones before it were made, it and the ones after it were not."""

    def __init__(self, error: OSError, done: Sequence[Rename], failed: Rename, left: Sequence[Rename]) -> None:
        super().__init__(str(error))
        self.error = error
        self.done = list(done)
        self.failed = failed
        self.left = list(left)

    def report(self, root: str) -> str:
        """What was renamed and what was not, the paths shown relative to ``root``."""

        def shown(name: str) -> str:
            return os.path.relpath(name, root)

        lines = [f"Renaming {shown(self.failed[0])} failed: {self.error}"]
        if self.done:
            lines.append("Renamed: " + ", ".join(f"{shown(old)} >>> {shown(new)}" for old, new in self.done))
        lines.append("Not renamed: " + ", ".join(shown(old) for old, _ in [self.failed, *self.left]))
        return "\n".join(lines)


def _folded(path: str) -> str:
    """``path`` as a volume that ignores case and Unicode form compares it."""
    return unicodedata.normalize("NFC", os.path.normpath(path)).casefold()


def _same_entry(a: str, b: str) -> bool:
    """Whether the two paths name one directory entry (a name given in another case, on a volume that ignores it)."""
    # A second hard link is another entry for the file: os.rename onto it does nothing and leaves both names.
    if _folded(a) != _folded(b):
        return False
    try:
        return os.path.samestat(os.lstat(a), os.lstat(b))
    except OSError:
        return False


def _folds_case(path: str) -> bool:
    """Whether the folder holding ``path``, which exists, finds names whatever their case."""
    directory, name = os.path.split(path)
    swapped = name.swapcase()
    return swapped != name and _same_entry(path, os.path.join(directory, swapped))


def name_key(paths: Iterable[str]) -> Callable[[str], str]:
    """The form in which two paths under the folders of ``paths`` (existing files) name the same file.

    Case-insensitive when a volume holding one of them is.
    """
    if any(_folds_case(path) for path in paths):
        return _folded
    return os.path.normpath


def plan_renames(renames: Sequence[Rename]) -> tuple[list[Rename], list[str]]:
    """Order a batch of renames (old path, new path) so that none replaces a file, or name the new paths that clash.

    A new path clashes when it is given to more than one file, when a file that is not renamed already has it,
    or when the files go round in a circle of names (a swap). Without a clash, the renames come back in an order
    where each file moves away before another takes its name, with no clashes; otherwise unchanged, with them.
    """
    key = name_key(old for old, _ in renames)
    moving = {key(old) for old, _ in renames}
    given = Counter(key(new) for _, new in renames)
    clashes: list[str] = []
    for old, new in renames:
        taken = os.path.lexists(new) and not _same_entry(old, new) and key(new) not in moving
        if (given[key(new)] > 1 or taken) and new not in clashes:
            clashes.append(new)
    if clashes:
        return list(renames), clashes

    ordered: list[Rename] = []
    pending = list(renames)
    while pending:
        held = {key(old) for old, _ in pending}
        ready = [(old, new) for old, new in pending if key(new) == key(old) or key(new) not in held]
        if not ready:
            return list(renames), [new for _, new in pending]
        ordered.extend(ready)
        pending = [rename for rename in pending if rename not in ready]
    return ordered, []


def _alike(before: os.stat_result, old: os.stat_result, new: os.stat_result) -> bool:
    """Whether ``old`` has the inode it had ``before`` the link, and ``new`` its size and time."""
    return os.path.samestat(before, old) and (old.st_size, old.st_mtime_ns) == (new.st_size, new.st_mtime_ns)


def _counts_no_links(path: str, other: str) -> bool:
    """Whether the volume reports one link for a file that has two: ``path``, linked to a probe beside it.

    False when the probe tells nothing, because it could not be made or read. It is removed in every case.

    Raises:
        OSError: The probe could not be removed; the error gives it, with ``path`` and ``other``, left there too.
    """
    probe = os.path.join(os.path.dirname(path), f".salmon-probe-{secrets.token_hex(8)}")
    try:
        os.link(path, probe)
        return os.lstat(probe).st_nlink <= 1
    except OSError:
        return False
    finally:
        try:
            os.unlink(probe)
        except FileNotFoundError:
            pass  # It was not made.
        except OSError as e:
            raise OSError(
                e.errno,
                f"{e.strerror}; the file is left under both names, and its link {probe!r} could not be removed",
                path,
                None,
                other,
            ) from e


def _linked(before: os.stat_result, old: str, new: str) -> bool:
    """Whether ``new``, just linked to ``old`` (``before`` the link), names the file ``old`` still names.

    Most volumes give a file one inode under all its names. Some give each name its own (a FUSE filesystem without
    use_ino, mergerfs with inodecalc=path-hash, CIFS mounted with noserverino), so the two names never match. Then
    ``old`` must report the inode it had before the link, both names the same size and time, and ``new`` more links
    than ``old`` had before the link. Only ``new``'s count is read: FUSE (Linux 5.16 on) keeps the count from before
    the link for ``old`` until its attributes expire. A file put at the old name in the meantime fails the inode (where
    the inode is a hash of the path, as on mergerfs, only the size or time); one put at the new name fails the size,
    time or link count. One put at the new name with the file's size and time and a link of its own gets past: as
    one put there after this check would on any volume, between it and the unlink.

    sshfs also reports one link for every file, as SFTP sends no count. When only the count fails, and the time is in
    whole seconds as SFTP's are, the volume is asked whether it counts links (``_counts_no_links``); if not, the other
    checks decide. They are weaker there: sshfs keeps attributes for some seconds, and a file put at either name in
    that instant with the same size and the same second can get past. A volume that counts no links but has finer
    times is refused.

    Raises:
        FileNotFoundError: ``old`` went in the meantime. A missing ``new`` is False: the file was not renamed.
        OSError: A name could not be read, or the probe of ``_counts_no_links`` could not be removed.
    """
    now = os.lstat(old)
    try:
        made = os.lstat(new)
    except FileNotFoundError:
        return False  # The new name went: the old one may be the file's last.
    if os.path.samestat(now, made):
        return True
    if not _alike(before, now, made):
        return False
    if made.st_nlink > before.st_nlink:
        return True
    if made.st_mtime_ns % 1_000_000_000:
        return False  # Finer than SFTP sends: not a volume whose link count says nothing.
    count_means_nothing = _counts_no_links(old, new)
    # Looked at again: the probe took a few round trips. An old name that went is reported whatever the probe told.
    now = os.lstat(old)
    try:
        made = os.lstat(new)
    except FileNotFoundError:
        return False
    return count_means_nothing and _alike(before, now, made)


def _rename_no_clobber(old: str, new: str) -> None:
    """``os.rename`` by a hard link, which fails on a name in use where a rename replaces the file there.

    A folder or a symlink, which have no hard link here, the file itself under another case, and a file on a volume
    without hard links are renamed with os.rename.

    Once linked, the old name is removed only if it still names the file linked (``_linked``). On a volume that gives
    each name of a file its own inode, the two names cannot be compared by inode: the old name must report the inode
    it had before the link, both names the same size and time, and the new name more links than the file had before.
    When they fail that, or the new name went, neither is removed and the error gives both. Where only the link count
    fails, the volume may count no links (sshfs): a probe link made beside the old name and removed again tells, and
    the other checks then decide alone. A probe that cannot be removed stops the rename with both names left, and the
    error gives all three.

    When the old name cannot be removed, the new one is removed only if that was a refusal, which leaves the old name
    there. After any other error the old name may have gone (a network mount that lost the reply), so nothing more is
    removed and the error gives both names.
    """
    if os.path.islink(old) or os.path.isdir(old) or _same_entry(old, new):
        os.rename(old, new)
        return
    before = os.lstat(old)
    try:
        os.link(old, new)
    except OSError as e:
        if not no_hard_links(e):
            raise
        # A volume without hard links (FAT, many network shares): the rename rename_all checked, as before.
        os.rename(old, new)
        return
    try:
        linked = _linked(before, old, new)
    except FileNotFoundError:
        return  # The old name went in the meantime: the link is the rename.
    if not linked:
        # The new name holds the file as it was linked, unless it went; the old one, the file or what replaced it.
        # Neither can be removed.
        raise OSError(
            errno.EPERM, "The file changed during its rename; it may be left under both names", old, None, new
        )
    try:
        os.unlink(old)
    except FileNotFoundError:
        return  # Gone since the check: the link is the rename, and the new name may be the file's last.
    except OSError as e:
        if e.errno not in _REFUSALS:
            # A network mount can lose the reply of a removal the server made, and still show the old name from what it
            # keeps: the new name may be the file's last.
            raise OSError(e.errno, f"{e.strerror}; the file may be left under both names", old, None, new) from e
        # One file under both names would be uploaded twice.
        try:
            os.unlink(new)
        except OSError:
            raise OSError(e.errno, f"{e.strerror}; the file is left under both names", old, None, new) from e
        raise


def rename_all(renames: Sequence[Rename]) -> None:
    """Rename each pair in turn, its new path checked just before, so a path that already exists is never replaced.

    The file itself under another case is not in the way. A file created between the check and the rename is not
    replaced either: a file is renamed by a hard link, which fails on a name in use, then its old name is removed
    (``_rename_no_clobber``). A folder, a symlink, or a file on a volume without hard links is renamed with os.rename,
    which can still replace what appears at its new name in that moment; nothing else writes into the folder. On a
    volume that gives each name of a file its own inode (some FUSE filesystems, CIFS with noserverino), the two names
    are known to be one file by the old name's inode before the link, their size and time, and the new name's links
    (on one that counts no links, such as sshfs, without these: ``_linked`` says what can get past there).

    Raises:
        RenameStopped: A rename failed, or its new path was in use; the renames after it were not made.
    """
    for done, (old, new) in enumerate(renames):
        try:
            if os.path.lexists(new) and not _same_entry(old, new):
                raise FileExistsError(errno.EEXIST, "Another file already has the new name", new)
            _rename_no_clobber(old, new)
        except OSError as e:
            raise RenameStopped(e, renames[:done], (old, new), renames[done + 1 :]) from e


def rename_recorded(folder: str, renames: Sequence[Rename]) -> None:
    """``rename_all`` inside folder, keeping the record of the files salmon converted into it in step.

    On a stop, the record follows the renames that were made, so it never names a file that was renamed away.

    Raises:
        RenameStopped: As ``rename_all``.
    """
    # Local: the converter package imports the tagger.
    from salmon.converter.conversions import note_renamed

    try:
        rename_all(renames)
    except RenameStopped as e:
        note_renamed(folder, e.done)
        raise
    note_renamed(folder, renames)
