"""The update check never ends a command in a traceback (#1067): whatever GitHub answers, one yellow line says the
check failed and the command runs as if it had not happened."""

import msgspec
import pytest
import requests

from salmon import cfg, release_notification
from salmon.run import main

OK_TOML = b"""current = "{current}"

[[changelog]]
version = "{current}"
notes = "Something new"
date = "2030-01-01"
"""


class Answer:
    def __init__(self, content: bytes, status_code: int = 200):
        self.content = content
        self.status_code = status_code


@pytest.fixture
def run_health(monkeypatch, capsys):
    """Run `salmon health` through main with GitHub answering `content`; return (exit code, output)."""

    def run(content: bytes):
        monkeypatch.setattr(cfg.upload, "update_notification", True)
        monkeypatch.setattr(requests, "get", lambda url, timeout=None: Answer(content))
        monkeypatch.setattr("sys.argv", ["salmon", "health"])
        with pytest.raises(SystemExit) as ended:
            main()
        return ended.value.code, capsys.readouterr().out

    return run


def _check(code, out, failure: str):
    assert code in (0, None)
    assert "Required Dependencies:" in out, "the command did not run"
    lines = [line for line in out.splitlines() if "Update check failed" in line]
    assert len(lines) == 1
    assert failure in lines[0]
    assert "Traceback" not in out


def test_html_answer(run_health):
    code, out = run_health(b"<!DOCTYPE html><html><body>Rate limited</body></html>")
    _check(code, out, "DecodeError")


def test_unparsable_version(run_health):
    code, out = run_health(OK_TOML.replace(b"{current}", b"0.24.0-hotfix"))
    _check(code, out, "InvalidVersion")


def test_changelog_entry_without_date(run_health):
    toml = b'current = "99.0.0"\n\n[[changelog]]\nversion = "99.0.0"\nnotes = "x"\n'
    code, out = run_health(toml)
    _check(code, out, "ValidationError")


def test_newer_version_is_still_announced(run_health):
    code, out = run_health(OK_TOML.replace(b"{current}", b"99.0.0"))
    assert "Update available: v99.0.0" in out
    assert "Update check failed" not in out
    assert "Required Dependencies:" in out


CHANGELOG_TOML = b"""current = "0.26.0"

[[changelog]]
version = "0.26.0"
notes = "Notes of 0.26.0"
date = "2030-03-01"

[[changelog]]
version = "0.25.0"
notes = "Notes of 0.25.0"
date = "2030-02-01"

[[changelog]]
version = "0.24.0"
notes = "Notes of 0.24.0"
date = "2030-01-01"
"""


def test_a_master_build_is_shown_the_changelog_since_its_release(run_health, monkeypatch) -> None:
    """A master build's version has a local segment (#1294): the changelog stops at its release, not the list's end."""
    monkeypatch.setattr(cfg.upload, "update_notification_verbose", True)
    monkeypatch.setattr(release_notification, "_cached_version", "0.25.0+alpha.dfff99a")
    code, out = run_health(CHANGELOG_TOML)
    assert "Update available: v0.26.0" in out
    assert "Notes of 0.26.0" in out
    assert "Notes of 0.25.0" not in out
    assert "Notes of 0.24.0" not in out


def test_a_master_build_of_the_latest_release_is_up_to_date(run_health, monkeypatch) -> None:
    monkeypatch.setattr(release_notification, "_cached_version", "0.26.0+alpha.dfff99a")
    code, out = run_health(CHANGELOG_TOML)
    assert "No new version available." in out
    assert "Update check failed" not in out


@pytest.mark.parametrize(
    ("installed", "latest", "shown"),
    [
        ("0.24.0", "0.26.0", ["0.26.0", "0.25.0"]),
        ("0.24.0+alpha.dfff99a", "0.26.0", ["0.26.0", "0.25.0"]),
        ("0.25.0+alpha.dfff99a", "0.26.0+alpha.a016f9c", ["0.26.0"]),
    ],
)
def test_extract_changelog_compares_releases(installed: str, latest: str, shown: list[str]) -> None:
    data = msgspec.toml.decode(CHANGELOG_TOML, type=release_notification.VersionData)
    entries = release_notification._extract_changelog(data, installed, latest)
    assert [entry.version for entry in entries] == shown
