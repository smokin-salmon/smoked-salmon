"""The user's own programs an upload runs on the album folder (#1225, ADR 0010): [upload.scripts].

pre_upload runs before salmon reads or changes anything, so every check comes after it. pre_torrent runs once a folder
is as its torrent will have it, and before anything is uploaded for it: what it changes is checked again, and it may
not touch the audio, which is not.

A script gets the folder's path as its last argument and no secret of salmon's, and is never run through a shell. Its
working directory is an empty one: some programs load code from there, and salmon may have been started in the album,
which is often downloaded.
"""

import errno
import hashlib
import os
import shutil
import signal
import stat
import subprocess
import tempfile
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager, suppress
from typing import Any, Literal

import anyio
import anyio.abc
import anyio.to_thread
import asyncclick as click

from salmon import cfg, dryrun, interaction
from salmon.common.constants import AUDIO_EXTENSIONS
from salmon.common.files import album_files, get_audio_files, rewrite_refusal, same_folder, unreadable_error
from salmon.common.processes import each_line
from salmon.converter.conversions import audio_identity, forget_conversion
from salmon.errors import UploadError
from salmon.placement import PlacedFolders
from salmon.tagger.cover import download_cover_if_nonexistent
from salmon.tagger.folderstructure import check_folder_structure
from salmon.uploader.spectrals import SpectralUploads
from salmon.uploader.upload_checks import _check_logs

Stage = Literal["pre_upload", "pre_torrent"]

WINDOWS = os.name == "nt"
# How long a cancelled script has to end by itself before it is killed.
STOP_SECONDS = 5.0
# How long a program the script left running has to end by itself once the script has, its output still read.
DRAIN_SECONDS = 1.0

# What a script is told. One inherited (a script that runs salmon) is dropped when this run does not set it.
_VARIABLES = ("STAGE", "SOURCE", "FORMAT", "ENCODING", "CONVERSION", "DRY_RUN")
# With the audio salmon reads, what else of it check_folder_structure lets through: it stops any other.
_AUDIO = AUDIO_EXTENSIONS | {".ac3", ".dts", ".m4b"}
# The most audio files an error names.
_SHOWN = 5


class ScriptFailed(UploadError):
    """A user's script failed, or did what it may not: what it ran for does not go up."""


def check_programs(*stages: Stage) -> None:
    """Check that the programs of these stages can be run, before a run reads or sends anything.

    Raises:
        UploadError: One can't, naming its key.
    """
    for stage in stages:
        command = _command(stage)
        if not command:
            continue
        key, program = f"upload.scripts.{stage}", command[0]
        if (found := shutil.which(program)) is None:
            raise UploadError(f"{key}: {program} was not found, or is not executable.")
        if WINDOWS and os.path.splitext(found)[1].lower() in (".bat", ".cmd"):
            raise UploadError(
                f"{key}: {found} is a batch file. Windows would read an album's name as commands in it: use a Python "
                'or PowerShell script instead, as ["python", "..."] or ["powershell", "-File", "..."].'
            )


async def run_pre_upload(path: str, *, source: str | None, scene: bool, spectral_tracks: Collection[int]) -> None:
    """Run pre_upload on the folder the upload works on, if it is configured.

    Args:
        path: The folder staged_source gave: the user's own, or a copy of it.
        source: The release's media, if the run was told it.
        spectral_tracks: The tracks --spectral-url gave, by their numbers in the folder as it is before the script.

    Raises:
        ScriptFailed: It failed, and the user did not choose to run it again, or the run can't go on with the folder
            it left.
    """
    if not _command("pre_upload") or _scene("pre_upload", scene):
        return
    numbered = _audio_in_order(path) if spectral_tracks else []
    await _run("pre_upload", path, {"SOURCE": source}, stop="Stop the upload")
    # staged_source checked this before the script ran: a backup made with hardlinks, say, shares the files since.
    if (refusal := rewrite_refusal(path)) is not None:
        raise ScriptFailed(
            f"Not uploading {path}: since pre_upload ran, {refusal}, and salmon would change the files there too. "
            "Let the script make copies, not links."
        )
    now = _audio_in_order(path) if spectral_tracks else []
    for track in spectral_tracks:
        if now[track - 1 : track] != numbered[track - 1 : track]:
            raise ScriptFailed(
                f"--spectral-url: track {track} is not the file it was before pre_upload ran. Number the spectrals by "
                "the files as the script leaves them."
            )


