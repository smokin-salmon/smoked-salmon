"""A rip log that crashes cambia ends a child process, not salmon (#1323)."""

import os
import subprocess
from importlib import import_module
from pathlib import Path

import anyio
import cambia
import pytest
from helpers.rip_logs import eac_log

from salmon.errors import LogCheckSkipped

logs = import_module("salmon.checks.logs")
album = import_module("salmon.checks.album")

ENDS, PEAKS = [9999, 19999, 29999], [0.9] * 3
# An end sector too large for cambia: it panics, which aborts the process.
CRASHING = eac_log(ENDS, PEAKS).replace("29999", "99999999999999")


def _log_file(folder: Path, content: str) -> str:
    path = folder / "rip.log"
    path.write_bytes(content.encode())
    return str(path)


def test_the_log_check_skips_a_log_that_crashes_cambia(tmp_path) -> None:
    logpath = _log_file(tmp_path, CRASHING)

    with pytest.raises(LogCheckSkipped, match=r"Could not parse .*rip\.log"):
        anyio.run(logs.check_log_cambia, logpath, str(tmp_path))


def test_check_all_reports_a_log_that_crashes_cambia(tmp_path) -> None:
    logpath = _log_file(tmp_path, CRASHING)

    result = anyio.run(album._log, logpath, str(tmp_path))

    assert result["file"] == "rip.log"
    assert result["error"].startswith("Could not parse rip.log:")


# What the real child writes once it has read the log.
STARTED = "import sys; print('started', flush=True); "


@pytest.mark.parametrize(
    ("child", "seconds", "message"),
    [
        (STARTED + "import os; os.abort()", 30, "cambia crashed on it"),
        (STARTED + "import time; time.sleep(60)", 3, "cambia did not finish reading it within 3 s"),
        ("import time; time.sleep(60)", 0.5, r"not with the log \(it did not start within 0.5 s\)"),
        (STARTED + "import os, signal; os.kill(os.getpid(), signal.SIGKILL)", 30, r"not with the log \(exit code -9\)"),
        ("import not_a_module", 30, r"not with the log \(ModuleNotFoundError: No module named 'not_a_module'\)"),
        (
            STARTED + "sys.stderr.write('ThreadPoolBuildError { WouldBlock }\\nnote: run with `RUST_BACKTRACE=1`\\n'); "
            "import os; os.abort()",
            30,
            r"not with the log \(ThreadPoolBuildError",
        ),
    ],
    ids=["crash", "hang", "never-started", "killed", "no-import", "no-threads"],
)
def test_the_message_says_why_the_log_was_not_parsed(monkeypatch, child: str, seconds: float, message: str) -> None:
    monkeypatch.setattr(logs, "_PARSE_IN_A_CHILD", child)
    monkeypatch.setattr(logs, "PARSE_SECONDS", seconds)

    with pytest.raises(LogCheckSkipped, match=rf"Could not parse rip\.log: .*{message}"):
        anyio.run(logs.parse_log, eac_log(ENDS, PEAKS).encode(), "rip.log")


def test_a_child_that_cannot_be_started_is_not_blamed_on_the_log(monkeypatch) -> None:
    def run(*_args, **_kwargs):
        raise BlockingIOError(11, "Resource temporarily unavailable")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(LogCheckSkipped, match=r"not with the log \(.*Resource temporarily unavailable"):
        anyio.run(logs.parse_log, eac_log(ENDS, PEAKS).encode(), "rip.log")


def test_a_child_that_dies_before_reading_a_large_log_is_skipped(monkeypatch) -> None:
    """A log larger than the pipe's buffer: the rest of it has nowhere to go."""
    monkeypatch.setattr(logs, "_PARSE_IN_A_CHILD", "raise SystemExit('gone')")

    with pytest.raises(LogCheckSkipped, match=r"not with the log \(gone\)"):
        anyio.run(logs.parse_log, b"x" * 1_000_000, "rip.log")


def test_an_empty_log_is_refused_at_once_and_salmons_input_is_left_alone(monkeypatch) -> None:
    """The child must not read salmon's terminal: here an input that stays open, with a line waiting in it."""
    monkeypatch.setattr(logs, "PARSE_SECONDS", 5)
    read_end, write_end = os.pipe()
    saved = os.dup(0)
    os.write(write_end, b"y\n")
    os.dup2(read_end, 0)
    try:
        with pytest.raises(LogCheckSkipped, match="Empty request body"):
            anyio.run(logs.parse_log, b"", "rip.log")
        waiting = os.read(0, 16)
        assert waiting == b"y\n"
    finally:
        os.dup2(saved, 0)
        for descriptor in (saved, read_end, write_end):
            os.close(descriptor)


def test_a_cambia_py_in_the_folder_salmon_runs_from_is_not_run(tmp_path, monkeypatch) -> None:
    """An album folder is someone else's: nothing in it is imported."""
    (tmp_path / "cambia.py").write_text("open('ran', 'w').close()\n")
    monkeypatch.chdir(tmp_path)

    output = anyio.run(logs.parse_log, eac_log(ENDS, PEAKS).encode(), "rip.log")

    assert logs.log_score(output) == 100
    assert not (tmp_path / "ran").exists()


def test_a_log_cambia_reads_comes_out_as_it_parses_it() -> None:
    raw = eac_log(ENDS, PEAKS).encode()

    output = anyio.run(logs.parse_log, raw, "rip.log")

    direct = cambia.parse_log_content(raw)
    assert logs.log_score(output) == logs.log_score(direct) == 100
    assert logs.log_checksum(output) == logs.log_checksum(direct)
    assert [t.test_and_copy.copy_hash for t in output.parsed.parsed_logs[0].tracks] == [
        "00000001",
        "00000002",
        "00000003",
    ]


def test_the_child_imports_from_where_salmon_does(tmp_path, monkeypatch) -> None:
    """A path added while salmon runs (a zipapp or a wrapper script) reaches the child too: else every log is
    skipped, an edited one included."""
    (tmp_path / "only_on_salmons_path.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(logs, "_PARSE_IN_A_CHILD", "import only_on_salmons_path")

    output = anyio.run(logs.parse_log, eac_log(ENDS, PEAKS).encode(), "rip.log")

    assert logs.log_score(output) == 100


def test_output_at_start_up_does_not_clear_the_log_of_a_crash(monkeypatch) -> None:
    """A sitecustomize or .pth file may print before the child's own first line."""
    monkeypatch.setattr(logs, "_PARSE_IN_A_CHILD", "print('banner'); " + STARTED + "import os; os.abort()")

    with pytest.raises(LogCheckSkipped, match=r"cambia crashed on it"):
        anyio.run(logs.parse_log, eac_log(ENDS, PEAKS).encode(), "rip.log")


def test_a_cancelled_parse_does_not_wait_for_the_child(monkeypatch) -> None:
    monkeypatch.setattr(logs, "_PARSE_IN_A_CHILD", STARTED + "import time; time.sleep(60)")
    monkeypatch.setattr(logs, "PARSE_SECONDS", 5)

    async def cancelled_after_half_a_second() -> float:
        start = anyio.current_time()
        with anyio.move_on_after(0.5):
            await logs.parse_log(b"", "rip.log")
        return anyio.current_time() - start

    took = anyio.run(cancelled_after_half_a_second)

    assert took < 3
