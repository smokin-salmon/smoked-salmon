"""Comparing the user's CD rip with the group's CD FLACs' logs before an upload (#1228).

The trackers are local fakes answering riplog and torrent from logs of our own (tests/helpers/rip_logs.py).
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from importlib import import_module
from pathlib import Path
from typing import Any

import anyio
import asyncclick as click
import pytest
from aiohttp import web
from aiolimiter import AsyncLimiter
from helpers.rip_logs import appended, eac_log, riplog_answer, xld_log
from helpers.uploader_dry_run import GROUP_ID as DRY_RUN_GROUP_ID
from helpers.uploader_dry_run import RLS_DATA, _album, _returning_async, _run_up, album_file_list
from helpers.uploader_dry_run import FakeTracker as DryRunTracker
from helpers.user_scripts import Script, configure
from test_run_exit_status import dirs  # noqa: F401 (a fixture)

from salmon import cfg, interaction
from salmon.trackers.base import BaseGazelleApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader import _recheck_group, _take_group_search, log_dupe_check
from salmon.uploader.dupe_checker import (
    _confirm_group_id,
    _group_as_result,
    fetch_existing_group_candidates_in_background,
    recheck_edition,
)
from salmon.uploader.log_dupe_check import (
    GroupComparison,
    RipLogCheck,
    compare_group,
    read_album_rip,
    rip_log_check_for,
    rip_logs_after_script,
)
from salmon.uploader.log_dupes import Rip

DISC_1 = [13499, 31499]
DISC_2 = [20000, 41000]
PEAKS = [0.987, 0.9]
GROUP_ID = 77


def read_rip(path: Path) -> tuple[Rip, int] | None:
    return anyio.run(read_album_rip, str(path))


def check_for(
    path: Path, source: str = "CD", fmt: str = "FLAC", *, uploads_flac: bool = True, skip_log_check: bool = False
) -> RipLogCheck | None:
    found = partial(rip_log_check_for, str(path), source, fmt, uploads_flac=uploads_flac, skip_log_check=skip_log_check)
    return anyio.run(found)


def after_script(
    check: RipLogCheck | None, path: Path, *, source: str = "CD", skip_log_check: bool = False
) -> RipLogCheck | None:
    found = partial(
        rip_logs_after_script, check, str(path), source, "FLAC", uploads_flac=True, skip_log_check=skip_log_check
    )
    return anyio.run(found)


def _flacs(folder: Path, count: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, count + 1):
        (folder / f"{number:02} Track.flac").write_bytes(b"")


def test_two_disc_logs_are_two_discs(tmp_path: Path) -> None:
    for disc, ends in (("CD1", DISC_1), ("CD2", DISC_2)):
        _flacs(tmp_path / disc, 2)
        (tmp_path / disc / "rip.log").write_text(eac_log(ends, [0.9, 0.9]))
    read = read_rip(tmp_path)
    assert read is not None
    rip, flacs = read
    assert sorted([track.end_sector for track in disc.tracks] for disc in rip.discs) == [DISC_1, DISC_2]
    assert flacs == 4


def test_a_log_that_is_not_a_rip_log_is_left_out_with_a_line(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, [0.9, 0.9]))
    (tmp_path / "foobar.log").write_text("Playback started.\nPlayback stopped.\n")
    read = read_rip(tmp_path)
    assert read is not None
    assert len(read[0].discs) == 1
    assert "foobar.log" in capsys.readouterr().out


# Two XLD logs pasted into one file: cambia 0.2.0 panics on it (xld_parser.rs:331), which aborts Python itself.
PASTED_XLD = xld_log(DISC_1, PEAKS) + "\n" + xld_log(DISC_2, PEAKS)


def test_a_log_cambia_would_crash_on_is_left_out_with_a_line(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, PEAKS))
    (tmp_path / "pasted.log").write_text(PASTED_XLD)
    read = read_rip(tmp_path)
    assert read is not None
    assert len(read[0].discs) == 1
    assert "Left out of the rip log comparison: cambia could not read pasted.log" in capsys.readouterr().out


def test_skip_log_check_skips_the_comparison(tmp_path: Path) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, PEAKS))
    assert check_for(tmp_path) is not None
    assert check_for(tmp_path, skip_log_check=True) is None
    assert after_script(None, tmp_path, skip_log_check=True) is None


def test_appended_logs_without_a_toc_leave_no_rip_with_a_line(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _flacs(tmp_path, 4)
    (tmp_path / "rip.log").write_text(appended(eac_log(DISC_1, PEAKS, toc=False), eac_log(DISC_2, PEAKS, toc=False)))
    assert read_rip(tmp_path) is None
    assert "No rip log comparison: rip.log holds appended logs without a TOC" in capsys.readouterr().out


def test_after_pre_torrent_the_rip_is_read_again_and_the_budget_kept(tmp_path: Path) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, PEAKS))
    before = check_for(tmp_path)
    assert before is not None
    before.spent["RED"] = 3
    before.refused.add(("RED", GROUP_ID))
    before.results[("RED", GROUP_ID)] = None
    (tmp_path / "rip.log").write_text(eac_log(DISC_2, PEAKS))
    after = after_script(before, tmp_path)
    assert after is not None
    assert [track.end_sector for track in after.rip.discs[0].tracks] == DISC_2
    assert (after.spent, after.refused, after.results) == ({"RED": 3}, {("RED", GROUP_ID)}, {})
    (tmp_path / "rip.log").unlink()
    assert after_script(after, tmp_path) is None


def test_after_pre_torrent_a_log_it_added_is_compared(tmp_path: Path) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, PEAKS))
    added = after_script(None, tmp_path)
    assert added is not None
    assert added.spent == {}
    assert after_script(None, tmp_path, source="WEB") is None


def test_an_album_without_a_readable_log_reads_to_none(tmp_path: Path) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "foobar.log").write_text("Playback started.\n")
    assert read_rip(tmp_path) is None


# Fetching their logs.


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


def cd_flac(torrent_id: int, *, log_ids: list[int] | None, score: int | None = 100) -> dict[str, Any]:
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


def group_of(count: int, *, listed: bool, group_id: int = GROUP_ID, score: int | None = 100) -> dict[str, Any]:
    """A torrentgroup answer of CD FLACs, its log ids listed (OPS) or not (RED)."""
    torrents = [cd_flac(n, log_ids=[n * 10] if listed else None, score=score) for n in range(1, count + 1)]
    info = {"id": group_id, "name": "Album", "year": 2001, "musicInfo": {"artists": [{"name": "Artist"}]}}
    return {"group": info, "torrents": torrents}


@pytest.fixture
def check(tmp_path: Path) -> RipLogCheck:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, PEAKS))
    found = check_for(tmp_path)
    assert found is not None
    return found


@asynccontextmanager
async def serving(
    tracker: type[FakeTracker],
    *,
    group: dict[str, Any] | None = None,
    riplogs: dict[int, dict[str, Any] | int | None] | None = None,
    torrent_log_ids: Callable[[int], object] = lambda torrent_id: [torrent_id * 10],
    browse: list[dict[str, Any]] | None = None,
) -> AsyncIterator[tuple[FakeTracker, list[str]]]:
    """A fake tracker answering browse with browse, torrentgroup with group, torrent and riplog; yields it and the
    actions it was sent.

    riplogs maps a torrent id to its riplog answer: None answers a failure, an int is the HTTP status answered.
    """
    hits: list[str] = []

    async def ajax(request: web.Request) -> web.Response:
        action = request.query["action"]
        hits.append(action)
        if action == "browse":
            return web.json_response({"status": "success", "response": {"results": browse or []}})
        torrent_id = int(request.query["id"])
        if action == "torrentgroup":
            return web.json_response({"status": "success", "response": group})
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
        yield site, hits
    finally:
        await site.close()
        await runner.cleanup()


async def _compare(
    tracker: type[FakeTracker], check: RipLogCheck, groups: list[dict[str, Any]], **kwargs: Any
) -> tuple[list[GroupComparison | None], list[str]]:
    """compare_group on each group in turn against a fake."""
    async with serving(tracker, **kwargs) as (site, hits):
        return [await compare_group(check, site, group, flagged=()) for group in groups], hits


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


def test_on_red_a_rerip_log_is_fetched_too(check: RipLogCheck) -> None:
    (comparison,), hits = compared(FakeRed, check, group_of(1, listed=False), torrent_log_ids=lambda _: [10, 11])
    assert hits == ["torrent", "riplog", "riplog"]
    assert comparison is not None
    first = comparison.outcomes[0]
    assert (first.compared, first.within, first.label) == (True, True, "dupe")


def test_a_rerip_log_listed_in_the_group_is_fetched_too(check: RipLogCheck) -> None:
    group = group_of(2, listed=True)
    group["torrents"][0]["ripLogIds"] = [10, 11]  # The same disc ripped again: the same audio
    (comparison,), hits = compared(FakeOps, check, group)
    assert hits == ["riplog"] * 3
    assert comparison is not None
    assert [(outcome.compared, outcome.within) for outcome in comparison.outcomes] == [(True, True)] * 2


def test_one_log_file_of_both_discs_is_compared(tmp_path: Path) -> None:
    for disc, ends in (("CD1", DISC_1), ("CD2", DISC_2)):
        _flacs(tmp_path / disc, 2)
        (tmp_path / disc / "rip.log").write_text(eac_log(ends, PEAKS))
    two_discs = check_for(tmp_path)
    assert two_discs is not None
    group = group_of(1, listed=True)
    group["torrents"][0]["fileList"] = "|||".join(f"{n:02} Track.flac{{{{{{2000}}}}}}" for n in range(1, 5))
    their_log = riplog_answer(appended(eac_log(DISC_1, PEAKS), eac_log(DISC_2, PEAKS)))
    (comparison,), hits = compared(FakeOps, two_discs, group, riplogs={1: their_log})
    assert hits == ["riplog"]
    assert comparison is not None
    only = comparison.outcomes[0]
    assert (only.compared, only.within, only.label) == (True, True, "dupe")


def test_on_red_logs_past_the_cap_stop_after_the_torrent_call(check: RipLogCheck) -> None:
    log_ids = {1: [10, 11, 12, 13, 14]}
    (comparison,), hits = compared(
        FakeRed, check, group_of(2, listed=False), torrent_log_ids=lambda n: log_ids.get(n, [n * 10])
    )
    assert hits == ["torrent", "torrent", "riplog"]
    assert check.spent["RED"] == 3
    assert comparison is not None
    assert [(outcome.compared, outcome.reason) for outcome in comparison.outcomes][0] == (False, "request cap")
    assert comparison.outcomes[1].compared is True


@pytest.mark.parametrize("listed", [42, "10", None, [10, "x"]], ids=["int", "str", "null", "a-bad-id"])
def test_on_red_log_ids_that_are_not_a_list_of_ids_are_skipped(listed: object, check: RipLogCheck) -> None:
    (comparison,), hits = compared(FakeRed, check, group_of(1, listed=False), torrent_log_ids=lambda _: listed)
    assert hits == ["torrent"]
    assert comparison is not None
    assert (comparison.outcomes[0].compared, comparison.outcomes[0].reason) == (
        False,
        "the tracker lists no log for it",
    )


def test_their_appended_logs_without_a_toc_are_not_compared(check: RipLogCheck) -> None:
    logs = appended(eac_log(DISC_1, PEAKS, toc=False), eac_log(DISC_2, PEAKS, toc=False))
    (comparison,), _ = compared(FakeOps, check, group_of(1, listed=True), riplogs={1: riplog_answer(logs)})
    assert comparison is not None
    assert (comparison.outcomes[0].compared, comparison.outcomes[0].reason) == (
        False,
        "its log holds appended logs without a TOC",
    )


def test_a_log_that_crashes_cambia_does_not_end_the_run(check: RipLogCheck) -> None:
    (comparison,), _ = compared(FakeOps, check, group_of(2, listed=True), riplogs={1: riplog_answer(PASTED_XLD)})
    assert comparison is not None
    assert comparison.outcomes[1].compared is True


def test_a_log_whose_parse_ends_the_child_is_skipped(monkeypatch: pytest.MonkeyPatch, check: RipLogCheck) -> None:
    child = "print('started', flush=True); import os; os.abort()"
    monkeypatch.setattr(import_module("salmon.checks.logs"), "_PARSE_IN_A_CHILD", child)
    (comparison,), hits = compared(FakeOps, check, group_of(1, listed=True))
    assert hits == ["riplog"]
    assert comparison is not None
    assert (comparison.outcomes[0].compared, comparison.outcomes[0].reason) == (False, "cambia could not read its log")


def test_a_parser_that_cannot_run_is_not_blamed_on_their_log(
    monkeypatch: pytest.MonkeyPatch, check: RipLogCheck
) -> None:
    monkeypatch.setattr(import_module("salmon.checks.logs"), "_PARSE_IN_A_CHILD", "import not_a_module")
    (comparison,), _ = compared(FakeOps, check, group_of(1, listed=True))
    assert comparison is not None
    assert "a problem with salmon or the system and not with the log" in comparison.outcomes[0].reason


def test_a_parser_that_cannot_run_is_not_blamed_on_our_log(monkeypatch: pytest.MonkeyPatch, tmp_path, capsys) -> None:
    (tmp_path / "rip.log").write_bytes(eac_log(DISC_1, PEAKS).encode())
    monkeypatch.setattr(import_module("salmon.checks.logs"), "_PARSE_IN_A_CHILD", "import not_a_module")

    read = anyio.run(log_dupe_check.read_album_rip, str(tmp_path))
    out = capsys.readouterr().out

    assert read is None
    assert "not with the log (ModuleNotFoundError" in out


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
    found = check_for(tmp_path, source, fmt, uploads_flac=uploads_flac)
    assert (found is not None) is checked


# Under the torrent list, before the group question.


@dataclass
class Answers:
    """The user's side: their answer to "Upload anyway?", and what was asked."""

    upload_anyway: bool = True
    confirms: list[str] = field(default_factory=list)
    defaults: list[str] = field(default_factory=list)
    replies: list[str] = field(default_factory=list)  # The prompts' answers, in turn, before every other is "y"


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Answers:
    found = Answers()

    async def prompt(_text: str, *, default: str, **_kwargs: Any) -> str:
        found.defaults.append(default)
        return found.replies.pop(0) if found.replies else "y"

    async def confirm(text: str, **_kwargs: Any) -> bool:
        found.confirms.append(text)
        return found.upload_anyway

    monkeypatch.setattr(interaction, "prompt", prompt)
    monkeypatch.setattr(interaction, "confirm", confirm)
    return found


