"""Running a user's script on a folder (#1225, ADR 0010): what it is given, what it prints, and how it can end.

The scripts are real programs. Where an upload runs them is in test_uploader_user_scripts_upload.py.
"""

import ctypes
import os
import sys
import time
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import asyncclick as click
import pytest
from helpers.album_files import album
from helpers.tracker_dirs import answer
from helpers.user_scripts import Script, configure

from salmon import cfg, dryrun, interaction
from salmon.converter.conversions import conversion_of, record_conversion
from salmon.errors import UploadError
from salmon.placement import PlacedFolders
from salmon.uploader import user_scripts
from salmon.uploader.user_scripts import (
    ScriptFailed,
    check_programs,
    removed_unless_scripted,
    run_on_conversion,
    run_pre_upload,
)


@pytest.fixture
def folder(tmp_path) -> Path:
    return album(tmp_path / "it's an $(album) & more")


def _run(folder: Path, *, source: str | None = "WEB", scene: bool = False) -> None:
    anyio.run(partial(_pre_upload, folder, source=source, scene=scene))


async def _pre_upload(
    folder: Path, *, source: str | None = None, scene: bool = False, spectral_tracks: tuple[int, ...] = ()
) -> None:
    await run_pre_upload(str(folder), source=source, scene=scene, spectral_tracks=spectral_tracks)


# What it is given


def test_the_folder_is_the_last_argument(monkeypatch, tmp_path, folder) -> None:
    script = Script(tmp_path / "mine.py", "", "--flag", "two words")
    configure(monkeypatch, pre_upload=script.command)

    _run(folder)

    (run,) = script.runs
    assert run["argv"] == ["--flag", "two words", str(folder)]


def test_it_works_in_an_empty_folder_so_it_loads_no_code_from_the_album(monkeypatch, tmp_path, folder) -> None:
    (folder / "checks.py").write_text("print('from the album')")
    monkeypatch.chdir(folder)  # salmon up .
    script = Script(tmp_path / "mine.py", "open('listed', 'w').close(); assert os.listdir() == ['listed']")
    configure(monkeypatch, pre_upload=script.command)
    with interaction.assuming_defaults():
        _run(folder)
    assert not Path(script.runs[0]["cwd"]).exists()  # Gone with what the script wrote there

    configure(monkeypatch, pre_upload=[sys.executable, "-m", "checks"])
    with interaction.assuming_defaults(), pytest.raises(ScriptFailed, match="it exited with code 1"):
        _run(folder)


def test_it_gets_salmons_environment_without_its_secret_and_with_what_the_run_knows(
    monkeypatch, tmp_path, folder
) -> None:
    monkeypatch.setenv("SALMON_WEB_TOKEN", "t" * 40)
    monkeypatch.setenv("SALMON_CONFIG_DIR", "/config")  # For a script that runs salmon
    # As when a script runs salmon: that run's values must not pass for this one's.
    monkeypatch.setenv("SALMON_CONVERSION", "V0")
    monkeypatch.setenv("SALMON_DRY_RUN", "1")
    script = Script(tmp_path / "mine.py")
    configure(monkeypatch, pre_upload=script.command)

    _run(folder, source="CD")

    (run,) = script.runs
    assert "t" * 40 not in str(run)
    ours = {name: value for name, value in run["env"].items() if name.startswith("SALMON_")}
    assert ours == {"SALMON_CONFIG_DIR": "/config", "SALMON_STAGE": "pre_upload", "SALMON_SOURCE": "CD"}


def test_a_dry_run_is_said_to_the_script_and_the_source_only_when_known(monkeypatch, tmp_path, folder, capsys) -> None:
    script = Script(tmp_path / "mine.py")
    configure(monkeypatch, pre_upload=script.command)

    with dryrun.mode():
        _run(folder, source=None)

    (run,) = script.runs
    assert run["env"]["SALMON_DRY_RUN"] == "1"
    assert "SALMON_SOURCE" not in run["env"]
    assert "Dry run: pre_upload runs" in capsys.readouterr().out


