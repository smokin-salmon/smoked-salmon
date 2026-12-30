"""The progress bar a salmon web job gives its page (#1310): what the job holds, and the events that carry it."""

import asyncio
import json
import threading
import time
from collections.abc import Callable
from typing import Any

import anyio
import pytest
from aiohttp.test_utils import TestClient
from helpers.webui_jobs import AUTH, SECRETS, Params, Run, _finished, _log, _start, _until, _with_app
from test_webui_jobs import kind  # noqa: F401 (a fixture)

from salmon import cfg
from salmon.common.files import process_files
from salmon.common.progress import Audio, Figures, Report
from salmon.webui import progress
from salmon.webui.jobs import JobManager


async def _short(_name: str, _index: int) -> None:
    await anyio.sleep(0.01)


def _report(done: int, active: int) -> Report:
    return Report("Checking", Figures(total=9, done=done, active=active, percent=10 * done, elapsed=1))


def test_a_files_end_and_the_next_ones_start_are_one_event() -> None:
    # Else "3 at once" would show as 3, 2, 3 at the end of every file.
    events: list[dict[str, Any]] = []

    async def run() -> None:
        shown = progress.JobProgress(events.append)
        shown.take(_report(1, 2), time.monotonic())
        shown.take(_report(1, 3), time.monotonic())
        await asyncio.sleep(progress.GATHER * 3)

    anyio.run(run)

    assert [event["progress"]["active"] for event in events] == [3]


async def _progress_events(client: TestClient, kind_name: str) -> list[dict[str, Any]]:
    """The progress events of a job of this kind, then its finished one."""
    events: list[dict[str, Any]] = []
    async with client.ws_connect("/api/ws", headers=AUTH) as socket:
        await _start(client, kind_name)
        while not events or events[-1]["event"] != "finished":
            event = json.loads((await socket.receive(timeout=10)).data)
            if event["event"] in ("progress", "finished"):
                events.append(event)
    return events


def test_a_jobs_steps_reach_the_page_as_they_go(
    kind: Callable[[str, Run], None],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg.upload, "simultaneous_threads", 1)
    monkeypatch.setattr(progress, "PERIOD", 0)
    monkeypatch.setattr(progress, "GATHER", 0)

    async def run(_params: Params) -> None:
        await process_files(["a", "b"], _short, "Transcoding to V0", audio=Audio("V0", [200.0, 100.0]))
        # As an upload goes on after its conversion: the end of the step is an event of its own.
        await anyio.sleep(0.2)

    kind("steps", run)

    async def test(client: TestClient, _manager: JobManager) -> None:
        *events, finished = await _progress_events(client, "steps")
        shown = [event["progress"] for event in events]
        first = shown[0]
        assert {key: first[key] for key in ("label", "total", "done", "percent", "speed", "left")} == {
            "label": "Transcoding to V0",
            "total": 2,
            "done": 0,
            "percent": 0,
            "speed": None,
            "left": None,
        }
        assert [each["percent"] for each in shown if each] == sorted(each["percent"] for each in shown if each)
        half = next(each for each in shown if each and each["done"] == 1)
        assert half["percent"] == 66
        assert half["speed"] > 0
        # 0 when the second file already took longer than the first, on a busy machine.
        assert half["left"] is not None
        # The step's end: no bar, its speed instead, which the finished job keeps.
        assert shown[-1] is None
        (row,) = events[-1]["speeds"]
        assert (row["format"], row["files"], row["audio"]) == ("V0", 2, 300)
        assert row["speed"] == pytest.approx(300 / row["took"], rel=0.01)
        assert (finished["job"]["progress"], finished["job"]["speeds"]) == (None, [row])

    _with_app(test)


