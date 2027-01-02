"""Remember what each converted folder was made from, so a later upload can describe the conversion.

The record is only a hint for the description: it never changes the format, bitrate or media of an upload. It also
lists the audio files the converter wrote, kept in step with the renames salmon makes in the folder afterwards, so a
converter finding its own output again knows it for complete whatever the folder check made of its names, and a
fingerprint of each source track, so it knows the output for out of date once a track is retagged.
"""

import contextlib
import hashlib
import json
import os
import shutil
import tempfile
import threading
from collections.abc import Collection, Iterable, Iterator, Sequence
from typing import Any

import asyncclick as click
from mutagen import MutagenError
from mutagen.flac import FLAC, VCFLACDict

from salmon import cfg, dryrun
from salmon.common.constants import LOSSY_EXTENSIONS
from salmon.common.dsd import DSD_EXTENSIONS
from salmon.common.files import is_apple_double
from salmon.containment import is_within
from salmon.errors import UploadError

# One hidden directory per parent with one file per converted folder: never inside the album, never shared by writers.
REGISTRY_DIR = ".salmon-conversions"
KINDS = {"downconvert", "transcode"}
# What a conversion's description names as its source when the uploader's files are not the torrent's (#1231).
OWN_FLAC = "the uploader's own FLAC of this release"


def described_source(url: str | None) -> str:
    """What a conversion's description names as its source: the torrent at url, or the uploader's own FLAC for None.

    None when the conversion is made from files that are not that torrent's, whatever edition it is filed under.
    """
    return OWN_FLAC if url is None else url


def refuse_lossy_or_dsd(path: str, files: Collection[str] | None, *, verb: str) -> None:
    """Stop a conversion of a folder holding a lossy or DSD file: only FLAC is converted, and another audio file would
    be copied into the output as it is.

    Args:
        path: The folder to convert.
        files: The only files of the folder checked, by path in it: a cross-upload's source torrent's. None: all.
        verb: What salmon does with FLAC only, as the DSD message says it: "converts" or "transcodes".

    Raises:
        click.Abort: If a lossy or DSD file is found in the folder.
    """
    for root, _, names in os.walk(path):
        for f in names:
            if files is not None and os.path.relpath(os.path.join(root, f), path).replace(os.sep, "/") not in files:
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in LOSSY_EXTENSIONS and not is_apple_double(f):
                click.secho(f"A lossy file was found in the folder ({f}).", fg="red")
                raise click.Abort
            if ext in DSD_EXTENSIONS and not is_apple_double(f):
                click.secho(f"A DSD file was found in the folder ({f}): salmon {verb} FLAC only.", fg="red")
                raise click.Abort


def _sidecar(folder: str) -> str:
    folder = os.path.abspath(folder)
    return os.path.join(os.path.dirname(folder), REGISTRY_DIR, os.path.basename(folder) + ".json")


def _inside_scratch(path: str) -> bool:
    """Whether path is inside the scratch directory of the dry run upload that is running."""
    try:
        scratch = os.path.realpath(dryrun.scratch_dir())
    except RuntimeError:
        return False
    return is_within(os.path.realpath(path), scratch)


# Each live run directory holding a copy of an album, and the album folder the user gave.
_COPIED_FROM: dict[str, str] = {}


@contextlib.contextmanager
def copies_of(original: str, run_dir: str) -> Iterator[None]:
    """While a run works on a copy of original in run_dir, conversions made from the copy are of original."""
    key = os.path.realpath(run_dir)
    _COPIED_FROM[key] = os.path.abspath(original)
    try:
        yield
    finally:
        _COPIED_FROM.pop(key, None)


def source_of(path: str) -> str:
    """The album folder a conversion of path is of: the one the user gave, when path is a run's copy of it.

    A run directory is made afresh each run and removed after, so a later run knows a conversion by this name.
    """
    real = os.path.realpath(path)
    for run_dir, original in list(_COPIED_FROM.items()):
        if is_within(real, run_dir):
            return original
    return path