def test_it_gets_no_input(monkeypatch, tmp_path, folder) -> None:
    script = Script(tmp_path / "mine.py", "sys.exit(len(sys.stdin.read()))")
    configure(monkeypatch, pre_upload=script.command)

    _run(folder)

    assert len(script.runs) == 1


# What it prints


def test_its_output_is_printed_by_line_whatever_its_bytes(monkeypatch, tmp_path, folder, capsys) -> None:
    body = (
        "sys.stdout.buffer.write(b'caf\\xe9\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('a warning\\n'); sys.stderr.flush()\n"
        "sys.stdout.write('no end')"
    )
    script = Script(tmp_path / "mine.py", body, "--token", "hunter2")
    configure(monkeypatch, pre_upload=script.command)

    _run(folder)

    out = capsys.readouterr().out
    assert "caf�\na warning\nno end\n" in out
    assert str(folder) in out
    # An argument may be a secret of the user's.
    assert "hunter2" not in out


# How it can end


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("sys.exit(3)", "it exited with code 3"),
        pytest.param(
            "import signal; os.kill(os.getpid(), signal.SIGKILL)",
            "it was stopped by signal 9",
            marks=pytest.mark.skipif(os.name == "nt", reason="no signals"),
        ),
    ],
)
def test_a_failure_asks_whether_to_run_it_again_and_no_stops(
    monkeypatch, tmp_path, folder, body: str, reason: str, capsys
) -> None:
    script = Script(tmp_path / "mine.py", body)
    configure(monkeypatch, pre_upload=script.command)
    asked = answer(monkeypatch, False)

    with pytest.raises(ScriptFailed, match=f"pre_upload failed: {reason}"):
        _run(folder)

    assert len(script.runs) == len(asked) == 1
    assert asked[0][1]["default"] is False
    assert reason in capsys.readouterr().out


def test_a_fixed_script_can_be_run_again(monkeypatch, tmp_path, folder) -> None:
    script = Script(tmp_path / "mine.py", "sys.exit(1)")
    configure(monkeypatch, pre_upload=script.command)

    async def fix_it(*_args: Any, **_kwargs: Any) -> bool:
        script.path.write_text(script.path.read_text().replace("sys.exit(1)", ""))
        return True

    monkeypatch.setattr(interaction, "confirm", fix_it)

    _run(folder)

    assert len(script.runs) == 2


def test_with_yyy_a_failure_stops_without_asking(monkeypatch, tmp_path, folder) -> None:
    script = Script(tmp_path / "mine.py", "sys.exit(1)")
    configure(monkeypatch, pre_upload=script.command)
    answer(monkeypatch)  # Any question fails the test

    with interaction.assuming_defaults(), pytest.raises(ScriptFailed):
        _run(folder)

    assert len(script.runs) == 1


@pytest.mark.skipif(os.name == "nt", reason="Windows goes by the extension, not the first line")
def test_a_script_with_no_first_line_naming_its_program_fails_with_a_hint(monkeypatch, tmp_path, folder) -> None:
    program = tmp_path / "mine"
    program.write_text("echo hello\n")
    program.chmod(0o755)
    configure(monkeypatch, pre_upload=[str(program)])
    answer(monkeypatch, False)

    with pytest.raises(ScriptFailed, match="could not be started.*#!"):
        _run(folder)


def test_a_folder_the_script_moved_stops_the_run_without_asking(monkeypatch, tmp_path, folder) -> None:
    script = Script(tmp_path / "mine.py", "folder.rename(folder.with_name('Other'))")
    configure(monkeypatch, pre_upload=script.command)
    answer(monkeypatch)

    with pytest.raises(ScriptFailed, match="is no longer there"):
        _run(folder)


def test_pre_upload_may_not_link_the_albums_files_elsewhere(monkeypatch, tmp_path, folder) -> None:
    # salmon's tag writes would go into the other folder's files too.
    body = "os.link(next(folder.glob('*.flac')), folder.parent / 'backup.flac')"
    configure(monkeypatch, pre_upload=Script(tmp_path / "mine.py", body).command)

    with pytest.raises(ScriptFailed, match="shares files with another folder"):
        _run(folder)


