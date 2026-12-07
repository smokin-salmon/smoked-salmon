"""Comparing the user's CD rip with the group's CD FLACs' logs before an upload (#1228).

The trackers are local fakes answering riplog and torrent from logs of our own (tests/helpers/rip_logs.py).
"""

import base64
import hashlib
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from aiolimiter import AsyncLimiter
from helpers.rip_logs import eac_log

from salmon import cfg
from salmon.trackers.base import BaseGazelleApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader.log_dupe_check import (
    GroupComparison,
    RipLogCheck,
    compare_group,
    read_album_rip,
    rip_log_check_for,
)

DISC_1 = [13499, 31499]
DISC_2 = [20000, 41000]
PEAKS = [0.987, 0.9]
GROUP_ID = 77


def _flacs(folder: Path, count: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, count + 1):
        (folder / f"{number:02} Track.flac").write_bytes(b"")


def test_two_disc_logs_are_two_discs(tmp_path: Path) -> None:
    for disc, ends in (("CD1", DISC_1), ("CD2", DISC_2)):
        _flacs(tmp_path / disc, 2)
        (tmp_path / disc / "rip.log").write_text(eac_log(ends, [0.9, 0.9]))
    read = read_album_rip(str(tmp_path))
    assert read is not None
    rip, flacs = read
    assert sorted([track.end_sector for track in disc.tracks] for disc in rip.discs) == [DISC_1, DISC_2]
    assert flacs == 4


def test_a_log_that_is_not_a_rip_log_is_left_out_with_a_line(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, [0.9, 0.9]))
    (tmp_path / "foobar.log").write_text("Playback started.\nPlayback stopped.\n")
    read = read_album_rip(str(tmp_path))
    assert read is not None
    assert len(read[0].discs) == 1
    assert "foobar.log" in capsys.readouterr().out


def test_an_album_without_a_readable_log_reads_to_none(tmp_path: Path) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "foobar.log").write_text("Playback started.\n")
    assert read_album_rip(str(tmp_path)) is None


# Fetching their logs.


def riplog_answer(log: str, torrent_id: int = 1, log_id: int = 10) -> dict[str, Any]:
    """A riplog answer as RED's and OPS's APIs give it: the raw file in base64, with its SHA-256."""
    raw = log.encode()
    return {
        "id": torrent_id,
        "log": base64.b64encode(raw).decode(),
        "log_sha256": hashlib.sha256(raw).hexdigest(),
        "logid": log_id,
        "score": 100,
        "checksum": True,
    }


SAME_LOG = riplog_answer(eac_log(DISC_1, PEAKS))


class FakeTracker(BaseGazelleApi):
    cookie = "a-cookie"

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.api_key = ""
        super().__init__()
        self._rate_limiter = AsyncLimiter(100, 1)
        self._authenticated = True


class FakeRed(FakeTracker):
    site_code = "RED"
    site_string = "RED"
    RIP_LOG_BOUNDS = RedApi.RIP_LOG_BOUNDS


class FakeOps(FakeTracker):
    site_code = "OPS"
    site_string = "OPS"
    RIP_LOG_BOUNDS = OpsApi.RIP_LOG_BOUNDS


class FakeDic(FakeTracker):
    site_code = "DIC"
    site_string = "DIC"


def cd_flac(torrent_id: int, *, log_ids: list[int] | None, score: int = 100) -> dict[str, Any]:
    found: dict[str, Any] = {
        "id": torrent_id,
        "media": "CD",
        "format": "FLAC",
        "encoding": "Lossless",
        "hasLog": True,
        "logScore": score,
        "fileList": "01 One.flac{{{20000000}}}|||02 Two.flac{{{30000000}}}|||rip.log{{{4000}}}",
    }
    if log_ids is not None:
        found["ripLogIds"] = log_ids
    return found