def record_conversion(output: str, **facts: Any) -> None:
    """Note how `output` was produced: its source folder plus the converter's settings, and the files it wrote.

    Nothing is written into a library_dirs entry, nor, in a dry run, outside the run's scratch directory.
    """
    sidecar = _sidecar(output)
    record_dir = os.path.dirname(sidecar)
    # Both: the record directory (a symlink may lead it into a library) and its parent, which may hold one.
    if cfg.directory.protects(record_dir) or cfg.directory.protects(os.path.dirname(record_dir)):
        click.secho(f"Not recording how {os.path.basename(output)} was made: library_dirs is there.", fg="yellow")
        return
    if dryrun.active() and not _inside_scratch(record_dir):
        return
    # The record names its folder, so one that ends up under another folder's name is recognised as foreign.
    facts = {**facts, "output": os.path.basename(os.path.abspath(output))}
    os.makedirs(record_dir, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=record_dir, prefix=os.path.basename(sidecar), suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            json.dump(facts, fh, indent=2, sort_keys=True)
        os.replace(temp, sidecar)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temp)
        raise


def conversion_of(folder: str) -> dict[str, Any] | None:
    """The recorded facts for a folder a converter produced; None when there are none or they are unusable."""
    return _read(folder, quiet=False)


def _read(folder: str, *, quiet: bool) -> dict[str, Any] | None:
    try:
        with open(_sidecar(folder), encoding="utf-8") as fh:
            data = json.load(fh)
    # Only these two mean "not converted"; any other OSError must reach the caller, since a folder
    # whose record cannot be read still owes the site a description.
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError):
        if not quiet:
            click.secho(f"Ignoring an unreadable conversion record for {os.path.basename(folder)}.", fg="yellow")
        return None
    if not _usable(data, folder):
        if not quiet:
            click.secho(f"Ignoring a conversion record that does not fit {os.path.basename(folder)}.", fg="yellow")
        return None
    return data


def recorded_files(record: dict[str, Any]) -> dict[str, str] | None:
    """The audio files a conversion wrote, as recorded: each one's path in the folder, by its source file's path.

    Both paths are relative to their folders. None for a record from before salmon kept them, or one whose entries
    are not relative paths.
    """
    files = record.get("files")
    if not isinstance(files, dict) or not all(_relative(path) for item in files.items() for path in item):
        return None
    return files


def source_fingerprints(folder: str, names: Iterable[str]) -> dict[str, str]:
    """The fingerprint of each source FLAC a conversion is made from, by its path in folder."""
    return {name: _fingerprint(os.path.join(folder, name)) for name in sorted(names)}


def changed_sources(folder: str, record: dict[str, Any]) -> list[str]:
    """The sources a record has fingerprints of that changed or went since, in order; none for a record without them."""
    recorded = record.get("source_fingerprints")
    if not isinstance(recorded, dict) or not all(_relative(name) for name in recorded):
        return []
    return sorted(
        name for name, fingerprint in recorded.items() if _fingerprint(os.path.join(folder, name)) != fingerprint
    )


def changed_tracks(changed: Sequence[str]) -> str:
    """The changed_sources of a record, in words."""
    if len(changed) == 1:
        return "one of its tracks changed or was renamed"
    return f"{len(changed)} of its tracks changed or were renamed"


def _stream(info: Any) -> tuple[int, int, int, int]:
    """What a FLAC's STREAMINFO says of its audio: its MD5 (0 when unset), length, sample rate and bit depth."""
    return info.md5_signature, info.total_samples, info.sample_rate, info.bits_per_sample


def audio_identity(path: str) -> tuple[int, int, int, int] | None:
    """A FLAC's audio as its STREAMINFO tells it (see _stream), whatever its name and tags.

    None for a file that cannot be read, or whose encoder left the MD5 unset: its audio cannot be told apart then.
    """
    try:
        stream = _stream(FLAC(path).info)
    except (OSError, MutagenError):
        return None
    return stream if stream[0] else None


def _fingerprint(path: str) -> str:
    """What a conversion takes from a FLAC: its audio (STREAMINFO's MD5, sample rate and depth), tags and pictures.

    A retag or a new picture changes it; a copy or a touch does not, nor does a re-encode of the same audio and tags,
    unless the encoder left the MD5 unset: the file's bytes then stand for its audio, and a re-encode changes them.
    "" for a file that cannot be read, so one that becomes readable, or goes, counts as changed.
    """
    try:
        audio = FLAC(path)
        md5, total_samples, sample_rate, bits = _stream(audio.info)
        # The MD5 covers the samples, not their rate, nor their depth past 16 bits (17 to 24 pack alike).
        digest = hashlib.sha256(f"{md5:032x} {total_samples} {sample_rate} {bits}".encode())
        if not md5:
            # FLAC lets the encoder leave the MD5 unset: the file itself stands for its audio then.
            with open(path, "rb") as fh:
                digest.update(hashlib.file_digest(fh, "sha256").digest())
    except (OSError, MutagenError):
        return ""
    comments = audio.tags if isinstance(audio.tags, VCFLACDict) else []
    # By key only: a key's values keep their order, which the MP3's frame keeps ("A/B" is not "B/A").
    for key, value in sorted(comments, key=lambda item: item[0].lower()):
        # Length-prefixed: a value holding "\0" cannot read as two entries.
        entry = f"{key.lower()}={value}".encode()
        digest.update(len(entry).to_bytes(4, "big") + entry)
    for picture in audio.pictures:
        digest.update(b"\0" + picture.write())
    return digest.hexdigest()


