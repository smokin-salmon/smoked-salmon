"""A rip log that crashes cambia ends a child process, not salmon (#1323)."""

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


@pytest.mark.parametrize(
    ("child", "seconds"), [("import os; os.abort()", 30), ("import time; time.sleep(60)", 0.5)], ids=["crash", "hang"]
)
def test_a_parse_that_ends_the_child_or_takes_too_long_is_skipped(monkeypatch, child: str, seconds: float) -> None:
    monkeypatch.setattr(logs, "_PARSE_IN_A_CHILD", child)
    monkeypatch.setattr(logs, "PARSE_SECONDS", seconds)

    with pytest.raises(LogCheckSkipped, match=r"Could not parse rip\.log: cambia"):
        anyio.run(logs.parse_log, eac_log(ENDS, PEAKS).encode(), "rip.log")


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

    assert logs.log_score(anyio.run(logs.parse_log, eac_log(ENDS, PEAKS).encode(), "rip.log")) == 100