def _audio_in_order(path: str) -> list[Any]:
    """What tells each audio file of path from the others, in track order: its audio, whatever its name and tags, or
    its name where that can't be read."""
    return [audio_identity(os.path.join(path, name)) or name for name in get_audio_files(path)]


async def run_pre_torrent(
    path: str,
    metadata: dict[str, Any],
    spectral_uploads: SpectralUploads,
    *,
    source: str,
    source_folder: str,
    original: str | None,
    gets_torrent: bool,
    keep_cover: bool,
    essential_only: bool,
    max_path_length: int,
    skip_log_check: bool,
) -> bool:
    """Run pre_torrent on the reviewed album, if it is configured, before anything is uploaded for any tracker.

    The album is as its torrents will have it: the cover is there if it stays, and salmon's spectrals are not. What the
    script changed is then checked as the review checked the folder.

    Args:
        source_folder: The folder the run started from, and original the one the user gave, when that is a copy of it.
        gets_torrent: Whether a tracker may get the album's own torrent. If none does (they hold it, say), nothing is
            run: the album may be seeding.
        keep_cover: Whether a cover salmon downloads stays in the folder.

    Raises:
        ScriptFailed: It failed, and the user did not choose to run it again, or it changed the audio.
        click.Abort: A check of what it changed stopped the upload.

    Returns:
        Whether it changed the album's logs: added, edited or removed one (one only renamed is the same log).
    """
    if not _command("pre_torrent") or _scene("pre_torrent", metadata["scene"]):
        return False
    if not gets_torrent:
        click.secho("\nNot running pre_torrent on the album: no tracker of this run gets its torrent.", fg="yellow")
        return False
    if keep_cover:
        await download_cover_if_nonexistent(path, metadata["cover"])
    spectral_uploads.keep_out_of_album()
    await anyio.to_thread.run_sync(_unlink_others, path)
    logs = await _digests(path, (".log",))
    linked_to = source_folder if original is None else None
    await _run_keeping_audio(path, metadata, source, None, stop="Stop the upload", linked_to=linked_to)
    await check_folder_structure(
        path,
        False,
        essential_only=essential_only,
        max_path_length=max_path_length,
        album_itself=original is None and same_folder(path, source_folder),
    )
    # A log only renamed was checked. An edited one must not go up on the strength of the check before it.
    after = Counter((await _digests(path, (".log",))).values())
    unchecked = set(after) - set(logs.values())
    if unchecked and source == "CD" and not skip_log_check:
        click.secho("\npre_torrent changed or added a log.", fg="yellow")
        await _check_logs(path)
    return after != Counter(logs.values())  # Counted: removing one of two identical logs is a change too


def _unlink_others(folder: str) -> None:
    """Give folder its own copy of each file it shares through a hardlink, the audio aside.

    The review's rename hardlinks the album into download_directory: a script that writes into a rip log there would
    change the only other copy of it too. It may not change the audio, which would take long to copy. A file that can't
    be copied (in a read-only folder, say) stays linked, and is said.
    """
    for root, _folders, names in os.walk(folder):
        for path in (os.path.join(root, name) for name in names if not name.lower().endswith(tuple(_AUDIO))):
            try:
                if os.lstat(path).st_nlink > 1:
                    _replace_with_copy(path)
            except OSError as error:
                click.secho(
                    f"{path} stays hardlinked to another file, as it could not be copied ({error.strerror or error}): "
                    "if pre_torrent writes into it, both change.",
                    fg="yellow",
                )


