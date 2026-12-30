"""How far a step over an album's files is and how fast it goes (#1310): its figures, and what process_files reports."""

import contextlib
import re
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import anyio
import anyio.lowlevel
import asyncclick as click
import pytest

from salmon import cfg
from salmon.common.files import process_files
from salmon.common.progress import Audio, FileTimes, Report, Speed, Step, figures, reporting, speed_of


def _done(duration: float, started: float, ended: float) -> FileTimes:
    return FileTimes(duration, started, ended)


def _running(duration: float, started: float) -> FileTimes:
    return FileTimes(duration, started, None)


def _waiting(duration: float) -> FileTimes:
    return FileTimes(duration, None, None)


# The figures


def test_half_of_an_album_of_equal_files() -> None:
    files = [_done(100, 0, 10), _done(100, 0, 10), _running(100, 10), _running(100, 10)]

    found = figures(files, began=0, now=10, at_once=2)

    assert (found.done, found.total, found.active, found.percent) == (2, 4, 2, 50)
    assert found.elapsed == 10
    # 200 s of audio in 10 s; each file takes 10 s, and the two left run together.
    assert found.speed == 20
    assert found.left == pytest.approx(10)


def test_no_speed_nor_time_left_before_a_first_file_is_done() -> None:
    found = figures([_running(100, 0), _waiting(100)], began=0, now=4, at_once=1)

    assert (found.done, found.percent, found.elapsed) == (0, 0, 4)
    assert (found.speed, found.left) == (None, None)


def test_the_progress_is_weighed_by_the_length_of_the_files() -> None:
    # Three of the four files, but a quarter of the audio.
    files = [_done(100, 0, 5), _done(100, 5, 10), _done(100, 10, 15), _running(900, 15)]

    assert figures(files, began=0, now=15, at_once=1).percent == 25


def test_a_long_last_track_is_counted_in_full() -> None:
    # Three at once at 10x each. Audio left over the speed so far (30x) would say 40 s; the one encoder left needs 120.
    files = [_done(300, 0, 30), _done(300, 0, 30), _done(300, 0, 30), _running(1200, 30)]

    assert figures(files, began=0, now=30, at_once=3).left == pytest.approx(120)


def test_the_time_a_file_has_run_is_taken_off_what_it_needs() -> None:
    files = [_done(100, 0, 10), _running(100, 10)]

    assert figures(files, began=0, now=14, at_once=1).left == pytest.approx(6)


def test_a_file_slower_than_the_others_leaves_no_negative_time() -> None:
    files = [_done(100, 0, 10), _running(100, 10)]

    assert figures(files, began=0, now=60, at_once=1).left == 0


def test_a_file_of_unknown_length_leaves_the_count_of_files_only() -> None:
    files = [_done(0, 0, 5), _done(300, 0, 5), _running(300, 5), _waiting(300)]

    found = figures(files, began=0, now=5, at_once=2)

    assert found.percent == 50
    assert (found.speed, found.left) == (None, None)


def test_a_hundred_percent_is_every_file_done() -> None:
    files = [_done(9999, 0, 10), _running(1, 10)]

    assert figures(files, began=0, now=10, at_once=1).percent == 99
    assert figures([_done(9999, 0, 10), _done(1, 10, 11)], began=0, now=11, at_once=1).percent == 100


def test_a_step_with_no_file_is_done() -> None:
    found = figures([], began=0, now=0, at_once=3)

    assert (found.done, found.total, found.percent, found.speed, found.left) == (0, 0, 100, None, None)


def test_files_done_in_no_time_give_no_speed() -> None:
    found = figures([_done(100, 0, 0), _waiting(100)], began=0, now=0, at_once=1)

    assert (found.speed, found.left) == (None, None)


@pytest.mark.parametrize(
    ("audio", "took", "speed"), [(2911, 111, 26), (999, 100, 10), (34, 10, 3.4), (0, 10, None), (100, 0, None)]
)
def test_a_speed_has_a_decimal_only_below_ten(audio: float, took: float, speed: float | None) -> None:
    # As it is shown: 26, not 26.0.
    assert str(speed_of(audio, took)) == str(speed)


# What process_files reports


def _reports(names: list[str], work: Callable[[str, int], Any], **kwargs: Any) -> list[Report]:
    """The reports of process_files over these names, whether it failed or not."""
    found: list[Report] = []

    async def run() -> None:
        with reporting(found.append), contextlib.suppress(ExceptionGroup):
            await process_files(names, work, "Working", **kwargs)

    anyio.run(run)
    return found


