"""User scripts for tests (#1225): real programs, which note each run before they do what the test gives them."""

import json
import sys
from pathlib import Path
from typing import Any

from salmon import cfg

# Every run appends a line to <script>.runs: what it was given, and the names in the folder.
_NOTE = """\
import json, os, pathlib, sys
folder = pathlib.Path(sys.argv[-1])
run = {
    "argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ),
    "files": sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")) if folder.is_dir() else None,
}
with open(__file__ + ".runs", "a", encoding="utf-8") as runs:
    runs.write(json.dumps(run) + "\\n")
"""


class Script:
    """A Python script, run by this Python: `command` goes in the config."""

    def __init__(self, path: Path, body: str = "", *args: str) -> None:
        path.write_text(_NOTE + body, encoding="utf-8")
        self.path = path
        self.command = [sys.executable, str(path), *args]

    @property
    def runs(self) -> list[dict[str, Any]]:
        noted = Path(f"{self.path}.runs")
        return [json.loads(line) for line in noted.read_text(encoding="utf-8").splitlines()] if noted.exists() else []

    @property
    def folders(self) -> list[str]:
        """The folder of each run, by its name."""
        return [Path(run["argv"][-1]).name for run in self.runs]


def configure(monkeypatch, *, pre_upload: list[str] | None = None, pre_torrent: list[str] | None = None) -> None:
    monkeypatch.setattr(cfg.upload.scripts, "pre_upload", pre_upload or [])
    monkeypatch.setattr(cfg.upload.scripts, "pre_torrent", pre_torrent or [])
