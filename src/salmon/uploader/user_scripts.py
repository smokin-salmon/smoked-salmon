"""The user's own programs an upload runs on the album folder (#1225, ADR 0010): [upload.scripts].

pre_upload runs before salmon reads or changes anything, so every check comes after it.

A script gets the folder's path as its last argument and no secret of salmon's, and is never run through a shell. Its
working directory is salmon's, not the album: some programs load code from there, and an album is often downloaded.
"""

import errno
import os
import shutil
import signal
import subprocess
from typing import Literal

import anyio
import anyio.abc
import asyncclick as click

from salmon import cfg, dryrun, interaction
from salmon.common.processes import each_line
from salmon.errors import UploadError

Stage = Literal["pre_upload", "pre_torrent"]

WINDOWS = os.name == "nt"
# How long a cancelled script has to end by itself before it is killed.
STOP_SECONDS = 5.0
# How long the output is still read once the script has ended: a program it left running may hold it open for good.
DRAIN_SECONDS = 1.0

# What a script is told. One inherited (a script that runs salmon) is dropped when this run does not set it.
_VARIABLES = ("STAGE", "SOURCE", "FORMAT", "ENCODING", "CONVERSION", "DRY_RUN")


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


async def run_pre_upload(path: str, *, source: str | None, scene: bool) -> None:
    """Run pre_upload on the folder the upload works on, if it is configured.

    Args:
        path: The folder staged_source gave: the user's own, or a copy of it.
        source: The release's media, if the run was told it.

    Raises:
        ScriptFailed: It failed, and the user did not choose to run it again, or the folder is gone.
    """
    if _skipped("pre_upload", scene):
        return
    await _run("pre_upload", path, {"SOURCE": source}, stop="Stop the upload")


def _command(stage: Stage) -> list[str]:
    return getattr(cfg.upload.scripts, stage)


def _skipped(stage: Stage, scene: bool) -> bool:
    """Whether there is nothing to run: no script, or a scene release, which is said."""
    if not _command(stage):
        return True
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
        reason = await _run_once(command, environment)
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


async def _run_once(command: list[str], environment: dict[str, str]) -> str | None:
    """Run the command, printing what it prints, and stop it if the run is cancelled.

    Returns:
        None when it succeeded, else why it failed.
    """
    try:
        # A session of its own, so that all it started can be stopped with it.
        process = await anyio.open_process(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=environment,
            start_new_session=not WINDOWS,
        )
    except OSError as error:
        return _not_started(command[0], error)
    async with process:
        try:
            code = await _printing(process)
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


async def _printing(process: anyio.abc.Process) -> int:
    """Print what the process prints until it ends, and return its exit code."""
    assert process.stdout is not None
    async with anyio.create_task_group() as group:
        group.start_soon(each_line, process.stdout, _print_line)
        await process.wait()
        group.cancel_scope.deadline = anyio.current_time() + DRAIN_SECONDS
    return await process.wait()


def _print_line(line: bytes) -> None:
    click.echo(line.decode(errors="replace").rstrip("\r"))


async def _stop(process: anyio.abc.Process) -> None:
    """End a script still running and, but on Windows, what it started: asked to first, killed after STOP_SECONDS."""
    if process.returncode is not None:
        return
    if WINDOWS:
        process.kill()
        return
    with anyio.move_on_after(STOP_SECONDS):
        running = _signal_group(process.pid, signal.SIGTERM)
        while running:
            await anyio.sleep(0.05)
            running = _signal_group(process.pid, 0)
        return
    _signal_group(process.pid, signal.SIGKILL)


def _signal_group(group: int, number: int) -> bool:
    """Send a signal to a process group (0 only looks). Returns whether anything is left of it."""
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):
        return False
    return True
