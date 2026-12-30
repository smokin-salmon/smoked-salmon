"""Read and change what salmon web's Settings page edits in config.toml: each tracker's session cookie and API key
(#1034), and the number of files processed at once (#1310).

Only those keys, written where they are with comments and layout kept (tomlkit). The whole edited text is read as a
start reads it before anything is written, so a save never leaves a config salmon would refuse. ``cfg`` is not
changed: a salmon web job reads them from the file when it starts (ADR 0008).
"""

import os
import re
import stat
import tempfile
import threading
import tomllib
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import asyncclick as click
import msgspec
import tomlkit
from tomlkit.items import String, StringType

from salmon.config import _parse_text, compat
from salmon.config.validations import Cfg, Upload

TRACKER_CODES = ("RED", "OPS", "DIC")
FILES_AT_ONCE = "simultaneous_threads"
# The header of the [upload] table, on a line of its own.
_UPLOAD_HEADER = re.compile(r"""^[ \t]*\[[ \t]*(?:upload|"upload"|'upload')[ \t]*\][ \t]*(?:#.*)?$""", re.MULTILINE)

# Saves run one at a time: each reads the file afresh, changes it and writes it back.
_saving = threading.Lock()
# Held while the file is written and while a job reads it as it starts: a file written in place is read before or
# after, never half of each. Not _saving, which a save holds while it checks every folder the config names.
_writing = threading.Lock()


class Credentials(msgspec.Struct, frozen=True):
    """A tracker's session cookie and API key, as the config gives them."""

    session: str = ""
    api_key: str | None = None


class JobConfig(msgspec.Struct, frozen=True):
    """What a salmon web job takes from the config as it starts, and keeps until it ends."""

    credentials: dict[str, Credentials]
    files_at_once: int


class CredentialsUpdate(msgspec.Struct, forbid_unknown_fields=True):
    """What a save changes: a key left out is kept, and an api_key of null or "" is removed."""

    session: str | msgspec.UnsetType = msgspec.UNSET
    api_key: str | None | msgspec.UnsetType = msgspec.UNSET


class ConfigEditError(click.ClickException):
    """The config could not be read, or the change could not be made. The message names the file."""


def _parsed(text: str, path: Path) -> Cfg:
    # The load gave its warnings once already: reading the file again gives none.
    try:
        with compat.quiet():
            return _parse_text(text, path)
    except (msgspec.MsgspecError, ValueError) as e:
        raise ConfigEditError(f"{path}: {e}") from None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigEditError(f"Could not read {path}: {e}") from None


def _read_parts[T](path: Path, parts: Callable[[dict[str, Any]], T]) -> T:
    """What `parts` takes from the config at ``path``, its old keys read as a start reads them.

    Only what `parts` checks is checked: a folder of the config that is offline (a library on a NAS) must fail no job.
    A save checks the whole file.

    Raises:
        ConfigEditError: If the file cannot be read, or `parts` refuses what it holds.
    """
    with _writing:
        text = _read(path)
    try:
        with compat.quiet():
            raw = msgspec.toml.decode(text)
            compat.apply(raw, path)
        return parts(raw)
    except (msgspec.MsgspecError, ValueError) as e:
        raise ConfigEditError(f"{path}: {e}") from None


def _credentials_in(raw: dict[str, Any]) -> dict[str, Credentials]:
    tables = raw.get("tracker", {})
    if not isinstance(tables, dict):
        raise ValueError("tracker must be a table")
    found: dict[str, Credentials] = {}
    for code in TRACKER_CODES:
        table = tables.get(code.lower())
        if table is not None:
            found[code] = msgspec.convert(table, type=Credentials)
    return found


def _files_at_once_in(raw: dict[str, Any]) -> int:
    upload = raw.get("upload", {})
    if not isinstance(upload, dict):
        raise ValueError("upload must be a table")
    # Through the schema, for its default and its check.
    alone = {key: value for key, value in upload.items() if key == FILES_AT_ONCE}
    return msgspec.convert({"upload": alone}, type=_UploadOnly).upload.simultaneous_threads


class _UploadOnly(msgspec.Struct):
    """The table with its name, for an error to say where the value is."""

    upload: Upload