@pytest.mark.parametrize(
    ("body", "stops"),
    [
        # The numbers of --spectral-url were read before: track 1 is now what was track 2.
        ("(folder / '01.flac').unlink()", True),
        ("(folder / '01.flac').rename(folder / '03.flac')", True),
        ("(folder / '01.flac').rename(folder / '01 - One.flac')", False),
    ],
)
def test_a_track_of_spectral_url_is_the_same_audio_after_pre_upload(
    monkeypatch, tmp_path, folder, body: str, stops: bool
) -> None:
    for number in (1, 2):
        track = folder / f"{number:02d}.flac"
        data = bytearray(track.read_bytes())
        data[26:42] = bytes([number]) * 16  # STREAMINFO's MD5 of the audio
        track.write_bytes(data)
    configure(monkeypatch, pre_upload=Script(tmp_path / "mine.py", body).command)
    run = partial(_pre_upload, folder, spectral_tracks=(1,))

    if not stops:
        anyio.run(run)
        return
    with pytest.raises(ScriptFailed, match="--spectral-url: track 1 is not the file it was"):
        anyio.run(run)


def test_a_program_it_leaves_running_does_not_hold_the_run_up(monkeypatch, tmp_path, folder, capsys) -> None:
    # The child keeps the script's output open.
    body = (
        "import subprocess\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
        "print('started it')\n"
    )
    script = Script(tmp_path / "mine.py", body)
    configure(monkeypatch, pre_upload=script.command)

    began = time.monotonic()
    _run(folder)

    assert time.monotonic() - began < 10
    assert "started it" in capsys.readouterr().out


def _leaving(code: str) -> str:
    """A script that ends and leaves this running, with its output elsewhere."""
    return (
        "import subprocess\n"
        f"subprocess.Popen([sys.executable, '-c', {code!r}, str(folder), __file__], stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL)\n"
    )


@pytest.mark.skipif(os.name == "nt", reason="there, only the program itself is known")
def test_what_it_leaves_running_is_stopped_and_said(monkeypatch, tmp_path, folder, capsys) -> None:
    monkeypatch.setattr(user_scripts, "DRAIN_SECONDS", 0.5)
    beat = "import sys, time\nwhile True:\n open(sys.argv[2] + '.child', 'a').write('.')\n time.sleep(0.02)"
    script = Script(
        tmp_path / "mine.py", _leaving(beat) + f"while not os.path.exists({str(tmp_path)!r} + '/mine.py.child'): pass"
    )
    configure(monkeypatch, pre_upload=script.command)

    _run(folder)

    size = Path(f"{script.path}.child").stat().st_size
    time.sleep(0.3)
    assert Path(f"{script.path}.child").stat().st_size == size
    assert "pre_upload left a program running, which was stopped" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="there, only the program itself is known")
def test_what_it_left_is_said_when_its_output_is_no_longer_read(monkeypatch, tmp_path, folder, capsys) -> None:
    # One second for both: to read what it prints, and for it to end.
    late = "import subprocess\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(1.5); print(1)'])\n"
    configure(monkeypatch, pre_upload=Script(tmp_path / "mine.py", late).command)

    _run(folder)

    assert "pre_upload left a program running, which was stopped" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform != "linux", reason="needs a process that inherits orphans, as PID 1 does")
def test_what_it_left_that_ended_by_itself_is_not_waited_for_where_salmon_is_pid_1(
    monkeypatch, tmp_path, folder, capsys
) -> None:
    # In Docker nothing else waits for an orphan, which stays in its process group until something does.
    monkeypatch.setattr(user_scripts, "DRAIN_SECONDS", 5)
    configure(monkeypatch, pre_upload=Script(tmp_path / "mine.py", _leaving("import time; time.sleep(0.3)")).command)
    prctl, set_child_subreaper = ctypes.CDLL(None).prctl, 36

    assert prctl(set_child_subreaper, 1, 0, 0, 0) == 0
    try:
        began = time.monotonic()
        _run(folder)
    finally:
        prctl(set_child_subreaper, 0, 0, 0, 0)

    assert time.monotonic() - began < 4
    assert "left a program running" not in capsys.readouterr().out