def missing_files(folder: str, record: dict[str, Any]) -> list[str] | None:
    """The recorded audio files that are not in folder, in order; None when the record does not list them."""
    files = recorded_files(record)
    if files is None:
        return None
    return sorted(path for path in set(files.values()) if not os.path.isfile(os.path.join(folder, path)))


def note_renamed(folder: str, renames: Sequence[tuple[str, str]]) -> None:
    """Keep the record of a converted folder in step with renames salmon made inside it, in the order made.

    Each rename is the path of a file or sub-folder of folder before and after it. Nothing happens to a folder
    without a record, or with one that does not list its files.
    """
    record = _read(folder, quiet=True) if renames else None
    files = None if record is None else recorded_files(record)
    if record is None or files is None:
        return
    renamed = dict(files)
    for old, new in renames:
        old_rel, new_rel = os.path.relpath(old, folder), os.path.relpath(new, folder)
        for source, path in renamed.items():
            if path == old_rel:
                renamed[source] = new_rel
            elif path.startswith(old_rel + os.sep):
                renamed[source] = new_rel + path[len(old_rel) :]
    if renamed != files:
        record_conversion(folder, **{**_without_output(record), "files": renamed})


def _without_output(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "output"}


def _relative(path: Any) -> bool:
    """Whether path names something inside a folder: a relative path that never goes up a level."""
    if not isinstance(path, str) or not path or os.path.isabs(path):
        return False
    return os.pardir not in path.replace("\\", "/").split("/")


def carry_conversion(old: str, new: str) -> None:
    """Hand a renamed or copied folder's record to its new name; the old record goes once the old folder has."""
    facts = conversion_of(old)
    if facts is None or os.path.abspath(old) == os.path.abspath(new):
        return
    record_conversion(new, **_without_output(facts))
    if not os.path.isdir(old):
        forget_conversion(old)


def copy_record(old: str, new: str) -> None:
    """Make the record of new, a folder just copied from old, old's: none if old has none, whatever was left there.

    Raises:
        OSError: old's record could not be read, or new's could not be written or removed. new's is then as it was.
    """
    facts = conversion_of(old)
    if facts is None:
        _remove_record(new)
    else:
        record_conversion(new, **_without_output(facts))


class PlacedRecord:
    """The record of the folder a placement puts at dest, a copy of src: at no moment is it another folder's.

    No folder is at dest, so a record there is stale: it is cleared before the new folder moves in, and src's is
    written once it is in. An undo withdraws it before the folder moves out. So a kill between two steps leaves no
    record, never a false one.

    Where both names lead to one record (record folders linked together), that is src's and stays as it is.
    """

    def __init__(self, src: str, dest: str) -> None:
        self._src, self._dest = src, dest
        self._writing = False
        self._shared = False
        with contextlib.suppress(OSError):  # None there, so none shared
            self._shared = os.path.samefile(_sidecar(src), _sidecar(dest))

    def clear_stale(self) -> None:
        if not self._shared:
            _remove_record(self._dest)

    def copy_in(self) -> None:
        if self._shared:
            return
        self._writing = True  # First: an interrupt can come as the write returns
        copy_record(self._src, self._dest)

    def withdraw(self) -> None:
        # Only one there: removing none fails where the record folder can't be made, which is what stopped the write.
        if self._writing and os.path.lexists(_sidecar(self._dest)):
            _remove_record(self._dest)


# Folders removed_if_unfinished is filling. salmon web runs each job in a thread of its own, hence the lock.
# A list, one entry per writer: a failing one frees the name before taking its entry off, and another may take it.
_being_written: list[str] = []
_being_written_lock = threading.Lock()