def read_credentials(path: Path) -> dict[str, Credentials]:
    """Each tracker's credentials in the config at ``path``, by site code.

    Raises:
        ConfigEditError: If the file cannot be read, or its trackers' session or api_key would be refused.
    """
    return _read_parts(path, _credentials_in)


def read_files_at_once(path: Path) -> int:
    """The number of files processed at once in the config at ``path``, the default when it does not say.

    Raises:
        ConfigEditError: If the file cannot be read, or the number would be refused.
    """
    return _read_parts(path, _files_at_once_in)


def read_job_config(path: Path) -> JobConfig:
    """What a salmon web job reads from the config at ``path`` as it starts.

    Raises:
        ConfigEditError: See read_credentials and read_files_at_once.
    """
    return _read_parts(path, lambda raw: JobConfig(_credentials_in(raw), _files_at_once_in(raw)))


def writable(path: Path) -> bool:
    """Whether salmon may write the config file itself (not only the folder it is in).

    A file with no write bit set is read-only even to root, who may write it anyway (the Docker image runs as root):
    ``chmod a-w config.toml`` turns saving off. A file that is missing or cannot be stat'ed is not writable.
    """
    real = path.resolve()
    try:
        mode = real.stat().st_mode
    except OSError:
        return False
    no_write_bit = not mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    return not no_write_bit and os.access(real, os.W_OK)


def _string(old: object, value: str) -> String:
    """``value`` as a TOML string, in single quotes when the old value was and the new one allows it.

    A single-quoted string cannot hold a quote or a control character; a double-quoted one escapes them.
    """
    literal = isinstance(old, String) and old.type is StringType.SLL and "'" not in value and value.isprintable()
    return tomlkit.string(value, literal=literal)


def _document(text: str, path: Path) -> tomlkit.TOMLDocument:
    try:
        return tomlkit.parse(text)
    except ValueError as e:
        # Where the file is broken, never what it holds.
        raise ConfigEditError(f"{path}: {e}") from None


def _edited(text: str, path: Path, code: str, update: CredentialsUpdate) -> str:
    doc = _document(text, path)
    tracker = doc.get("tracker")
    table = tracker.get(code.lower()) if isinstance(tracker, dict) else None
    if not isinstance(table, dict):
        raise ConfigEditError(f"{code} is not in {path}: add [tracker.{code.lower()}] by hand and restart salmon web.")
    if update.session is not msgspec.UNSET:
        table["session"] = _string(table.get("session"), update.session)
    if update.api_key is not msgspec.UNSET:
        if update.api_key:
            table["api_key"] = _string(table.get("api_key"), update.api_key)
        elif "api_key" in table:
            del table["api_key"]
    # A start would leave the tracker out, with only a warning: refused here instead.
    if compat.has_no_login(code.lower(), table):
        raise ConfigEditError(
            f"{code} would have no session cookie and no API key, and salmon would leave it out: save a session "
            f"cookie for it first. {path} was not changed."
        )
    return tomlkit.dumps(doc)


def _with_files_at_once(text: str, path: Path, count: int) -> str:
    doc = _document(text, path)
    upload = doc.get("upload")
    if upload is None:
        doc["upload"] = upload = tomlkit.table()
    if not isinstance(upload, dict):
        raise ConfigEditError(f"{path}: upload must be a table")
    if FILES_AT_ONCE not in upload and (added := _under_the_header(text, count)) is not None:
        return added
    upload[FILES_AT_ONCE] = count
    return tomlkit.dumps(doc)


def _under_the_header(text: str, count: int) -> str | None:
    """The text with the number on a line of its own right under [upload], or None when that cannot be done.

    tomlkit adds a key at the end of its table, which is after the comment that heads the next section.
    """
    before = tomllib.loads(text)
    expected = {**before, "upload": {**before.get("upload", {}), FILES_AT_ONCE: count}}
    for header in _UPLOAD_HEADER.finditer(text):
        end = header.end()
        added = f"{text[:end]}\n{FILES_AT_ONCE} = {count}{text[end:]}"
        # A line that looks like the header may be part of a string: only the old config and the number will do.
        with suppress(tomllib.TOMLDecodeError):
            if tomllib.loads(added) == expected:
                return added
    return None


