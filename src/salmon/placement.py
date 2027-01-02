"""Putting an album folder into a tracker's download_directory: hardlinked or copied, whole or not at all (#1056).

The tagger and the uploader both use it, so it imports neither.

A folder is built in a hidden folder beside its destination and renamed into place. A folder already at the
destination is never replaced or merged into: the placement is refused, and the user moves it away or uploads from it.
Whether a link can be made is os.link's answer: st_dev is only a fast check before it, as two bind mounts of one
filesystem have the same st_dev and take no link between them.

A Ctrl-C, or salmon web's Cancel, only cancels the task, which takes effect where the task next waits. Nothing here
waits by itself (a question at the terminal and a copy don't), so there is a checkpoint before each step that copies
or moves a folder into place, and once a placement has ended.
"""

import errno
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

import anyio.lowlevel
import asyncclick as click

from salmon import cfg, dryrun, interaction
from salmon.common.files import same_folder
from salmon.config.validations import holds
from salmon.errors import UploadError
from salmon.hardlinks import cannot_link

if TYPE_CHECKING:
    from salmon.converter.conversions import PlacedRecord

# Hidden, so neither salmon web's picker nor a torrent client's watcher takes a folder being built for an album.
BUILDING_PREFIX = ".salmon-placing-"
SHARED_NOTE = " (it shares files with another folder through a hardlink or symlink: a torrent may seed from it)"

Ignore = Callable[[str, list[str]], Iterable[str]]


class PlacementError(UploadError):
    """The folder could not be made."""


class PlacementDeclined(PlacementError):
    """The folder was not made: the user declined the copy, a folder is there already, or none may be made there.

    Attributes:
        kept: It is refused for a folder this run works from, such as the album it started from.
    """

    def __init__(self, message: str, *, kept: bool = False) -> None:
        super().__init__(message)
        self.kept = kept


class _LinksUnavailable(Exception):
    """Not an OSError: copytree would collect one and go on (and lose its errno)."""


def ensure_directory(folder: str) -> None:
    """mkdir -p, saying so when it creates. Nothing in a dry run."""
    if dryrun.active() or os.path.isdir(folder):
        return
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as error:
        raise PlacementError(f"Could not create {folder}: {error}") from error
    click.secho(f"Created {folder}.", fg="cyan")


def data_directory_refusal(path: str) -> str | None:
    """Why path must never be replaced or made, when it is or holds a data directory of a config with per-tracker
    ones."""
    if cfg.per_tracker_directories() and (folder := cfg.data_directory_inside(path)) is not None:
        return f"it is or holds {folder}, which is a download_directory"
    return None


def never_placed(dest: str) -> str | None:
    """Why no folder may be made at dest, or None. Checked whether or not it exists yet."""
    # Also for a path not there: a symlinked parent can lead into a library.
    if cfg.directory.protects(dest):
        return "it is in library_dirs, or holds one"
    return data_directory_refusal(dest)


def creation_refusal(folder: str) -> str | None:
    """Why salmon could not make a folder in folder, made first when it is not there, or None. Read from the folder,
    or the nearest one above it that is there: asked before a run sends anything for a placement in it, which itself
    fails only once its requests have gone."""
    nearest = os.path.abspath(folder)
    # Not there either when salmon may not look in its parent: the parent is the one it then can't write in.
    while not os.path.lexists(nearest) and (parent := os.path.dirname(nearest)) != nearest:
        nearest = parent
    if not os.path.isdir(nearest):
        return f"{nearest} is not a folder"
    # A folder is made in it (by os.makedirs, or tempfile.mkdtemp to build in), which takes both.
    if not os.access(nearest, os.W_OK | os.X_OK):
        return f"salmon may not write in {nearest}"
    return None


def exists_refusal(dest: str) -> str:
    """What a placement says of a folder already at dest, which it never replaces."""
    return (
        f"Not using {dest}: a folder is there already, and salmon never replaces one. Move it away and run again, "
        "or upload from it."
    )


