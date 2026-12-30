"""How many files a salmon web job works on at once: read from config.toml as it starts, and saved on the Settings
page (#1310, ADR 0008). Each test edits a copy of the config in tmp_path, never the one the run loaded.
"""

import asyncio
import os
import threading
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp.test_utils import TestClient, TestServer
from helpers.webui_jobs import AUTH, TOKEN, Params, Run, _finished, _start, _until
from test_webui_jobs import kind  # noqa: F401 (a fixture)

import salmon.config
from salmon import cfg
from salmon.common.files import files_at_once, process_files
from salmon.config.edit import update_files_at_once
from salmon.prepared import Prepared
from salmon.webui import jobs, server
from salmon.webui import settings as settings_route
from salmon.webui.jobs import JobKind, JobManager

ROUTE = "/api/settings/processing"


@pytest.fixture
def config(tmp_path: Path) -> Path:
    assert salmon.config.loaded_config_path is not None
    path = tmp_path / "config.toml"
    path.write_text(salmon.config.loaded_config_path.read_text(encoding="utf-8"), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def eight_cpus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8)


def _web(config: Path, test: Callable[[TestClient, JobManager], Awaitable[None]], max_jobs: int = 2) -> None:
    async def main() -> None:
        app = server.create_app(TOKEN, "127.0.0.1", [], config_path=config, max_jobs=max_jobs)
        async with TestClient(TestServer(app, host="127.0.0.1")) as client:
            await test(client, app[server.JOBS])

    anyio.run(main)


# What a job runs with


def test_the_command_line_uses_the_config_as_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg.upload, "simultaneous_threads", 6)

    assert files_at_once() == 6


def test_a_job_works_on_as_many_files_as_the_file_says_when_it_starts(
    config: Path,
    kind: Callable[[str, Run], None],  # noqa: F811
) -> None:
    gate = threading.Event()

    async def run(params: Params) -> int:
        """The most files at work at the same time, once the gate is open for the first job."""
        running, most = 0, 0

        async def work(_name: str, _index: int) -> None:
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.02)
            running -= 1

        while params.name == "first" and not gate.is_set():
            await asyncio.sleep(0.01)
        await process_files(list("abcdefgh"), work, "Working")
        return most

    kind("works", run)

    async def test(client: TestClient, manager: JobManager) -> None:
        update_files_at_once(config, 2)
        first = await _start(client, "works", name="first")
        await _until(lambda: manager.jobs[first].status == "running" and manager.jobs[first]._task is not None)
        await asyncio.sleep(0.1)
        update_files_at_once(config, 5)
        second = await _finished(manager, await _start(client, "works", name="second"))
        gate.set()
        # The running job keeps its number.
        ended = await _finished(manager, first)
        assert (ended.result, second.result) == (2, 5)

    _web(config, test)


def test_a_number_the_file_cannot_mean_fails_the_job_and_names_the_file(
    config: Path,
    kind: Callable[[str, Run], None],  # noqa: F811
) -> None:
    async def run(_params: Params) -> None:
        raise AssertionError("the job ran")

    kind("never", run)
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("[upload]\n", "[upload]\nsimultaneous_threads = 0\n"), encoding="utf-8")

    async def test(client: TestClient, manager: JobManager) -> None:
        job = await _finished(manager, await _start(client, "never"))
        assert job.status == "failed"
        assert job.error is not None
        assert str(config) in job.error and "simultaneous_threads" in job.error

    _web(config, test)


