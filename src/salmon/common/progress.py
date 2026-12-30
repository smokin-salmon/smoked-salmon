"""How far a step over an album's files is, and how fast it goes (#1310).

A Step draws its bar in the terminal and reports its figures to whoever listens (``reporting``): salmon web, which
draws a bar of its own. ``figures`` decides what both show.
"""

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from types import TracebackType
from typing import Any, Self

import asyncclick as click
from tqdm import tqdm

from salmon.common.strings import clock


@dataclass(frozen=True)
class FileTimes:
    """A file a step works on: how long its audio is, in seconds (0: unknown), and when its work started and ended."""

    duration: float
    started: float | None = None
    ended: float | None = None


@dataclass(frozen=True)
class Figures:
    """How far a step is.

    Attributes:
        active: The files being worked on; None when the step does not know.
        percent: Of the audio when the length of every file is known, else of the files. 100 only once all are done.
        elapsed: Seconds since the step began.
        speed: Seconds of audio done per second (see speed_of); None before the first file is done.
        left: Seconds the step still needs, estimated; None when it cannot be told.
    """

    total: int
    done: int
    active: int | None
    percent: int
    elapsed: float
    speed: float | None = None
    left: float | None = None


def speed_of(audio: float, took: float) -> float | None:
    """How many times faster than it plays the audio was made, as it is shown: with a decimal only below 10."""
    if audio <= 0 or took <= 0:
        return None
    speed = round(audio / took, 1)
    return speed if speed < 10 else round(audio / took)


def figures(files: Sequence[FileTimes], *, began: float, now: float, at_once: int) -> Figures:
    """What a step over these files, at most at_once of them at a time, shows of its progress."""
    done = [file for file in files if file.ended is not None]
    active = sum(file.started is not None and file.ended is None for file in files)
    elapsed = now - began
    known = all(file.duration > 0 for file in files)
    # The part done, of the audio or of the files: never shown as all of it while a file is left.
    if known and files:
        part = sum(file.duration for file in done) / sum(file.duration for file in files)
    else:
        part = len(done) / len(files) if files else 1
    percent = 100 if len(done) == len(files) else min(99, int(100 * part))
    return Figures(
        total=len(files),
        done=len(done),
        active=active,
        percent=percent,
        elapsed=elapsed,
        speed=speed_of(sum(file.duration for file in done), elapsed) if known else None,
        left=_left(files, now, at_once) if known else None,
    )


def _left(files: Sequence[FileTimes], now: float, at_once: int) -> float | None:
    """The seconds the unfinished files still need, at the pace one file went so far; None before one is done.

    Not the audio left over the speed: at the end of an album fewer files run at once, and one long track takes its
    own time however many could run beside it.
    """
    work = sum(file.ended - file.started for file in files if file.started is not None and file.ended is not None)
    audio = sum(file.duration for file in files if file.ended is not None)
    if work <= 0 or audio <= 0:
        return None
    needs = [
        max(0.0, file.duration * work / audio - (now - file.started if file.started is not None else 0))
        for file in files
        if file.ended is None
    ]
    return max(sum(needs) / at_once, max(needs)) if needs else 0.0


@dataclass(frozen=True)
class Audio:
    """What a conversion makes, as its speed is named ("V0"), and the length of each of its files in seconds."""

    format: str
    durations: Sequence[float]


@dataclass(frozen=True)
class Speed:
    """How long a conversion took to make how much audio, in seconds."""

    format: str
    files: int
    audio: float
    took: float

    def __add__(self, other: "Speed") -> "Speed":
        return replace(
            self, files=self.files + other.files, audio=self.audio + other.audio, took=self.took + other.took
        )


@dataclass(frozen=True)
class Report:
    """What a step says of itself: its figures, or None once it ended, with its speed if it is a conversion that
    made every file."""

    label: str
    figures: Figures | None
    finished: Speed | None = None


_sink: ContextVar[Callable[[Report], None] | None] = ContextVar("progress_sink", default=None)


@contextmanager
def reporting(sink: Callable[[Report], None]) -> Iterator[None]:
    """Give `sink` the report of every step in the block, and in the tasks it starts."""
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