def group_of(count: int, *, listed: bool, group_id: int = GROUP_ID, score: int = 100) -> dict[str, Any]:
    """A torrentgroup answer of CD FLACs, its log ids listed (OPS) or not (RED)."""
    torrents = [cd_flac(n, log_ids=[n * 10] if listed else None, score=score) for n in range(1, count + 1)]
    return {"group": {"id": group_id, "name": "Album", "year": 2001}, "torrents": torrents}


@pytest.fixture
def check(tmp_path: Path) -> RipLogCheck:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, PEAKS))
    found = rip_log_check_for(str(tmp_path), "CD", "FLAC", uploads_flac=True)
    assert found is not None
    return found


async def _compare(
    tracker: type[FakeTracker],
    check: RipLogCheck,
    groups: list[dict[str, Any]],
    *,
    riplogs: dict[int, dict[str, Any] | int | None] | None = None,
    torrent_log_ids: Callable[[int], list[int]] = lambda torrent_id: [torrent_id * 10],
) -> tuple[list[GroupComparison | None], list[str]]:
    """compare_group on each group in turn against a fake.

    riplogs maps a torrent id to its riplog answer: None answers a failure, an int is the HTTP status answered.
    """
    hits: list[str] = []

    async def ajax(request: web.Request) -> web.Response:
        action = request.query["action"]
        hits.append(action)
        torrent_id = int(request.query["id"])
        if action == "torrent":
            answer = {
                "group": {"id": GROUP_ID},
                "torrent": {"id": torrent_id, "ripLogIds": torrent_log_ids(torrent_id)},
            }
            return web.json_response({"status": "success", "response": answer})
        answer = (riplogs or {}).get(torrent_id, SAME_LOG)
        if answer is None:
            return web.json_response({"status": "failure", "error": "no such log"})
        if isinstance(answer, int):
            return web.json_response({"status": "failure", "error": "bad credentials"}, status=answer)
        return web.json_response({"status": "success", "response": answer})

    app = web.Application()
    app.router.add_get("/ajax.php", ajax)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    site = tracker(f"http://127.0.0.1:{runner.addresses[0][1]}")
    try:
        return [await compare_group(check, site, group, flagged=()) for group in groups], hits
    finally:
        await site.close()
        await runner.cleanup()


def compared(tracker: type[FakeTracker], check: RipLogCheck, *groups: dict[str, Any], **kwargs: Any):
    return anyio.run(partial(_compare, tracker, check, list(groups), **kwargs))


@pytest.mark.parametrize(
    ("tracker", "listed", "count", "requests"),
    [
        (FakeOps, True, 1, ["riplog"]),
        (FakeOps, True, 5, ["riplog"] * 4),
        (FakeOps, True, 30, ["riplog"] * 4),
        (FakeRed, False, 1, ["torrent", "riplog"]),
        (FakeRed, False, 5, ["torrent", "riplog"] * 2),
        (FakeRed, False, 30, ["torrent", "riplog"] * 2),
    ],
)
def test_requests_per_upload(tracker, listed: bool, count: int, requests: list[str], check: RipLogCheck) -> None:
    (comparison,), hits = compared(tracker, check, group_of(count, listed=listed))
    assert hits == requests
    assert comparison is not None
    assert comparison.candidates == count
    first = comparison.outcomes[0]
    assert (first.compared, first.within, first.label) == (True, True, "dupe")


def test_the_cap_holds_across_two_groups_on_one_tracker(check: RipLogCheck) -> None:
    (_, second), hits = compared(FakeOps, check, group_of(5, listed=True), group_of(2, listed=True, group_id=78))
    assert hits == ["riplog"] * 4
    assert second is not None
    assert [(outcome.compared, outcome.reason) for outcome in second.outcomes] == [(False, "request cap")] * 2


def test_a_group_compared_again_sends_nothing(check: RipLogCheck) -> None:
    group = group_of(1, listed=True)
    (first, again), hits = compared(FakeOps, check, group, group)
    assert hits == ["riplog"]
    assert again is first