@pytest.mark.parametrize(("broken", "expected"), [(False, 5), (True, 3)], ids=["read", "unreadable"])
def test_a_preparation_reads_the_number_too(
    config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool, expected: int
) -> None:
    gate, found = threading.Event(), []

    async def run(_params: Params) -> None:
        while not gate.is_set():
            await asyncio.sleep(0.01)

    async def prepare(_params: Params, _prepared: Prepared) -> None:
        found.append(files_at_once())

    monkeypatch.setitem(
        jobs.KINDS,
        "prepares",
        JobKind("prepares", Params, run, title=lambda p: p.name, folder=lambda p: p.folder, prepare=prepare),
    )
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    update_files_at_once(config, 5)

    async def test(client: TestClient, manager: JobManager) -> None:
        first = await _start(client, "prepares", folder=str(tmp_path / "a"))
        await _until(lambda: manager.jobs[first]._task is not None)
        await asyncio.sleep(0.1)
        if broken:
            config.write_text("[upload", encoding="utf-8")
        await _start(client, "prepares", folder=str(tmp_path / "b"))
        await _until(lambda: bool(found))
        gate.set()

    # The number salmon started with, when the file cannot be read: the job itself then says what is wrong.
    monkeypatch.setattr(cfg.upload, "simultaneous_threads", 3)
    _web(config, test, max_jobs=1)

    assert found == [expected]


# The Settings page


def test_the_page_gets_the_number_and_its_bounds(config: Path) -> None:
    async def test(client: TestClient, _manager: JobManager) -> None:
        answer = await (await client.get(ROUTE, headers=AUTH)).json()
        assert answer == {"files_at_once": 3, "highest": 8, "max_jobs": 2, "writable": True, "error": None}

    _web(config, test)


def test_a_save_changes_the_file_and_answers_the_new_number(config: Path) -> None:
    async def test(client: TestClient, _manager: JobManager) -> None:
        response = await client.post(ROUTE, json={"files_at_once": 8}, headers=AUTH)
        assert response.status == 200, await response.text()
        assert (await response.json())["files_at_once"] == 8

    _web(config, test)

    assert tomllib.loads(config.read_text(encoding="utf-8"))["upload"]["simultaneous_threads"] == 8


def test_a_number_above_the_cpus_set_by_hand_is_kept_and_may_be_saved(config: Path) -> None:
    update_files_at_once(config, 20)

    async def test(client: TestClient, _manager: JobManager) -> None:
        answer = await (await client.get(ROUTE, headers=AUTH)).json()
        assert (answer["files_at_once"], answer["highest"]) == (20, 20)
        same = await client.post(ROUTE, json={"files_at_once": 20}, headers=AUTH)
        above = await client.post(ROUTE, json={"files_at_once": 21}, headers=AUTH)
        assert (same.status, above.status) == (200, 422)

    _web(config, test)


@pytest.mark.parametrize("started_with", [None, 6], ids=["the default", "set by hand"])
def test_a_lower_number_saved_can_be_put_back(
    config: Path, monkeypatch: pytest.MonkeyPatch, started_with: int | None
) -> None:
    # On a machine with fewer CPUs than the number: each save lowered the highest the page takes.
    monkeypatch.setattr(os, "process_cpu_count", lambda: 1)
    if started_with:
        update_files_at_once(config, started_with)
        monkeypatch.setattr(cfg.upload, "simultaneous_threads", started_with)
    first = started_with or 3

    async def test(client: TestClient, _manager: JobManager) -> None:
        answer = await (await client.get(ROUTE, headers=AUTH)).json()
        assert answer["files_at_once"] == first
        for count in (1, first):
            response = await client.post(ROUTE, json={"files_at_once": count}, headers=AUTH)
            assert response.status == 200, await response.text()
            assert (await response.json())["highest"] == first

    _web(config, test)


def test_a_higher_number_set_by_hand_while_the_server_runs_can_be_put_back(config: Path) -> None:
    async def test(client: TestClient, _manager: JobManager) -> None:
        update_files_at_once(config, 20)
        for count in (4, 20):
            response = await client.post(ROUTE, json={"files_at_once": count}, headers=AUTH)
            assert response.status == 200, await response.text()
            answer = await response.json()
            assert (answer["files_at_once"], answer["highest"]) == (count, 20)

    _web(config, test)