async def _quick(_name: str, _index: int) -> None:
    await anyio.lowlevel.checkpoint()


def test_a_step_reports_each_start_and_end_and_its_own_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg.upload, "simultaneous_threads", 1)

    found = _reports(["a", "b"], _quick)

    assert {report.label for report in found} == {"Working"}
    assert [(f.done, f.active, f.percent) if (f := report.figures) else None for report in found] == [
        (0, 0, 0),
        (0, 1, 0),
        (1, 0, 50),
        (1, 1, 50),
        (2, 0, 100),
        None,
    ]
    # Files only: no lengths were given.
    assert all(report.figures is None or report.figures.speed is None for report in found)
    assert found[-1].finished is None


def test_the_files_at_once_are_those_worked_on_not_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg.upload, "simultaneous_threads", 3)

    async def slow(_name: str, _index: int) -> None:
        await anyio.sleep(0.01)

    active = [report.figures.active for report in _reports(list("abcd"), slow) if report.figures]

    assert max(count for count in active if count is not None) == 3
    assert active[-1] == 0


def test_a_step_given_the_audio_ends_with_its_speed() -> None:
    async def slow(_name: str, _index: int) -> None:
        await anyio.sleep(0.01)

    finished = _reports(["a", "b"], slow, audio=Audio("V0", [200.0, 100.0]))[-1].finished

    assert finished is not None
    assert (finished.format, finished.files, finished.audio) == ("V0", 2, 300)
    assert finished.took >= 0.01


def test_a_step_that_fails_ends_without_a_speed() -> None:
    async def failing(name: str, _index: int) -> None:
        if name == "b":
            raise ValueError(name)

    last = _reports(["a", "b"], failing, audio=Audio("V0", [200.0, 100.0]))[-1]

    assert (last.figures, last.finished) == (None, None)


def test_a_cancelled_step_ends_without_a_speed() -> None:
    found: list[Report] = []

    async def run() -> None:
        with reporting(found.append), anyio.move_on_after(0.05):

            async def endless(_name: str, _index: int) -> None:
                await anyio.sleep_forever()

            await process_files(["a"], endless, "Working", audio=Audio("V0", [200.0]))

    anyio.run(run)

    assert found[-1] == Report("Working", None, None)


def test_work_nobody_waits_for_reports_nothing() -> None:
    found = _reports(["a", "b"], _quick, on_done=lambda: None)

    assert found == []


def test_a_step_without_files_shows_no_bar() -> None:
    found = _reports([], _quick)

    assert [report for report in found if report.figures] == []


def test_the_terminal_shows_the_figures_and_a_line_once_done(capfd: pytest.CaptureFixture[str]) -> None:
    async def slow(_name: str, _index: int) -> None:
        await anyio.sleep(0.01)

    async def run() -> None:
        await process_files(["a", "b"], slow, "Transcoding to V0", audio=Audio("V0", [200.0, 100.0]))

    anyio.run(run)

    out, err = capfd.readouterr()
    assert out.startswith("V0: 2 files, 5:00 of audio in 0:0")
    assert out.rstrip().endswith("x real time)")
    assert "Transcoding to V0: 100%|" in err
    assert "| 2/2 [0:0" in err
    assert "2 at once" in err


@pytest.mark.parametrize("label", ["Transcoding to V0", "Converting to 24-bit 96 kHz"])
def test_the_figures_and_a_bar_fit_a_terminal_of_80_columns(label: str) -> None:
    with Step(label, 214, at_once=16, audio=Audio("made", [200.0] * 214)) as step:
        assert step._bar is not None
        step._bar.ncols = 79  # what tqdm takes for 80 columns
        step._began -= 4213
        for index in range(101):
            step._files[index] = replace(step._files[index], started=step._began, ended=step._began + 640)
        for index in range(101, 117):
            step.started(index)
        shown = click.unstyle(str(step._bar))

    assert "101/214 [70:13<" in shown
    assert shown.endswith("x, 16 at once]")
    assert re.search(r"\|.{3,}\| ", shown), shown


def test_a_conversion_of_unknown_length_says_only_how_long_it_took(capfd: pytest.CaptureFixture[str]) -> None:
    found = _reports(["a"], _quick, audio=Audio("V0", [0.0]))

    printed = capfd.readouterr().out
    assert found[-1].finished is None
    assert printed == "V0: 1 file in 0:00\n"


def test_speeds_of_one_format_add_up() -> None:
    assert Speed("V0", 12, 2400, 100) + Speed("V0", 10, 1200, 20) == Speed("V0", 22, 3600, 120)