def _replace_with_copy(path: str) -> None:
    handle, copy = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".salmon-copy-")
    os.close(handle)
    try:
        shutil.copy2(path, copy)
        os.replace(copy, path)
    except BaseException:
        with suppress(OSError):
            os.chmod(copy, stat.S_IWRITE)  # Windows removes no read-only file, which a copy of one is
            os.remove(copy)
        raise


async def run_on_conversion(
    folder: str, kind: str, metadata: dict[str, Any], *, new: bool, source: str | None, max_path_length: int
) -> None:
    """Run pre_torrent on a conversion this run made, if it is configured, before any torrent is made of it.

    Args:
        folder: The conversion, where the converter made it.
        kind: Its conversion_kind.
        metadata: The release's, with the conversion's format and encoding.
        new: Whether this run made it. A torrent may seed from one that was there already, so that is left alone.

    Raises:
        ScriptFailed: As for the album: the conversion is to be left out.
        click.Abort: The user stopped the run, or a check of what the script changed did.
    """
    if not _command("pre_torrent") or _scene("pre_torrent", metadata["scene"]):
        return
    if not new:
        click.secho(
            f"\nNot running pre_torrent on {folder}: it was there already, and a torrent may seed from it. "
            "If none does, remove it and run again to have it made anew.",
            fg="yellow",
        )
        return
    await _run_keeping_audio(folder, metadata, source, kind, stop="Leave the conversion out")
    await check_folder_structure(folder, False, max_path_length=max_path_length)


@contextmanager
def removed_unless_scripted(placed: PlacedFolders, metadata: dict[str, Any]) -> Iterator[None]:
    """Remove each conversion the run made that pre_torrent is not done with, when the block fails or is cancelled: a
    later run would find it finished, and upload it without the script. Everything from the converter's start to the
    script's end goes in such a block. With no script, and for a conversion that was there already, nothing is removed.
    """
    try:
        yield
    except BaseException:
        if _command("pre_torrent") and not metadata["scene"]:
            for folder in tuple(placed.converted):
                # Once gone it is no longer the run's: another may make it again, and seed it.
                if _remove_conversion(folder):
                    placed.converted.discard(folder)
        raise


def _remove_conversion(folder: str) -> bool:
    """Remove a conversion this run made, with its record. Returns whether it is gone."""
    reason = None
    if cfg.directory.protects(folder):
        reason = "it is in library_dirs, or holds one"
    elif os.path.lexists(folder):
        try:
            shutil.rmtree(folder)
        except OSError as error:
            reason = str(error)
    if reason is None:
        forget_conversion(folder)
        return True
    click.secho(
        f"{folder} was not removed ({reason}). Remove it yourself: another run would upload it as it is.", fg="yellow"
    )
    return False


async def _run_keeping_audio(
    folder: str,
    metadata: dict[str, Any],
    source: str | None,
    conversion: str | None,
    *,
    stop: str,
    linked_to: str | None = None,
) -> None:
    """Run pre_torrent on a folder, and refuse what it did to the audio, if anything.

    By then the tags are reviewed and the audio checked, and the tracklist is built from what was read.

    Args:
        linked_to: The user's folder that folder's files may be hardlinked to, for the error to say.

    Raises:
        ScriptFailed: As _run, or an audio file was added, removed, renamed or changed, its tags included.
    """
    before = await _digests(folder, _AUDIO)
    told = {
        "SOURCE": source,
        "FORMAT": metadata["format"],
        "ENCODING": metadata["encoding"],
        "CONVERSION": conversion,
    }
    await _run("pre_torrent", folder, told, stop=stop)
    after = await _digests(folder, _AUDIO)
    if changes := _changes(before, after):
        shown = ", ".join(changes[:_SHOWN]) + (f" and {len(changes) - _SHOWN} more" if len(changes) > _SHOWN else "")
        written = [name for name in before if after.get(name, before[name]) != before[name]]
        shared = [name for name in written if os.stat(os.path.join(folder, name)).st_nlink > 1]
        there_too = (
            f" {shared[0]} is hardlinked to {linked_to}, so it changed there too." if shared and linked_to else ""
        )
        raise ScriptFailed(
            f"pre_torrent must leave the audio files as they are, and it {shown}. Not uploading {folder}: its files "
            f"were checked before that.{there_too} Change audio files in pre_upload instead."
        )