_BEATING = """
import subprocess, time
beat = "import sys, time\\nwhile True:\\n open(sys.argv[1], 'a').write('.')\\n time.sleep(0.02)"
subprocess.Popen([sys.executable, "-c", beat, __file__ + ".child"])
while True:
    open(__file__ + ".own", "a").write(".")
    time.sleep(0.02)
"""


@pytest.mark.skipif(os.name == "nt", reason="there, only the program itself is stopped")
@pytest.mark.parametrize("before", ["", "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"])
def test_cancelling_stops_the_script_and_what_it_started(monkeypatch, tmp_path, folder, before: str) -> None:
    monkeypatch.setattr(user_scripts, "STOP_SECONDS", 0.3)
    script = Script(tmp_path / "mine.py", before + _BEATING)
    configure(monkeypatch, pre_upload=script.command)
    beats = [Path(f"{script.path}.own"), Path(f"{script.path}.child")]

    async def run() -> None:
        with anyio.fail_after(20):
            async with anyio.create_task_group() as group:
                group.start_soon(partial(_pre_upload, folder))
                while not all(beat.exists() for beat in beats):
                    await anyio.sleep(0.02)
                group.cancel_scope.cancel()
        sizes = [beat.stat().st_size for beat in beats]
        await anyio.sleep(0.3)
        assert [beat.stat().st_size for beat in beats] == sizes

    anyio.run(run)


@pytest.mark.skipif(os.name == "nt", reason="there, only the program itself is stopped")
def test_cancelling_once_the_script_has_ended_stops_what_it_left_running(monkeypatch, tmp_path, folder) -> None:
    monkeypatch.setattr(user_scripts, "DRAIN_SECONDS", 20)
    body = _BEATING.partition("while True:\n    open(__file__")[0]
    script = Script(tmp_path / "mine.py", body)
    configure(monkeypatch, pre_upload=script.command)
    beat = Path(f"{script.path}.child")
    ended = anyio.Event()
    stop = user_scripts._stop

    async def stop_once_ended(process: Any) -> None:
        if process.returncode is not None:
            ended.set()
        await stop(process)

    monkeypatch.setattr(user_scripts, "_stop", stop_once_ended)

    async def run() -> None:
        with anyio.fail_after(20):
            async with anyio.create_task_group() as group:
                group.start_soon(partial(_pre_upload, folder))
                while not beat.exists():
                    await anyio.sleep(0.02)
                await anyio.sleep(0.5)
                group.cancel_scope.cancel()
        assert ended.is_set()
        size = beat.stat().st_size
        await anyio.sleep(0.3)
        assert beat.stat().st_size == size

    anyio.run(run)


# On a conversion


@pytest.fixture
def conversion(tmp_path) -> Path:
    folder = tmp_path / "Album [V0]"
    folder.mkdir()
    (folder / "01.mp3").write_bytes(b"mp3")
    record_conversion(str(folder), source=str(tmp_path / "Album"), kind="transcode", bitrate="V0")
    return folder


def _run_on(conversion: Path) -> None:
    metadata = {"scene": False, "format": "MP3", "encoding": "V0 (VBR)"}

    placed = PlacedFolders()
    placed.converted.add(str(conversion))

    async def run() -> None:
        with removed_unless_scripted(placed, metadata):
            await run_on_conversion(str(conversion), "V0", metadata, new=True, source="WEB", max_path_length=180)

    anyio.run(run)


@pytest.mark.parametrize("body", ["sys.exit(1)", "(folder / '01.mp3').write_bytes(b'other')"])
def test_a_conversion_it_fails_on_goes_with_its_record(monkeypatch, tmp_path, conversion, body: str) -> None:
    configure(monkeypatch, pre_torrent=Script(tmp_path / "mine.py", body).command)
    asked = answer(monkeypatch, False)

    with pytest.raises(ScriptFailed):
        _run_on(conversion)

    assert not conversion.exists()
    assert conversion_of(str(conversion)) is None
    assert len(asked) == (body == "sys.exit(1)")  # Changed audio can't be made right by running it again