def test_a_failed_fetch_skips_that_candidate_only(check: RipLogCheck) -> None:
    (comparison,), hits = compared(FakeOps, check, group_of(2, listed=True), riplogs={1: None})
    assert hits == ["riplog", "riplog"]
    assert comparison is not None
    failed, fetched = comparison.outcomes
    assert failed.compared is False
    assert "could not fetch" in failed.reason
    assert (fetched.compared, fetched.within) == (True, True)


@pytest.mark.parametrize(
    "answer",
    [
        {**SAME_LOG, "log": None},
        {**SAME_LOG, "log": "not base64 at all!"},
        {**SAME_LOG, "log_sha256": "0" * 64},
    ],
    ids=["null", "not-base64", "sha256-differs"],
)
def test_a_bad_log_is_skipped(answer: dict[str, Any], check: RipLogCheck) -> None:
    (comparison,), _ = compared(FakeOps, check, group_of(1, listed=True), riplogs={1: answer})
    assert comparison is not None
    assert comparison.outcomes[0].compared is False


def test_on_red_another_log_count_stops_after_the_torrent_call(check: RipLogCheck) -> None:
    (comparison,), hits = compared(FakeRed, check, group_of(1, listed=False), torrent_log_ids=lambda _: [10, 11])
    assert hits == ["torrent"]
    assert comparison is not None
    assert comparison.outcomes[0].compared is False
    assert "2 logs" in comparison.outcomes[0].reason


def test_a_session_turned_away_sends_nothing_more(check: RipLogCheck) -> None:
    (comparison,), hits = compared(FakeOps, check, group_of(3, listed=True), riplogs={1: 401})
    assert hits == ["riplog"]
    assert comparison is not None
    assert [outcome.compared for outcome in comparison.outcomes] == [False, False, False]
    assert {outcome.reason for outcome in comparison.outcomes} == {"the tracker turned the session away"}


@pytest.mark.parametrize(("their_score", "label"), [(100, "dupe"), (50, "trump")])
def test_the_same_log_is_a_likely_dupe_unless_ours_scores_better(
    their_score: int, label: str, check: RipLogCheck
) -> None:
    assert check.rip.score == 100
    (comparison,), _ = compared(FakeOps, check, group_of(1, listed=True, score=their_score))
    assert comparison is not None
    assert comparison.outcomes[0].label == label


def test_another_mastering_is_not_within(check: RipLogCheck) -> None:
    other = riplog_answer(eac_log([e + 300 for e in DISC_1], PEAKS))
    (comparison,), _ = compared(FakeOps, check, group_of(1, listed=True), riplogs={1: other})
    assert comparison is not None
    assert (comparison.outcomes[0].compared, comparison.outcomes[0].within) == (True, False)


def test_a_tracker_without_bounds_compares_nothing(check: RipLogCheck) -> None:
    (comparison,), hits = compared(FakeDic, check, group_of(1, listed=True))
    assert comparison is None
    assert hits == []


@pytest.mark.parametrize(
    ("setting", "source", "fmt", "uploads_flac", "log", "checked"),
    [
        (True, "CD", "FLAC", True, True, True),
        (False, "CD", "FLAC", True, True, False),
        (True, "WEB", "FLAC", True, True, False),
        (True, "CD", "MP3", True, True, False),
        (True, "CD", "FLAC", False, True, False),
        (True, "CD", "FLAC", True, False, False),
    ],
)
def test_rip_log_check_for(
    setting: bool,
    source: str,
    fmt: str,
    uploads_flac: bool,
    log: bool,
    checked: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg.upload, "compare_rip_logs", setting)
    _flacs(tmp_path, 2)
    if log:
        (tmp_path / "rip.log").write_text(eac_log(DISC_1, PEAKS))
    found = rip_log_check_for(str(tmp_path), source, fmt, uploads_flac=uploads_flac)
    assert (found is not None) is checked