class _FiguresBar(tqdm):
    """A bar whose text after the bar is the step's figures."""

    figures = ""

    @property
    def format_dict(self) -> dict[str, Any]:
        return {**super().format_dict, "figures": self.figures}


class Step:
    """A step over files, for the block it is entered for: its bar, and its reports.

    Args:
        label: What the step does ("Checking audio files").
        total: Its number of files.
        at_once: The most files it works on at a time.
        audio: For a conversion, to show its speed and the time left, and say its speed once it is done.
        already: The files done before the block, for work that went on without it and does not say when it starts a
            file: how many it works on is not shown then.
    """

    def __init__(
        self, label: str, total: int, *, at_once: int = 1, audio: Audio | None = None, already: int | None = None
    ) -> None:
        self._label = label
        self._files = [FileTimes(duration) for duration in (audio.durations if audio else [0.0] * total)]
        self._at_once = at_once
        self._audio = audio
        self._already = already
        self._began = 0.0
        self._bar: tqdm | None = None

    def __enter__(self) -> Self:
        self._began = time.monotonic()
        for index in range(self._already or 0):
            self._files[index] = replace(self._files[index], ended=self._began)
        # At position 0: a second bar in the process (another job of salmon web's) would otherwise be drawn further
        # down, on a new line of its job's log each time.
        if self._audio:
            bar_format = "{desc}: {percentage:3.0f}%|{bar}| {figures}"
            self._bar = _FiguresBar(total=100, desc=self._label, colour="cyan", bar_format=bar_format, position=0)
        else:
            total, already = len(self._files), self._already or 0
            self._bar = tqdm(total=total, initial=already, desc=self._label, colour="cyan", position=0)
        self._report()
        return self

    def __exit__(
        self, kind: type[BaseException] | None, _error: BaseException | None, _tb: TracebackType | None
    ) -> None:
        took = time.monotonic() - self._began
        if self._bar is not None:
            self._bar.close()
        finished = None
        if kind is None and self._audio and self._files:
            made = Speed(self._audio.format, len(self._files), sum(self._audio.durations), took)
            known = all(duration > 0 for duration in self._audio.durations)
            click.echo(_summary(made, known))
            finished = made if known else None
        self._tell(Report(self._label, None, finished))

    def started(self, index: int) -> None:
        self._files[index] = replace(self._files[index], started=time.monotonic())
        self._report()

    def ended(self, index: int) -> None:
        self._files[index] = replace(self._files[index], ended=time.monotonic())
        self._report()

    def one_more_ended(self) -> None:
        """A file ended, whichever it was: for a step that has files done `already`."""
        self.ended(next(index for index, file in enumerate(self._files) if file.ended is None))

    def _report(self) -> None:
        if not self._files:
            return
        found = figures(self._files, began=self._began, now=time.monotonic(), at_once=self._at_once)
        if self._already is not None:
            found = replace(found, active=None)
        if isinstance(self._bar, _FiguresBar):
            self._bar.figures = _in_brackets(found)
            self._bar.n = found.percent
            self._bar.refresh()
        elif self._bar is not None:
            self._bar.update(found.done - self._bar.n)
        self._tell(Report(self._label, found))

    @staticmethod
    def _tell(report: Report) -> None:
        if (sink := _sink.get()) is not None:
            sink(report)


def _in_brackets(found: Figures) -> str:
    """A conversion's figures, as the terminal shows them after its bar, the way tqdm gives its own: files done, time
    elapsed<left, speed. Short, for a bar to fit beside them in 80 columns."""
    left = "?" if found.left is None else clock(round(found.left))
    parts = [f"{clock(round(found.elapsed))}<{left}"]
    if found.speed is not None:
        parts.append(f"{found.speed}x")
    if found.active:
        parts.append(f"{found.active} at once")
    return f"{found.done}/{found.total} [{', '.join(parts)}]"


def _summary(made: Speed, known: bool) -> str:
    """The line a finished conversion leaves; the length of its audio only when every file's is known."""
    files = f"{made.format}: {made.files} file{'' if made.files == 1 else 's'}"
    if not known:
        return f"{files} in {clock(round(made.took))}"
    speed = speed_of(made.audio, made.took)
    pace = f" ({speed}x real time)" if speed is not None else ""
    return f"{files}, {clock(round(made.audio))} of audio in {clock(round(made.took))}{pace}"