@pytest.mark.skipif(os.name == "nt", reason="there, only the program itself is known")
def test_audio_changed_by_what_it_left_running_is_refused(monkeypatch, tmp_path, conversion) -> None:
    monkeypatch.setattr(user_scripts, "DRAIN_SECONDS", 10)  # It ends well before, however slow the machine
    late = "import pathlib, sys, time; time.sleep(0.3); pathlib.Path(sys.argv[1], '01.mp3').write_bytes(b'late')"
    configure(monkeypatch, pre_torrent=Script(tmp_path / "mine.py", _leaving(late)).command)

    with pytest.raises(ScriptFailed, match="it changed 01.mp3"):
        _run_on(conversion)


def test_an_abort_at_the_question_removes_the_conversion_and_goes_on_up(monkeypatch, tmp_path, conversion) -> None:
    configure(monkeypatch, pre_torrent=Script(tmp_path / "mine.py", "sys.exit(1)").command)

    async def abort(*_args: Any, **_kwargs: Any) -> bool:
        raise click.Abort

    monkeypatch.setattr(interaction, "confirm", abort)

    with pytest.raises(click.Abort):
        _run_on(conversion)

    assert not conversion.exists()


def test_a_folder_another_run_made_where_one_was_removed_stays(monkeypatch, tmp_path, conversion) -> None:
    configure(monkeypatch, pre_torrent=Script(tmp_path / "mine.py").command)
    placed = PlacedFolders()
    placed.converted.add(str(conversion))

    def fail() -> None:
        with pytest.raises(UploadError), removed_unless_scripted(placed, {"scene": False}):
            raise UploadError("failed")

    fail()
    assert not conversion.exists()
    conversion.mkdir()  # By another run, which may seed it
    fail()

    assert conversion.exists()


def test_a_conversion_in_a_library_is_never_removed(monkeypatch, tmp_path, conversion, capsys) -> None:
    configure(monkeypatch, pre_torrent=Script(tmp_path / "mine.py", "sys.exit(1)").command)
    monkeypatch.setattr(cfg.directory, "library_dirs", [str(tmp_path)])
    answer(monkeypatch, False)

    with pytest.raises(ScriptFailed):
        _run_on(conversion)

    assert conversion.exists()
    assert f"{conversion} was not removed" in capsys.readouterr().out


# Before the run


def test_a_missing_program_is_named_with_its_key(monkeypatch, tmp_path) -> None:
    missing = str(tmp_path / "missing.py")
    configure(monkeypatch, pre_upload=[sys.executable], pre_torrent=[missing])

    check_programs("pre_upload")
    with pytest.raises(UploadError, match=r"upload\.scripts\.pre_torrent.*missing\.py"):
        check_programs("pre_upload", "pre_torrent")


@pytest.mark.skipif(os.name == "nt", reason="no execute permission there")
def test_a_program_without_the_execute_permission_is_refused(monkeypatch, tmp_path) -> None:
    program = tmp_path / "mine.py"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o644)
    configure(monkeypatch, pre_upload=[str(program)])

    with pytest.raises(UploadError, match="executable"):
        check_programs("pre_upload")


@pytest.mark.parametrize("name", ["mine.bat", "mine.CMD"])
def test_on_windows_a_batch_file_is_refused(monkeypatch, tmp_path, name: str) -> None:
    # Windows runs one through cmd.exe, which would read an album's name as commands.
    program = tmp_path / name
    program.write_text("")
    program.chmod(0o755)
    configure(monkeypatch, pre_upload=[str(program)])
    monkeypatch.setattr(user_scripts, "WINDOWS", True)

    with pytest.raises(UploadError, match="batch"):
        check_programs("pre_upload")


def test_a_scene_release_is_left_alone_and_said(monkeypatch, tmp_path, folder, capsys) -> None:
    script = Script(tmp_path / "mine.py")
    configure(monkeypatch, pre_upload=script.command)

    _run(folder, scene=True)

    assert script.runs == []
    assert "Not running pre_upload: this is a scene release" in capsys.readouterr().out


def test_nothing_configured_prints_and_runs_nothing(monkeypatch, folder, capsys) -> None:
    configure(monkeypatch)

    check_programs("pre_upload", "pre_torrent")
    _run(folder, scene=True)

    assert capsys.readouterr().out == ""