def refuse_if_being_written(folder: str) -> None:
    """Refuse a folder a conversion is still writing: that one removes it when it fails, and would then remove
    whatever had been put in its place.

    Raises:
        UploadError: another salmon web job, say, is writing folder.
    """
    with _being_written_lock:
        _refuse_if_being_written(folder)


def remove_unless_being_written(folder: str) -> None:
    """Delete folder, unless refuse_if_being_written refuses it.

    Raises:
        UploadError: folder is being written.
    """
    with _being_written_lock:  # Held over the delete: nothing starts to write it in between.
        _refuse_if_being_written(folder)
        shutil.rmtree(folder)


def _refuse_if_being_written(folder: str) -> None:
    for written in _being_written:
        with contextlib.suppress(OSError):  # Removed just now.
            if os.path.samefile(written, folder):
                raise UploadError(f"Not overwriting {folder}: it is still being written.")


@contextlib.contextmanager
def removed_if_unfinished(folder: str, made: set[str] | None = None) -> Iterator[None]:
    """Make folder for the block to fill, and remove it when the block fails or is cancelled: left half written, it
    would stop the next tracker's conversion (#1097). folder is in made from its creation until it is removed here.

    Raises:
        UploadError: folder is there already: another salmon web job, say, is writing the same output.
    """
    with _being_written_lock:
        try:
            os.makedirs(folder)  # Exclusive: only a folder made here is this block's to remove.
        except FileExistsError:
            raise UploadError(f"Not overwriting existing folder {folder}.") from None
        _being_written.append(folder)
    if made is not None:
        made.add(folder)
    try:
        yield
    except BaseException:
        try:
            if os.path.isdir(folder):
                shutil.rmtree(folder)
        except OSError as error:
            click.secho(f"{folder} is incomplete and was not removed ({error}). Remove it yourself.", fg="yellow")
        else:
            if made is not None:
                made.discard(folder)  # The name is free: another job's folder there is not this run's to remove.
        raise
    finally:
        with _being_written_lock:
            _being_written.remove(folder)


def forget_conversion(folder: str) -> None:
    """Remove the record of a folder that is gone. Nothing is removed where record_conversion writes nothing."""
    try:
        _remove_record(folder)
    except OSError as e:
        click.secho(f"Could not remove the conversion record {_sidecar(folder)}: {e}", fg="yellow")


def _remove_record(folder: str) -> None:
    sidecar = _sidecar(folder)
    if not _changeable(sidecar):
        return
    with contextlib.suppress(FileNotFoundError):
        os.remove(sidecar)


def _changeable(sidecar: str) -> bool:
    record_dir = os.path.dirname(sidecar)
    return not (cfg.directory.protects(record_dir) or cfg.directory.protects(os.path.dirname(record_dir)))


def _usable(data: Any, folder: str) -> bool:
    from salmon.converter.downconverting import SOX_DEPTH_ARGS  # local: both converters import this module
    from salmon.converter.transcoding import LAME_COMMAND_MAP

    if not isinstance(data, dict) or not isinstance(data.get("source"), str):
        return False
    output = data.get("output")
    if not isinstance(output, str) or not _names_folder(output, folder):
        return False
    # Hashable before any membership test: a list or object from a hand-edited file must read as unusable.
    kind, bitrate, bit_depth = data.get("kind"), data.get("bitrate"), data.get("bit_depth")
    if not isinstance(kind, str) or kind not in KINDS:
        return False
    if kind == "transcode":
        return isinstance(bitrate, str) and bitrate in LAME_COMMAND_MAP
    return _positive_int(bit_depth) and bit_depth in SOX_DEPTH_ARGS and _usable_rates(data.get("sample_rate"))


def _names_folder(output: str, folder: str) -> bool:
    """Whether a record's output name is the folder's: its own name, or another case of it leading to the same folder.

    A case-insensitive volume opens the record of "Album" for "album", and that is the same folder; on a
    case-sensitive one they are two folders, and one's record is not the other's.
    """
    folder = os.path.abspath(folder)
    name = os.path.basename(folder)
    if output == name:
        return True
    if output.casefold() != name.casefold():
        return False
    try:
        return os.path.samefile(os.path.join(os.path.dirname(folder), output), folder)
    except OSError:
        return False


def _usable_rates(rates: Any) -> bool:
    if rates is None or _positive_int(rates):
        return True
    return isinstance(rates, list) and bool(rates) and all(map(_positive_int, rates))


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