def overlap(dest: str, *folders: str) -> str | None:
    """Why dest must not be made for being, holding or being inside one of folders, or None."""
    for folder in folders:
        if holds(dest, folder):
            return f"it is or holds {folder}, which this run works from"
        if holds(folder, dest):
            return f"it is inside {folder}, which this run works from"
    return None


def only(src: str, files: Collection[str]) -> Ignore:
    """copytree's ignore for a copy of the folder src that holds only files, by path in it ("CD1/01.flac"), and the
    folders they are in."""
    wanted = set(files)
    wanted |= {name.rsplit("/", depth)[0] for name in files for depth in range(1, name.count("/") + 1)}

    def ignore(folder: str, names: list[str]) -> list[str]:
        relative = os.path.relpath(folder, src)
        prefix = "" if relative == os.curdir else f"{relative.replace(os.sep, '/')}/"
        return [name for name in names if f"{prefix}{name}" not in wanted]

    return ignore


def destination(src: str, code: str) -> str | None:
    """Where tracker `code`'s copy of the folder src goes, or None when the tracker uses src itself."""
    if not cfg.per_tracker_directories():
        return None
    dest = os.path.join(cfg.download_directory_for(code), os.path.basename(os.path.normpath(src)))
    return None if same_folder(src, dest) else dest


async def place_folder(src: str, dest: str, *, ignore: Ignore | None = None) -> None:
    """Make dest from src whole or not at all, its conversion record included: src's, or none. A folder already at
    dest is never replaced. The caller has a checkpoint once it has done what goes with the new folder.

    Raises:
        PlacementDeclined: dest must not be made, a folder is there already, or a copy was declined.
        PlacementError: It could not be made.
    """
    dryrun.refuse(f"put {src} at {dest}")
    _refuse(src, dest)
    await anyio.lowlevel.checkpoint()  # A run cancelled before it builds anything stops here
    parent = os.path.dirname(dest) or os.curdir
    ensure_directory(parent)
    try:
        with _building_in(parent) as temp:
            built = os.path.join(temp, os.path.basename(dest))
            linked = await _build(src, built, dest, ignore)
            # The last point where a cancellation stops the placement.
            await anyio.lowlevel.checkpoint()
            _move_into_place(src, built, dest)
    except OSError as error:  # shutil.Error is one
        raise PlacementError(f"Could not make {dest} from {src}: {_reason(error)}") from error
    click.secho(f"{'Hardlinked' if linked else 'Copied'} folder to '{dest}'.", fg="yellow")


def move_folder(src: str, dest: str, *held: str) -> str | None:
    """Move the folder src to dest by a rename, which only one filesystem takes, never over a folder already there.

    Args:
        held: Folders dest must not be, hold or be inside (see overlap), as for a placement.

    Returns:
        None once it is moved, else why it was not: src is then as it was.
    """
    if (reason := never_placed(dest) or overlap(dest, *held)) is not None:
        return reason
    try:
        ensure_directory(os.path.dirname(dest))
    except PlacementError as error:
        return str(error)
    # Nothing is awaited from here to the rename, which on POSIX silently replaces an empty folder.
    if os.path.lexists(dest):
        return "a folder is there already"
    try:
        _move(src, dest)
    except OSError as error:
        # EXDEV: another filesystem, or another bind mount of the same one, which st_dev can't tell apart.
        return "it is on another filesystem" if error.errno == errno.EXDEV else str(error)
    return None


def _refuse(src: str, dest: str) -> None:
    if (reason := never_placed(dest) or overlap(dest, src)) is not None:
        raise PlacementDeclined(f"Not putting {src} at {dest}: {reason}.")
    # Also just before the rename, which on POSIX silently replaces an empty folder.
    if os.path.lexists(dest):
        raise PlacementDeclined(exists_refusal(dest))


def _reason(error: OSError) -> str:
    """What went wrong: for copytree, which collects an error per file, the first and how many more."""
    failures = error.args[0] if isinstance(error, shutil.Error) and error.args else None
    if not isinstance(failures, list) or not failures:
        return str(error)
    more = f" (and {len(failures) - 1} more)" if len(failures) > 1 else ""
    return f"{failures[0][-1]}{more}"