async def _digests(folder: str, extensions: Iterable[str]) -> dict[str, str]:
    """A digest of each file of these extensions under folder, by its path in it. By content: a program can put a
    file's size and date back."""

    def read() -> dict[str, str]:
        digests = {}
        for path in album_files(folder, extensions):
            try:
                with open(path, "rb") as file:
                    digests[os.path.relpath(path, folder)] = hashlib.file_digest(file, "sha256").hexdigest()
            except OSError as error:
                raise unreadable_error(error, folder) from error
        return digests

    return await anyio.to_thread.run_sync(read)


def _changes(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """What became of the files, each in words: "changed 01.flac"."""
    return (
        [f"removed {name}" for name in before if name not in after]
        + [f"added {name}" for name in after if name not in before]
        + [f"changed {name}" for name, digest in before.items() if after.get(name, digest) != digest]
    )


def _command(stage: Stage) -> list[str]:
    return getattr(cfg.upload.scripts, stage)


def _scene(stage: Stage, scene: bool) -> bool:
    """Whether the release is a scene one, on which no script runs: said when it is."""
    if scene:
        click.secho(f"\nNot running {stage}: this is a scene release, which must stay as it is.", fg="yellow")
    return scene


async def _run(stage: Stage, folder: str, told: dict[str, str | None], *, stop: str) -> None:
    """Run a stage's script on folder until it succeeds, asking after each failure whether to run it again.

    Args:
        told: What the script is told beside the stage, by the names in _VARIABLES; None for what is not known.
        stop: What a no means, for the question.

    Raises:
        ScriptFailed: It failed and is not run again, or the folder is gone.
    """
    command = [*_command(stage), folder]
    environment = _environment({"STAGE": stage, "DRY_RUN": "1" if dryrun.active() else None, **told})
    if dryrun.active():
        dryrun.say(f"{stage} runs, on the copy. salmon can't tell whether it sends or changes anything elsewhere.")
    while True:
        # Never the arguments: one may be a secret of the user's.
        click.secho(f"\nRunning {stage} ({os.path.basename(command[0])}) on {folder}...", fg="cyan", bold=True)
        reason = await _run_once(stage, command, environment)
        if not os.path.isdir(folder):
            raise ScriptFailed(f"{stage} failed: {folder} is no longer there. A script must leave the folder in place.")
        if reason is None:
            click.secho(f"{stage} done.", fg="green")
            return
        failure = f"{stage} failed: {reason}."
        if await interaction.assume_defaults():
            raise ScriptFailed(failure)
        click.secho(f"\n{failure}", fg="red", bold=True)
        if not await interaction.confirm(
            click.style(f"Run it again? (No: {stop[0].lower()}{stop[1:]})", fg="magenta"),
            default=False,
            labels=("Run it again", stop),
        ):
            raise ScriptFailed(failure)


def _environment(told: dict[str, str | None]) -> dict[str, str]:
    """salmon's environment without its secret, and with what the script is told."""
    from salmon.webui.auth import ENV_VAR  # The web's token. Only here: an upload needs nothing else of the web's

    ours = {f"SALMON_{name}" for name in _VARIABLES}
    environment = {name: value for name, value in os.environ.items() if name != ENV_VAR and name not in ours}
    return environment | {f"SALMON_{name}": value for name, value in told.items() if value}


async def _run_once(stage: Stage, command: list[str], environment: dict[str, str]) -> str | None:
    """Run the command in an empty folder, removed after it.

    Returns:
        None when it succeeded, else why it failed.
    """
    try:
        elsewhere = tempfile.mkdtemp(prefix="salmon-script-")
    except OSError as error:
        return f"no folder could be made for it to work in ({error.strerror})"
    try:
        return await _run_in(elsewhere, stage, command, environment)
    finally:
        shutil.rmtree(elsewhere, ignore_errors=True)


async def _run_in(working_directory: str, stage: Stage, command: list[str], environment: dict[str, str]) -> str | None:
    """Run the command, printing what it prints, and stop it and what it started if the run is cancelled. Returns as
    _run_once."""
    try:
        # A session of its own, so that all it started can be stopped with it.
        process = await anyio.open_process(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=environment,
            cwd=working_directory,
            start_new_session=not WINDOWS,
        )
    except OSError as error:
        return _not_started(command[0], error)
    async with process:
        try:
            code = await _printing(stage, process)
        except BaseException:
            with anyio.CancelScope(shield=True):
                await _stop(process)
            raise
    if code < 0:
        return f"it was stopped by signal {-code}"
    return f"it exited with code {code}" if code else None


def _not_started(program: str, error: OSError) -> str:
    reason = f"it could not be started ({error.strerror})"
    # Found when the run started: what is missing is what runs it.
    if error.errno == errno.ENOEXEC or (error.errno == errno.ENOENT and shutil.which(program)):
        reason += ". Its first line must name the program that runs it, such as #!/usr/bin/env python3"
    return reason


async def _printing(stage: Stage, process: anyio.abc.Process) -> int:
    """Print what the process prints until it ends, stop what it left running, and return its exit code."""
    assert process.stdout is not None
    async with anyio.create_task_group() as group:
        group.start_soon(each_line, process.stdout, _print_line)
        await process.wait()
        group.cancel_scope.deadline = anyio.current_time() + DRAIN_SECONDS
    await _stop_what_it_left(stage, process, group.cancel_scope.deadline)
    return await process.wait()


def _print_line(line: bytes) -> None:
    click.echo(line.decode(errors="replace").rstrip("\r"))


async def _stop_what_it_left(stage: Stage, process: anyio.abc.Process, deadline: float) -> None:
    """Stop what a script that has ended left running, if it still is at the deadline: it could change a file salmon has
    checked, or one a torrent is being made of. A program that detached itself (a session of its own) is not seen, nor
    is any on Windows."""
    if WINDOWS:
        return
    with anyio.CancelScope(deadline=deadline):
        while _running(process):
            await anyio.sleep(0.05)
        return
    await _stop(process)
    click.secho(
        f"{stage} left a program running, which was stopped: it could have changed the files after their check. Let "
        "the script wait for what it starts.",
        fg="yellow",
    )


async def _stop(process: anyio.abc.Process) -> None:
    """End the script and, but on Windows, what it started: asked to first, killed after STOP_SECONDS."""
    if WINDOWS:
        if process.returncode is None:
            process.kill()
        return
    # Also once the script itself has ended: what it left running is still in its group.
    for number in (signal.SIGTERM, signal.SIGKILL):
        _signal_group(process.pid, number)
        with anyio.move_on_after(STOP_SECONDS):
            while _running(process):
                await anyio.sleep(0.05)
            return


def _running(process: anyio.abc.Process) -> bool:
    """Whether the script, or anything it started, still runs."""
    if process.returncode is not None:
        # Where salmon is PID 1, as in Docker, it inherits what the script left, which stays in the group once it has
        # ended until salmon waits for it.
        with suppress(ChildProcessError):
            while os.waitpid(-process.pid, os.WNOHANG)[0]:
                pass
    return _signal_group(process.pid, 0)


def _signal_group(group: int, number: int) -> bool:
    """Send a signal to a process group (0 only looks). Returns whether anything is left of it."""
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):
        return False
    return True