def test_many_files_done_at_once_end_with_the_last_count_in_a_few_events(
    kind: Callable[[str, Run], None],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(progress, "PERIOD", 0.05)

    async def run(_params: Params) -> None:
        async def work(name: str, _index: int) -> None:
            # The last file goes on long after the others: their count must not wait for it.
            await anyio.sleep(0.4 if name == "last" else 0)

        await process_files([*map(str, range(200)), "last"], work, "Checking")

    kind("burst", run)

    async def test(client: TestClient, _manager: JobManager) -> None:
        events = await _progress_events(client, "burst")
        counts = [event["progress"]["done"] for event in events[:-1] if event["progress"]]
        assert counts[-1] in (200, 201)
        assert 200 in counts
        assert len(events) < 30

    _with_app(test)


def test_a_page_opened_midway_gets_the_time_elapsed_until_then(
    kind: Callable[[str, Run], None],  # noqa: F811
) -> None:
    go = asyncio.Event()

    async def run(_params: Params) -> None:
        async def work(_name: str, _index: int) -> None:
            while not go.is_set():
                await asyncio.sleep(0.01)

        await process_files(["a"], work, "Checking")

    kind("midway", run)

    async def test(client: TestClient, manager: JobManager) -> None:
        async def listed() -> dict[str, Any]:
            return (await (await client.get("/api/jobs", headers=AUTH)).json())["jobs"][0]["progress"]

        job_id = await _start(client, "midway")
        await _until(lambda: (manager.jobs[job_id].summary()["progress"] or {}).get("active") == 1)
        before = await listed()
        await asyncio.sleep(0.3)
        after = await listed()
        # No file started or ended in between: the time goes on all the same.
        assert after["elapsed"] - before["elapsed"] >= 0.25
        assert (after["done"], after["active"]) == (0, 1)
        go.set()
        await _finished(manager, job_id)

    _with_app(test)


def test_a_format_made_twice_adds_up_in_one_row(kind: Callable[[str, Run], None]) -> None:  # noqa: F811
    async def run(_params: Params) -> None:
        for made in ("16-bit", "V0", "16-bit"):
            await process_files(["a"], _short, f"Making {made}", audio=Audio(made, [60.0]))

    kind("twice", run)

    async def test(client: TestClient, manager: JobManager) -> None:
        job = await _finished(manager, await _start(client, "twice"))
        rows = job.summary()["speeds"]
        assert [(row["format"], row["files"], row["audio"]) for row in rows] == [("16-bit", 2, 120), ("V0", 1, 60)]

    _with_app(test)


@pytest.mark.parametrize("how", ["fails", "cancelled"])
def test_a_step_cut_short_leaves_no_bar_and_no_speed(kind: Callable[[str, Run], None], how: str) -> None:  # noqa: F811
    async def run(_params: Params) -> None:
        async def work(_name: str, _index: int) -> None:
            if how == "fails":
                raise ValueError("broken")
            await anyio.sleep_forever()

        await process_files(["a", "b"], work, "Transcoding to V0", audio=Audio("V0", [60.0, 60.0]))

    kind("short", run)

    async def test(client: TestClient, manager: JobManager) -> None:
        job_id = await _start(client, "short")
        if how == "cancelled":
            await _until(lambda: manager.jobs[job_id].summary()["progress"] is not None)
            manager.cancel(job_id)
        job = await _finished(manager, job_id)
        assert job.status == ("failed" if how == "fails" else "cancelled")
        assert (job.summary()["progress"], job.summary()["speeds"]) == (None, [])
        # Nothing held back comes after the job's end.
        await asyncio.sleep(progress.PERIOD * 2)
        assert job.summary()["progress"] is None

    _with_app(test)


def test_a_steps_label_is_redacted(
    kind: Callable[[str, Run], None],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg.tracker.red, "api_key", SECRETS["api_key"])

    async def run(_params: Params) -> None:
        secret = SECRETS["api_key"]
        await process_files(["a"], _short, f"Making {secret}", audio=Audio(secret, [60.0]))
        await anyio.sleep(0.2)

    kind("secret", run)

    async def test(client: TestClient, _manager: JobManager) -> None:
        events = await _progress_events(client, "secret")
        assert len(events) > 1
        assert SECRETS["api_key"] not in json.dumps(events)

    _with_app(test)


@pytest.mark.parametrize("audio", [None, Audio("V0", [60.0] * 6)], ids=["check", "conversion"])
def test_a_bar_is_one_line_of_the_log_while_another_job_shows_one(
    kind: Callable[[str, Run], None],  # noqa: F811
    audio: Audio | None,
) -> None:
    # tqdm gives a second bar of the process a line further down, and starts a new one each time it draws it.
    gate = threading.Event()

    async def run(params: Params) -> None:
        async def held(_name: str, _index: int) -> None:
            while not gate.is_set():
                await asyncio.sleep(0.01)

        if params.name == "first":
            await process_files(["a"], held, "Held")
        else:
            await process_files(list("abcdef"), _short, "Working", audio=audio)

    kind("bars", run)

    async def test(client: TestClient, manager: JobManager) -> None:
        first = await _start(client, "bars", name="first")
        await _until(lambda: manager.jobs[first].summary()["progress"] is not None)
        second = await _finished(manager, await _start(client, "bars", name="second"))
        gate.set()
        await _finished(manager, first)
        (line,) = [line for line in _log(second) if "Working" in line]
        assert "100%" in line
        assert len([line for line in _log(manager.jobs[first]) if "Held" in line]) == 1

    _with_app(test)


def test_a_job_without_steps_has_neither(kind: Callable[[str, Run], None]) -> None:  # noqa: F811
    async def run(_params: Params) -> None:
        return None

    kind("plain", run)

    async def test(client: TestClient, manager: JobManager) -> None:
        job = await _finished(manager, await _start(client, "plain"))
        assert (job.summary()["progress"], job.summary()["speeds"]) == (None, [])

    _with_app(test)