@contextmanager
def _building_in(parent: str) -> Iterator[str]:
    """A folder to build in, removed however the block ends. mkdtemp's is 0700: the album is made inside it."""
    temp = tempfile.mkdtemp(prefix=BUILDING_PREFIX, dir=parent)
    try:
        yield temp
    finally:
        removed, reason = False, "salmon was stopped"
        try:
            _remove_folder(temp)
            removed = True
        except OSError as error:
            reason = str(error)
        finally:  # An interrupt too: the name is hidden
            if not removed:
                click.secho(f"Could not remove {temp}: {reason}", fg="yellow")


def _remove_folder(path: str) -> None:
    """Remove a folder salmon was building. An album's read-only folders are copied read-only, so they are made
    writable first."""
    try:
        os.lstat(path)  # Not isdir, which takes one it can't look at for none
    except FileNotFoundError:
        return
    _make_writable(path)
    shutil.rmtree(path)


def _make_writable(folder: str) -> None:
    """Give the owner write permission on folder and each real folder in it, adding to the mode it has.

    Never on a file, which may be a link to another album's, and never through a symlink or junction: os.chmod
    follows one, so it would change the folder it leads to, a library's included.
    """
    if os.path.islink(folder) or os.path.isjunction(folder):
        return
    with suppress(OSError):
        mode = stat.S_IMODE(os.lstat(folder).st_mode)
        if mode & stat.S_IRWXU != stat.S_IRWXU:
            os.chmod(folder, mode | stat.S_IRWXU)
    try:
        with os.scandir(folder) as entries:
            inside = [entry.path for entry in entries if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return  # The removal says what it can't remove
    for path in inside:
        _make_writable(path)


def _link(src: str, dst: str) -> None:
    try:
        os.link(os.path.realpath(src), dst)  # A link to the file, never to a symlink
    except OSError as error:
        if cannot_link(error):
            raise _LinksUnavailable(error.strerror or str(error)) from error
        raise


async def _build(src: str, built: str, dest: str, ignore: Ignore | None) -> bool:
    """Build the copy of src at built. Returns whether it is hardlinked."""
    if cfg.directory.hardlinks and not _reaches_library(src):
        try:
            if os.stat(src).st_dev != os.stat(os.path.dirname(built)).st_dev:
                raise _LinksUnavailable("they are on different filesystems")
            shutil.copytree(src, built, copy_function=_link, ignore=ignore)
            return True
        except _LinksUnavailable as why:
            # The links made so far go before the question, and before the copy: copy2 onto one is SameFileError.
            _remove_folder(built)
            await _agree_to_copy(src, dest, str(why), ignore)
            await anyio.lowlevel.checkpoint()
    shutil.copytree(src, built, copy_function=shutil.copy2, ignore=ignore)
    return False


def _reaches_library(src: str) -> bool:
    """Whether a link to a file of src could lead into a library: a tag write through it would change the album."""
    if not cfg.directory.library_dirs:
        return False
    if cfg.directory.protects(src):
        return True
    seen: set[str] = set()
    # As copytree goes: into linked folders too.
    for root, folders, files in os.walk(src, followlinks=True):
        if (real := os.path.realpath(root)) in seen:
            folders.clear()
            continue
        seen.add(real)
        if cfg.directory.is_library_path(root):
            return True
        for name in files:
            file = os.path.join(root, name)
            if os.path.islink(file) and cfg.directory.is_library_path(file):
                return True
    return False


async def _agree_to_copy(src: str, dest: str, why: str, ignore: Ignore | None = None) -> None:
    size = 0
    for root, folders, files in os.walk(src):
        # What the copy leaves out is not counted.
        left_out = set(ignore(root, [*folders, *files])) if ignore is not None else set()
        folders[:] = [name for name in folders if name not in left_out]
        for name in files:
            if name in left_out:
                continue
            with suppress(OSError):  # Only the question's figure: the copy reports what it can't read
                size += os.path.getsize(os.path.join(root, name))
    album = f"{src} ({size / 1e6:.0f} MB)"
    if await interaction.assume_defaults():
        click.secho(f"-yyy: copying {album} to {dest}, as it can't be hardlinked there ({why}).", fg="yellow")
        return
    if not await interaction.confirm(
        click.style(f"{album} can't be hardlinked to {dest} ({why}). Copy instead?", fg="magenta", bold=True),
        default=True,
        labels=("Copy", "Don't copy"),
    ):
        raise PlacementDeclined(f"Not copying {src} to {dest}.")


def _move_into_place(src: str, built: str, dest: str) -> None:
    """Rename the finished folder to dest and give it src's conversion record. An error or a Ctrl-C in either is
    undone as far as it can be. A kill can leave a folder without its record, never with another's.

    Nothing is awaited from the checks to the rename: another job or program may have made dest while a question
    waited or the copy was made, so they are made again here.
    """
    _refuse(src, dest)
    # Imported here: the converter package imports the tagger, which imports this module.
    from salmon.converter.conversions import PlacedRecord

    new = os.lstat(built)
    record = PlacedRecord(src, dest)
    try:
        # Before the folder moves in: whatever then stops it, it has no record of a folder since gone.
        record.clear_stale()
        _move(built, dest)
        # Last, as it changes nothing when it fails.
        record.copy_in()
    except BaseException:
        # A Ctrl-C too, which can come as a rename returns: what is undone is read from the disk.
        _undo(built, dest, new, record)
        raise


def _move(folder: str, to: str) -> None:
    """Rename a folder into another parent, which takes write permission on the folder itself."""
    mode = stat.S_IMODE(os.lstat(folder).st_mode)
    read_only = not mode & stat.S_IWUSR
    if read_only:
        os.chmod(folder, mode | stat.S_IWUSR)
    try:
        os.rename(folder, to)
    finally:
        if read_only:
            with suppress(OSError):
                os.chmod(folder if os.path.lexists(folder) else to, mode)


def _undo(built: str, dest: str, new: os.stat_result, record: "PlacedRecord") -> None:
    """Take the new folder out of dest, as far as it got there, and its record with it."""
    try:
        record.withdraw()  # First, so that no folder at dest's name is left with src's record
        if os.path.lexists(dest) and os.path.samestat(os.lstat(dest), new):
            _move(dest, built)  # Removed with the folder it was built in
    except OSError as error:
        click.secho(f"Could not undo the placement at {dest}: {error}", fg="red")


def links_in(path: str) -> Iterator[str]:
    """path if it is a symlink or junction, else each one below it, following none."""
    if os.path.islink(path) or os.path.isjunction(path):
        yield path
        return
    for root, folders, files in os.walk(path):
        below = [os.path.join(root, name) for name in (*folders, *files)]
        yield from (entry for entry in below if os.path.islink(entry) or os.path.isjunction(entry))
        folders[:] = [name for name in folders if not os.path.isjunction(os.path.join(root, name))]


class PlacedFolders:
    """What one run placed, and what it must never be placed over."""

    def __init__(self, *keep: str) -> None:
        """
        Args:
            keep: The folders the run works from: its source, the album given, the first folder.
        """
        self._keep = keep
        self._skipped: list[str] = []  # The destinations a tracker was skipped over, whatever the reason
        self._made: dict[str, str] = {}  # Each folder the run made, and the one it was made from
        self._made_with: dict[str, frozenset[str] | None] = {}  # The files each holds of its source; None: all
        self._conversion_dirs: dict[tuple[str, str], str] = {}
        # Conversions by path: those the run made, or began to, that pre_torrent is not done with, and those it is.
        # One made again is in both.
        self.converted: set[str] = set()
        self.scripted: set[str] = set()
        # The conversions uploaded for a source torrent's files (cross-upload, same-tracker), by path: those files.
        self.uploaded_for: dict[str, frozenset[str]] = {}

    def keep(self, *folders: str) -> None:
        """Add folders the run works from, once it knows them."""
        self._keep += folders

    def moved(self, old: str, new: str) -> None:
        """Follow a folder the run works from to the name it was moved to (see move_folder)."""
        self._keep = tuple(new if folder == old else folder for folder in self._keep)

    def held(self) -> tuple[str, ...]:
        """The folders nothing may be made over or deleted: those the run works from, and those it made."""
        return (*self._keep, *self._made)

    def skipped_over(self, folder: str) -> str | None:
        """A destination a tracker was skipped over that needs folder, or None: it is or holds it, or is or holds a
        link into it, which would lead nowhere without it. Read as they are now.

        A data directory is never walked for links: it may hold every album of a tracker.
        """
        for dest in self._skipped:
            if holds(dest, folder):
                return dest
            # Not through a whole data directory: a link in one is as any other symlink to the album (see the README).
            if data_directory_refusal(dest) is None and any(
                holds(folder, os.path.realpath(link)) for link in links_in(dest)
            ):
                return dest
        return None

    async def place(self, src: str, code: str, *, files: Collection[str] | None = None) -> str:
        """The folder tracker `code` uploads and seeds src from, made if it is not there.

        Args:
            files: The only files of src it holds, by path in src ("CD1/01.flac"); None: all of them.

        Raises:
            PlacementDeclined: It was declined, a folder is there already, or none may be made there.
            PlacementError: It could not be made.
        """
        if (dest := destination(src, code)) is None:
            return src
        if dryrun.active():
            if os.path.lexists(dest):
                dryrun.say(f"{dest} exists: a real run would not use it, as salmon never replaces a folder.")
            return src
        for made, made_from in self._made.items():
            if same_folder(made, dest):
                if made_from != src:
                    raise PlacementDeclined(f"Not using {dest}: this run made it, from another folder.")
                if self._made_with.get(made) != (None if files is None else frozenset(files)):
                    # Two torrents of one folder that list different files of it (#1232).
                    raise PlacementDeclined(f"Not using {dest}: this run made it with other files of {src}.")
                # The same string each time: the seedbox tasks and remove_local_after_copy go by it.
                return made
        try:
            await self._make(src, dest, files)
        except (OSError, PlacementError) as error:
            self._skipped.append(dest)
            await anyio.lowlevel.checkpoint()  # A cancelled run doesn't go on to the next tracker
            if isinstance(error, PlacementError):
                raise
            raise PlacementError(f"Could not make {dest} from {src}: {error}") from error
        await anyio.lowlevel.checkpoint()  # A run cancelled meanwhile doesn't upload from it
        return dest

    async def _make(self, src: str, dest: str, files: Collection[str] | None) -> None:
        # Imported here: salmon.webui.jobs imports modules that import this one.
        from salmon.webui.jobs import claim_folder

        if (reason := never_placed(dest)) is not None:
            raise PlacementDeclined(f"Not using {dest}: {reason}.")
        if (reason := overlap(dest, src, *self._keep, *self._made)) is not None:
            raise PlacementDeclined(f"Not using {dest}: {reason}.", kept=True)
        if (holder := await claim_folder(dest)) is not None:
            raise PlacementDeclined(f"Not using {dest}: another job works on it ({holder}).")
        await place_folder(src, dest, ignore=None if files is None else only(src, files))
        self._made[dest] = src
        self._made_with[dest] = None if files is None else frozenset(files)

    def conversion_dir(self, album: str, kind: str, code: str) -> str:
        """Where tracker `code`'s conversion of album is made: where this run made that kind, else its directory."""
        if not cfg.per_tracker_directories():
            return cfg.directory.download_directory
        # Without trailing separators, as made_conversion's dirname gives it to the later trackers: the seedbox tasks
        # and remove_local_after_copy go by the conversion's path string.
        own = os.path.dirname(os.path.join(cfg.download_directory_for(code), ""))
        return self._conversion_dirs.get((album, kind)) or own

    def made_conversion(self, album: str, kind: str, folder: str) -> None:
        """Note a conversion the run made, which later trackers are placed from and which nothing is placed over."""
        if not cfg.per_tracker_directories():
            return
        self._made[folder] = folder
        self._conversion_dirs.setdefault((album, kind), os.path.dirname(folder))