def _write(path: Path, text: str) -> None:
    """Write ``text`` to the file at ``path``: to a new file beside it with the old one's mode and owner, moved over it.

    A move cannot leave a file cut short if salmon stops part way. When the folder takes no new file, the owner cannot
    be kept or the move fails (a config bind-mounted on its own into a container), the file is written in place.

    Raises:
        OSError: If the new file or the file in place cannot be written (a full disk), the file being left as it was.
    """
    real = path.resolve()
    try:
        fd, temp = tempfile.mkstemp(dir=real.parent, prefix=".config.toml.")
    except PermissionError:
        _write_in_place(real, text)
        return
    try:
        moved = _replace(real, fd, temp, text)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)
    if not moved:
        _write_in_place(real, text)


def _replace(real: Path, fd: int, temp: str, text: str) -> bool:
    """Write ``text`` to the new file ``temp`` (open as ``fd``) with ``real``'s mode and owner, and move it over it.

    Returns:
        False, nothing changed, when the owner cannot be kept or the move fails: the caller writes in place.
    """
    st = real.stat()
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), stat.S_IMODE(st.st_mode))
        if hasattr(os, "fchown"):
            try:
                os.fchown(f.fileno(), st.st_uid, st.st_gid)
            except PermissionError:
                # Moved over theirs, salmon's file would make the config salmon's (root's, in the Docker image).
                return False
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(temp, real)
    except OSError:
        return False
    return True


def _write_in_place(real: Path, text: str) -> None:
    """Write ``text`` over the file ``real``, for a file that cannot be replaced.

    The file first grows to the new text's length, padded with spaces TOML ignores, so a full disk fails before the
    old text is touched. If writing over it fails all the same (a copy-on-write filesystem needs new blocks even to
    write over old ones), the old text is put back.

    Raises:
        ConfigEditError: If the old text could not be put back either: the file may be cut short.
    """
    new = text.encode("utf-8")
    old = real.read_bytes()
    fd = os.open(real, os.O_RDWR)
    try:
        try:
            _write_at(fd, len(old), b" " * (len(new) - len(old)))
            os.fsync(fd)
        except OSError:
            os.ftruncate(fd, len(old))
            raise
        try:
            _write_at(fd, 0, new)
            os.ftruncate(fd, len(new))
            os.fsync(fd)
        except OSError as e:
            try:
                _write_at(fd, 0, old)
                os.ftruncate(fd, len(old))
            except OSError:
                raise ConfigEditError(
                    f"Could not write {real}, and it may now be cut short: {e}. Check it by hand before salmon "
                    "restarts."
                ) from None
            raise
    finally:
        os.close(fd)


def _write_at(fd: int, offset: int, data: bytes) -> None:
    os.lseek(fd, offset, os.SEEK_SET)
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _save(path: Path, edited: Callable[[str], str]) -> None:
    """Write the config at ``path`` as `edited` changes its text, once a start would take it.

    Raises:
        ConfigEditError: If the file cannot be read or written, or would be refused once changed. The file is then left
            as it was, unless the message says it may be cut short (written in place, see ``_write_in_place``).
    """
    with _saving:
        if not writable(path):
            raise ConfigEditError(f"salmon cannot write {path}: edit it by hand.")
        text = edited(_read(path))
        _parsed(text, path)
        try:
            with _writing:
                _write(path, text)
        except OSError as e:
            raise ConfigEditError(f"Could not write {path}: {e}. Edit it by hand.") from None


def update_credentials(path: Path, code: str, update: CredentialsUpdate) -> None:
    """Change tracker ``code``'s session cookie and/or API key in the config at ``path``.

    Raises:
        ConfigEditError: If the file has no table for the tracker, or see ``_save``.
    """
    _save(path, lambda text: _edited(text, path, code, update))


def update_files_at_once(path: Path, count: int) -> None:
    """Change the number of files processed at once in the config at ``path``: only that key, added when not set.

    Raises:
        ConfigEditError: See ``_save``.
    """
    _save(path, lambda text: _with_files_at_once(text, path, count))