CD_FLAC = {"source": "CD", "format": "FLAC", "encoding": "Lossless"}


def search_row(**torrent: Any) -> dict[str, Any]:
    """A search row print_torrents prints as it is: it lists no file nor log id."""
    found = {"torrentId": 1, "media": "CD", "format": "FLAC", "encoding": "Lossless", **torrent}
    group = {"groupId": GROUP_ID, "artist": "Artist", "groupName": "Album", "groupYear": 2001}
    return {**group, "releaseType": "Album", "tags": [], "torrents": [found]}


async def _confirm(
    rip_logs: RipLogCheck | None,
    row: dict[str, Any],
    *,
    calls: int = 1,
    group: dict[str, Any] | None = None,
    release: dict[str, Any] | None = None,
) -> list[str]:
    """_confirm_group_id on the group of row, calls times; the actions the fake was sent."""
    async with serving(FakeOps, group=group or group_of(1, listed=True)) as (site, hits):
        for _ in range(calls):
            await _confirm_group_id(site, GROUP_ID, [row], offer_deletion=False, release=release, rip_logs=rip_logs)
        return hits


def confirmed(rip_logs: RipLogCheck | None, row: dict[str, Any], **kwargs: Any) -> list[str]:
    return anyio.run(partial(_confirm, rip_logs, row, **kwargs))


