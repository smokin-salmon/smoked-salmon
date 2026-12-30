"""The progress bar a job gives its page (#1310): the step it is on, and how fast each conversion it made went.

A job's steps report in its thread (``salmon.common.progress``); all here runs on the server's loop, as every change to
a job does. Times are sent as seconds elapsed and left, never as times of day: the browser's clock may differ.
"""

import asyncio
import math
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from salmon.common.progress import Report, Speed, speed_of

# Seconds between two events of a job's progress, at least: a check of many small files ends hundreds a second.
PERIOD = 0.2
# An event waits this long for what follows at once: a file's end and the start of the next are one change.
GATHER = 0.05


class JobProgress:
    """A job's current step and its conversions' speeds, given to `publish` as they change.

    What changes before an event is due goes with it: the page always gets the latest state.
    """

    def __init__(self, publish: Callable[[dict[str, Any]], None]) -> None:
        self._publish = publish
        self._step: Report | None = None
        # When the step's figures were made.
        self._at = 0.0
        # By format, in the order first made: a job that makes a format for several albums adds to its row.
        self._speeds: dict[str, Speed] = {}
        self._sent = -math.inf
        self._timer: asyncio.TimerHandle | None = None

    def take(self, report: Report, at: float) -> None:
        """A step's report, made at the monotonic time `at`."""
        self._step = report if report.figures is not None else None
        self._at = at
        if (made := report.finished) is not None:
            before = self._speeds.get(made.format)
            self._speeds[made.format] = made if before is None else before + made
        if self._timer is None:
            wait = max(GATHER, self._sent + PERIOD - time.monotonic())
            self._timer = asyncio.get_running_loop().call_later(wait, self._send)

    def stop(self) -> None:
        """The job ended: no bar, and no event after its last. The speeds stay."""
        self._step = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def shown(self) -> dict[str, Any]:
        """What the page shows, its times as of now."""
        return {
            "progress": self._bar(),
            "speeds": [
                {
                    "format": made.format,
                    "files": made.files,
                    "audio": made.audio,
                    "took": made.took,
                    "speed": speed_of(made.audio, made.took),
                }
                for made in self._speeds.values()
            ],
        }

    def _bar(self) -> dict[str, Any] | None:
        if self._step is None or (found := self._step.figures) is None:
            return None
        since = time.monotonic() - self._at
        return {
            "label": self._step.label,
            "total": found.total,
            "done": found.done,
            "active": found.active,
            "percent": found.percent,
            "elapsed": found.elapsed + since,
            "speed": found.speed,
            "left": None if found.left is None else max(0.0, found.left - since),
        }

    def _send(self) -> None:
        self._timer = None
        self._sent = time.monotonic()
        self._publish(self.shown())


def redacted(report: Report, redact: Callable[[str], str]) -> Report:
    """The report with its texts through the egress filter, as everything a job hands over goes."""
    made = report.finished
    return replace(
        report,
        label=redact(report.label),
        finished=None if made is None else replace(made, format=redact(made.format)),
    )