def test_two_saves_at_once_cannot_lose_a_replaced_number(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The number to go back to is read and written again: only on the server's loop can no other save come between."""
    written_in: list[threading.Thread] = []

    class Watched(settings_route._Settings):
        def __setattr__(self, name: str, value: object) -> None:
            if name == "highest_kept":
                written_in.append(threading.current_thread())
            super().__setattr__(name, value)

    monkeypatch.setattr(settings_route, "_Settings", Watched)

    async def test(client: TestClient, _manager: JobManager) -> None:
        written_in.clear()  # The one of the server's start.
        update_files_at_once(config, 20)
        response = await client.post(ROUTE, json={"files_at_once": 4}, headers=AUTH)
        assert response.status == 200, await response.text()
        assert (await response.json())["highest"] == 20
        assert written_in == [threading.current_thread()]

    _web(config, test)


def test_a_mistyped_number_corrected_by_hand_is_not_offered_any_more(config: Path) -> None:
    async def test(client: TestClient, _manager: JobManager) -> None:
        for count, highest in ((400, 400), (4, 8)):
            update_files_at_once(config, count)
            answer = await (await client.get(ROUTE, headers=AUTH)).json()
            assert (answer["files_at_once"], answer["highest"]) == (count, highest)
        response = await client.post(ROUTE, json={"files_at_once": 400}, headers=AUTH)
        assert response.status == 422

    _web(config, test)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"files_at_once": 0}, 422),
        ({"files_at_once": -1}, 422),
        ({"files_at_once": 9}, 422),
        ({"files_at_once": "4"}, 400),
        ({"files_at_once": True}, 400),
        ({"files_at_once": None}, 400),
        ({}, 400),
        ({"files_at_once": 4, "yes_all": True}, 400),
    ],
)
def test_a_refused_save_changes_nothing(config: Path, body: dict[str, Any], status: int) -> None:
    before = config.read_bytes()

    async def test(client: TestClient, _manager: JobManager) -> None:
        response = await client.post(ROUTE, json=body, headers=AUTH)
        assert response.status == status
        assert (await response.json())["detail"]

    _web(config, test)

    assert config.read_bytes() == before


def test_a_file_salmon_may_not_write_is_shown_so_and_not_changed(config: Path) -> None:
    config.chmod(0o444)

    async def test(client: TestClient, _manager: JobManager) -> None:
        answer = await (await client.get(ROUTE, headers=AUTH)).json()
        assert answer["writable"] is False
        response = await client.post(ROUTE, json={"files_at_once": 4}, headers=AUTH)
        assert response.status == 422
        assert "edit it by hand" in (await response.json())["detail"]

    _web(config, test)


def test_a_file_that_cannot_be_read_is_reported_and_no_save_taken(config: Path) -> None:
    config.write_text("[upload", encoding="utf-8")

    async def test(client: TestClient, _manager: JobManager) -> None:
        answer = await (await client.get(ROUTE, headers=AUTH)).json()
        assert answer["files_at_once"] is None
        assert str(config) in answer["error"]
        response = await client.post(ROUTE, json={"files_at_once": 4}, headers=AUTH)
        assert response.status == 422

    _web(config, test)


def test_the_setting_needs_a_login_json_and_this_sites_origin(config: Path) -> None:
    before = config.read_bytes()

    async def test(client: TestClient, _manager: JobManager) -> None:
        body = {"files_at_once": 4}
        elsewhere = {**AUTH, "Origin": "https://elsewhere.example"}
        read_logged_out = await client.get(ROUTE)
        saved_logged_out = await client.post(ROUTE, json=body)
        not_json = await client.post(ROUTE, data='{"files_at_once": 4}', headers=AUTH)
        other_origin = await client.post(ROUTE, json=body, headers=elsewhere)
        assert (read_logged_out.status, saved_logged_out.status) == (401, 401)
        assert (not_json.status, other_origin.status) == (415, 403)

    _web(config, test)

    assert config.read_bytes() == before


def test_a_machine_that_does_not_say_its_cpus_still_offers_the_present_number(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "process_cpu_count", lambda: None)
    update_files_at_once(config, 4)

    async def test(client: TestClient, _manager: JobManager) -> None:
        answer = await (await client.get(ROUTE, headers=AUTH)).json()
        assert (answer["files_at_once"], answer["highest"]) == (4, 4)

    _web(config, test)