FETCHED = _group_as_result(group_of(1, listed=True))


def test_a_likely_dupe_asks_and_a_no_makes_abort_the_default(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    answers.upload_anyway = False
    assert confirmed(check, FETCHED) == ["riplog"]
    assert answers.confirms == ["Upload anyway?"]
    assert answers.defaults == ["a"]
    out = capsys.readouterr().out
    assert "Rip logs: compared 1 of 1 CD FLACs with your track count on OPS" in out
    assert "Within OPS's reporting thresholds of torrent 1" in out
    assert "likely a dupe (your log scores 100, its 100)" in out


def test_a_yes_keeps_the_usual_default(check: RipLogCheck, answers: Answers) -> None:
    confirmed(check, FETCHED)
    assert answers.confirms == ["Upload anyway?"]
    assert answers.defaults == ["Y"]


def test_yyy_goes_on_without_asking(check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture) -> None:
    with interaction.assuming_defaults():
        confirmed(check, FETCHED)
    assert answers.confirms == []
    assert answers.defaults == ["Y"]
    assert "likely a dupe" in capsys.readouterr().out


def test_a_likely_dupe_already_flagged_dupe_risk_is_not_asked(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    confirmed(check, FETCHED, release=CD_FLAC)
    out = capsys.readouterr().out
    assert "DUPE RISK" in out
    assert "likely a dupe" in out
    assert answers.confirms == []
    assert answers.defaults == ["a"]


def test_each_candidate_gets_a_line(check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture) -> None:
    other = riplog_answer(eac_log([end + 300 for end in DISC_1], PEAKS))

    async def run() -> None:
        async with serving(FakeOps, riplogs={2: other, 3: None}) as (site, _):
            group = _group_as_result(group_of(6, listed=True))
            await _confirm_group_id(site, GROUP_ID, [group], offer_deletion=False, rip_logs=check)

    anyio.run(run)
    out = capsys.readouterr().out
    assert "compared 3 of 6 CD FLACs" in out
    assert out.count("likely a dupe") == 2
    assert "Not within: torrent 2 (average TOC shift of 300 sectors)" in out
    assert "Not compared: torrent 3 (could not fetch its log" in out
    assert "Not compared: torrents 5, 6 (request cap)" in out
    assert "None of these" not in out


def test_none_within_says_so(check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture) -> None:
    other = riplog_answer(eac_log([end + 300 for end in DISC_1], PEAKS))

    async def run() -> None:
        async with serving(FakeOps, riplogs={1: other}) as (site, _):
            group = _group_as_result(group_of(1, listed=True))
            await _confirm_group_id(site, GROUP_ID, [group], offer_deletion=False, rip_logs=check)

    anyio.run(run)
    assert "None of these is within OPS's reporting thresholds; moderators still decide." in capsys.readouterr().out
    assert answers.confirms == []
    assert answers.defaults == ["Y"]


def test_a_likely_dupe_flagged_from_a_search_row_is_not_asked(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    confirmed(check, search_row(hasLog=True), release=CD_FLAC)
    out = capsys.readouterr().out
    assert "DUPE RISK" in out
    assert "likely a dupe" in out
    assert answers.confirms == []


def test_a_no_holds_for_the_next_question_on_that_group(check: RipLogCheck, answers: Answers) -> None:
    answers.upload_anyway = False
    confirmed(check, FETCHED, calls=2)
    assert answers.confirms == ["Upload anyway?"]
    assert answers.defaults == ["a", "a"]


NO_LOG = "has no log: if it is the same mastering, your logged rip would likely trump it."


def _without_a_log(group: dict[str, Any], *numbers: int) -> dict[str, Any]:
    for torrent in group["torrents"]:
        if torrent["id"] in numbers:
            torrent["hasLog"] = False
            torrent.pop("ripLogIds", None)
            torrent.pop("logScore", None)
    return group


def test_a_group_whose_only_cd_flac_has_no_log_names_it_and_asks_nothing(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    hits = confirmed(check, _group_as_result(_without_a_log(group_of(1, listed=True), 1)))
    assert hits == []  # No log to fetch
    lines = click.unstyle(capsys.readouterr().out).splitlines()
    assert "Rip logs: no CD FLAC with your track count on OPS has a log" in lines
    named = [line for line in lines if line.endswith(NO_LOG)]
    assert len(named) == 1
    assert named[0].startswith("  Torrent 1 (")
    assert answers.confirms == []
    assert answers.defaults == ["Y"]


def test_a_logged_cd_flac_whose_log_ids_the_group_leaves_out_is_not_called_logless(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    group = _without_a_log(group_of(2, listed=True), 2)
    group["torrents"][0]["ripLogIds"] = []  # hasLog, but no id to fetch it by
    hits = confirmed(check, _group_as_result(group))
    assert hits == []
    lines = click.unstyle(capsys.readouterr().out).splitlines()
    assert "Rip logs: no CD FLAC with your track count on OPS has a log salmon can fetch" in lines
    assert "Rip logs: no CD FLAC with your track count on OPS has a log" not in lines
    assert any(line.startswith("  Torrent 2 (") and line.endswith(NO_LOG) for line in lines)
    assert answers.confirms == []


def test_a_logless_cd_flac_is_named_beside_a_likely_dupe(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    hits = confirmed(check, _group_as_result(_without_a_log(group_of(2, listed=True), 2)))
    assert hits == ["riplog"]  # The logged one's only
    out = click.unstyle(capsys.readouterr().out)
    assert "Rip logs: compared 1 of 1 CD FLACs with your track count on OPS" in out
    assert "likely a dupe" in out
    assert "  Torrent 2 (" in out and NO_LOG in out
    assert answers.confirms == ["Upload anyway?"]  # For the dupe; the logless one asks nothing


def test_a_likely_trump_asks_too(check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture) -> None:
    confirmed(check, _group_as_result(group_of(1, listed=True, score=50)))
    assert "a likely trump, if OPS scores your log higher than 50" in capsys.readouterr().out
    assert answers.confirms == ["Upload anyway?"]
    assert answers.defaults == ["Y"]


def test_within_with_their_score_unknown_asks_too(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    confirmed(check, _group_as_result(group_of(1, listed=True, score=None)))
    out = capsys.readouterr().out
    assert "Within OPS's reporting thresholds of torrent 1" in out
    assert "likely" not in out
    assert answers.confirms == ["Upload anyway?"]


def test_a_log_of_100_is_a_likely_dupe_when_ours_has_no_score(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    check.rip = replace(check.rip, score=None)
    confirmed(check, FETCHED)
    assert "likely a dupe (its log scores 100)" in capsys.readouterr().out
    assert answers.confirms == ["Upload anyway?"]


def test_asked_once_per_tracker_and_group(check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture) -> None:
    assert confirmed(check, FETCHED, calls=2) == ["riplog"]
    assert answers.confirms == ["Upload anyway?"]
    assert capsys.readouterr().out.count("Rip logs: compared") == 2


def test_a_search_row_with_a_logged_cd_flac_fetches_the_group_once(check: RipLogCheck, answers: Answers) -> None:
    assert confirmed(check, search_row(hasLog=True, logScore=100), calls=2) == ["torrentgroup", "riplog"]
    assert answers.confirms == ["Upload anyway?"]


@pytest.mark.parametrize("fields", [{}, {"hasLog": 1}], ids=["none", "not-a-bool"])
def test_a_search_row_without_log_fields_fetches_nothing(
    fields: dict[str, Any], check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    assert confirmed(check, search_row(**fields)) == []
    assert answers.defaults == ["Y"]
    assert "Rip logs" not in capsys.readouterr().out


def test_one_group_fetch_per_tracker_per_upload(check: RipLogCheck, answers: Answers) -> None:
    async def two_groups() -> list[str]:
        other = {**search_row(hasLog=True), "groupId": GROUP_ID + 1}
        async with serving(FakeOps, group=group_of(1, listed=True, score=50)) as (site, hits):
            for row in (search_row(hasLog=True), other):
                await _confirm_group_id(site, row["groupId"], [row], offer_deletion=False, rip_logs=check)
            return hits

    assert anyio.run(two_groups) == ["torrentgroup", "riplog"]


def test_without_a_check_nothing_changes(answers: Answers, capsys: pytest.CaptureFixture) -> None:
    assert confirmed(None, FETCHED) == []
    assert answers.defaults == ["Y"]
    assert "Rip logs" not in capsys.readouterr().out


# Every route to a group.

ANOTHER_EDITION = {**CD_FLAC, "year": 1999}  # The group's CD FLAC is of 2001: not held, so the recheck asks nothing


async def _recheck(
    check: RipLogCheck, release: dict[str, Any], weighed_against: dict[str, Any] | None, *, picked: bool = False
) -> tuple[tuple[int | None, dict | None], list[str]]:
    """recheck_edition on the group, after the pick's question when picked; what it gives, and the actions sent."""
    async with serving(FakeOps, group=group_of(1, listed=True)) as (site, hits):
        if picked:
            await _confirm_group_id(site, GROUP_ID, [FETCHED], offer_deletion=False, release=release, rip_logs=check)
        return await recheck_edition(site, GROUP_ID, release, weighed_against, rip_logs=check), hits


def test_a_group_given_with_group_id_is_compared_at_the_recheck(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    answers.upload_anyway = False
    (group_id, _), hits = anyio.run(partial(_recheck, check, ANOTHER_EDITION, None))
    assert hits == ["torrentgroup", "riplog"]
    assert answers.confirms == ["Upload anyway?"]
    assert answers.defaults == ["a"]
    assert group_id == GROUP_ID  # The stub answers yes to the group question
    assert capsys.readouterr().out.count("Rip logs: compared") == 1


def test_a_yes_at_the_recheck_asks_nothing_more(check: RipLogCheck, answers: Answers) -> None:
    (group_id, group), _ = anyio.run(partial(_recheck, check, ANOTHER_EDITION, None))
    assert answers.confirms == ["Upload anyway?"]
    assert answers.defaults == []
    assert (group_id, group is not None) == (GROUP_ID, True)


def test_the_recheck_after_a_pick_adds_nothing(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    _, hits = anyio.run(partial(_recheck, check, ANOTHER_EDITION, ANOTHER_EDITION, picked=True))
    assert hits == ["riplog", "torrentgroup"]  # The recheck's own fetch of the group, as before
    assert answers.confirms == ["Upload anyway?"]
    assert capsys.readouterr().out.count("Rip logs: compared") == 1


@pytest.mark.parametrize(
    ("route", "given", "first_answers"),
    [
        # The group given ([Y]es to it), or found by the search and picked ([1], then [Y]).
        ("given", ("-g", str(DRY_RUN_GROUP_ID)), "\n"),
        ("searched", (), "\n\n"),
    ],
)
def test_salmon_up_says_it_before_uploading(
    route: str,
    given: tuple[str, ...],
    first_answers: str,
    monkeypatch: pytest.MonkeyPatch,
    dirs,  # noqa: F811
) -> None:
    downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    log = eac_log(DISC_1, PEAKS)
    (album / "rip.log").write_text(log)
    held = {"id": 12, **cd_flac(12, log_ids=None), "remastered": False, "fileList": album_file_list()}
    # The second tracker's search finds the group, which -yyy picks: the reviewed metadata names it.
    row = {"groupId": DRY_RUN_GROUP_ID, "artist": "Artist", "groupName": "Album", "groupYear": 2020}
    torrent = {"torrentId": 12, **{key: held[key] for key in LOGGED}}
    row |= {"releaseType": "Album", "tags": [], "torrents": [torrent]}
    tracker = DryRunTracker(group_torrents=[held], rip_logs={12: log}, browse_results=[row])

    async def no_log_check(*_args: Any) -> None:
        return None

    run = _run_up(
        monkeypatch,
        album,
        torrents,
        args=("-s", "CD", "--conversions", "none", *given),
        # Then upload to OPS too, take the group its search found ([1]) and upload into it ([Y]), then no other.
        input=f"{first_answers}OPS\n\n\nn\n",
        tracker=tracker,
        check_log_cambia=no_log_check,
        check_spectrals=_returning_async((False, None)),
        # A year, so the first tracker's search suggests the group (the review gives the rest).
        construct_rls_data=_returning_async({**RLS_DATA, "year": 2020}),
    )

    assert run.result.exit_code == 0, run.result.output
    for site in ("RED", "OPS"):  # Given with --group-id, then found by the second tracker's search
        assert f"Within {site}'s reporting thresholds of torrent 12" in run.result.output
    assert run.result.output.count("likely a dupe (your log scores 100, its 100)") == 2
    # Searched, at RED's group question; given, after the review: before OPS's turn either way.
    assert run.result.output.index("Within RED's") < run.result.output.index("Are you sure you would")
    sent = [(request.method, request.query.get("action")) for request in run.tracker.sent]
    assert sent.count(("GET", "riplog")) == 2
    # It warns only: both upload (RED a CD's logs through its upload page), each after its comparison.
    posts = [index for index, (method, _) in enumerate(sent) if method == "POST"]
    assert len(posts) == 2
    assert [index for index, step in enumerate(sent) if step == ("GET", "riplog")][0] < posts[0]


RIPPED = eac_log(DISC_1, PEAKS)
TOC_LESS = eac_log(DISC_1, PEAKS, toc=False)


def _up_to_red_then_ops(
    monkeypatch: pytest.MonkeyPatch,
    folders: tuple[Path, Path],
    logs: dict[str, str],
    their_log: str,
    *,
    pre_torrent: str | None = None,
    args: tuple[str, ...] = (),
) -> Any:
    """salmon up of an album with these logs into the group given on RED, then into the group OPS's search finds,
    which holds torrent 12, its log their_log; the run."""
    downloads, torrents = folders
    album = _album(downloads.parent / "ripped" / "Album")
    for name, log in logs.items():
        (album / name).write_text(log)
    if pre_torrent is not None:
        configure(monkeypatch, pre_torrent=Script(downloads.parent / "mine.py", pre_torrent).command)
    held = {"id": 12, **cd_flac(12, log_ids=None), "remastered": False, "fileList": album_file_list()}
    row = {"groupId": DRY_RUN_GROUP_ID, "artist": "Artist", "groupName": "Album", "groupYear": 2020}
    torrent = {"torrentId": 12, **{key: held[key] for key in LOGGED}}
    row |= {"releaseType": "Album", "tags": [], "torrents": [torrent]}
    tracker = DryRunTracker(group_torrents=[held], rip_logs={12: their_log}, browse_results=[row])

    async def no_log_check(*_args: Any) -> None:
        return None

    return _run_up(
        monkeypatch,
        album,
        torrents,
        args=("-s", "CD", "--conversions", "none", "-g", str(DRY_RUN_GROUP_ID), *args),
        input="\nOPS\n\n\nn\n",
        tracker=tracker,
        check_log_cambia=no_log_check,
        check_spectrals=_returning_async((False, None)),
        construct_rls_data=_returning_async({**RLS_DATA, "year": 2020}),
    )


def test_salmon_up_with_skip_log_check_reads_no_log(monkeypatch: pytest.MonkeyPatch, dirs) -> None:  # noqa: F811
    run = _up_to_red_then_ops(monkeypatch, dirs, {"rip.log": PASTED_XLD}, RIPPED, args=("--skip-log-check",))
    assert run.result.exit_code == 0, run.result.output
    assert "Rip logs" not in run.result.output
    assert "rip log comparison" not in run.result.output
    assert ("GET", "riplog") not in [(request.method, request.query.get("action")) for request in run.tracker.sent]


@pytest.mark.parametrize(
    ("logs", "pre_torrent", "their_log", "said"),
    [
        # It removes the log: RED compared before it, OPS has nothing to compare.
        (
            {"rip.log": RIPPED},
            "(folder / 'rip.log').unlink()",
            RIPPED,
            ["Within RED's reporting thresholds of torrent 12"],
        ),
        # It adds the only log: OPS compares it.
        (
            {},
            f"(folder / 'rip.log').write_text({RIPPED!r})",
            RIPPED,
            ["Within OPS's reporting thresholds of torrent 12"],
        ),
        # It removes one of two identical logs without a TOC: two discs at RED's comparison, one at OPS's.
        (
            {"rip.log": TOC_LESS, "copy.log": TOC_LESS},
            "(folder / 'copy.log').unlink()",
            TOC_LESS,
            ["on RED\n  Not within: torrent 12 (1 disc against your 2)", "on OPS\n  Same audio as torrent 12"],
        ),
    ],
    ids=["removed", "added", "a-copy-removed"],
)
def test_the_trackers_after_pre_torrent_compare_the_logs_it_left(
    logs: dict[str, str],
    pre_torrent: str,
    their_log: str,
    said: list[str],
    monkeypatch: pytest.MonkeyPatch,
    dirs,  # noqa: F811
) -> None:
    run = _up_to_red_then_ops(monkeypatch, dirs, logs, their_log, pre_torrent=pre_torrent)
    output = click.unstyle(run.result.output)
    assert run.result.exit_code == 0, output
    assert output.count("Rip logs: compared") == len(said)
    assert [output.find(line) for line in said] == sorted(output.find(line) for line in said)  # RED's, then OPS's
    assert -1 not in [output.find(line) for line in said]


LOGGED = ("media", "format", "encoding", "hasLog")
ROW = search_row(hasLog=True)


def test_the_group_picked_from_the_search_is_compared(check: RipLogCheck, answers: Answers) -> None:
    answers.replies = ["1"]  # The group's number

    async def run() -> tuple[int | None, list[str]]:
        async with (
            serving(FakeRed, group=group_of(1, listed=False), browse=[ROW]) as (site, hits),
            fetch_existing_group_candidates_in_background(site, ["Artist Album"], "Album") as group_fetch,
        ):
            assert group_fetch is not None
            picked = await _take_group_search(
                site, group_fetch, None, ["Artist Album"], {}, flac_group=None, reachable=None, rip_logs=check
            )
            return picked[0], hits

    group_id, hits = anyio.run(run)
    assert group_id == GROUP_ID
    assert hits == ["browse", "torrentgroup", "torrent", "riplog"]
    assert answers.confirms == ["Upload anyway?"]


@pytest.mark.parametrize(
    ("before", "reviewed", "reply"),
    [
        (["Before Review"], {"artists": [("Artist", "main")], "title": "Album", "catno": "", "year": 2001}, "1"),
        # A title that cleans to nothing leaves no search string (#931): the group is typed.
        ([], {"artists": [("Various Artists", "main")], "title": "(Remastered Edition)", "catno": ""}, str(GROUP_ID)),
    ],
    ids=["searched", "nothing-to-search"],
)
def test_the_group_picked_after_the_review_is_compared(
    before: list[str], reviewed: dict[str, Any], reply: str, check: RipLogCheck, answers: Answers
) -> None:
    answers.replies = [reply]

    async def run() -> tuple[int | None, list[str]]:
        async with serving(FakeOps, group=group_of(1, listed=True), browse=[ROW]) as (site, hits):
            picked = await _recheck_group(site, None, before, reviewed, None, None, can_skip=False, rip_logs=check)
            return picked[0], hits

    group_id, hits = anyio.run(run)
    assert group_id == GROUP_ID
    assert hits[-2:] == ["torrentgroup", "riplog"]
    assert answers.confirms == ["Upload anyway?"]


def test_the_recheck_that_asks_again_shows_it(
    check: RipLogCheck, answers: Answers, capsys: pytest.CaptureFixture
) -> None:
    # Picked for another edition, the review moved the release into the CD FLAC's: the question is asked again.
    (group_id, _), hits = anyio.run(partial(_recheck, check, CD_FLAC, ANOTHER_EDITION))
    out = capsys.readouterr().out
    assert "The reviewed edition is already in group" in out
    assert "Rip logs: compared 1 of 1" in out
    assert hits == ["torrentgroup", "riplog"]
    assert answers.confirms == []  # Named a DUPE RISK already
    assert group_id == GROUP_ID
