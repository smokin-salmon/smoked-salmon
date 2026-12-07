"""Comparing the user's CD rip with the logs of a group's CD FLACs before an upload, within a request cap (#1228).

The decisions are ``salmon.uploader.log_dupes``'s; this module reads the album, fetches the logs, prints and asks.
Every request goes through ``api_call`` (so ``_request`` and its rate limit), GETs only, and at most
REQUESTS_PER_TRACKER of them per tracker per upload, across every group asked about on that tracker.
"""

import base64
import binascii
import hashlib
import os
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

import anyio.to_thread
import asyncclick as click
import cambia

from salmon import cfg
from salmon.checks.logs import parse_log
from salmon.common.files import is_apple_double
from salmon.common.strings import numeric_id
from salmon.errors import LogCheckSkipped, LoginError, RateLimitedError, RequestError, RequestFailedError
from salmon.trackers.rip_log_bounds import RipLogBounds
from salmon.uploader.log_dupes import Candidate, Rip, candidates, compare, cost, rip_from_cambia, verdict

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

# The torrent and riplog calls one upload may send to one tracker (the maintainer's budget, #1228).
REQUESTS_PER_TRACKER = 4


class LogFetchFailed(Exception):
    """A candidate's log could not be had or read: its message is the reason the printout gives."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """One candidate: compared or not (reason says why), within the bounds, and the label within them."""

    torrent: dict
    compared: bool
    within: bool
    label: Literal["dupe", "trump"] | None
    reason: str


@dataclass(frozen=True, slots=True)
class GroupComparison:
    """A group's candidates (CD FLACs with a log and our track count) and what comparing them gave."""

    candidates: int
    outcomes: tuple[Outcome, ...]


@dataclass
class RipLogCheck:
    """One upload's rip and what comparing it spent and found, per tracker: made once per run, never module-wide."""

    rip: Rip
    flac_files: int
    spent: dict[str, int] = field(default_factory=dict)
    results: dict[tuple[str, int], GroupComparison] = field(default_factory=dict)
    asked: set[tuple[str, int]] = field(default_factory=set)


def read_album_rip(path: str) -> tuple[Rip, int] | None:
    """The album's rip, from every rip log under it, and its number of FLAC files; None when no log is read.

    A .log cambia can't read (another program's) is left out, with one line.
    """
    responses = []
    flacs = 0
    for root, _folders, files in os.walk(path):
        for name in sorted(files):
            lower = name.lower()
            if is_apple_double(name):
                continue
            if lower.endswith(".flac"):
                flacs += 1
            elif lower.endswith(".log"):
                try:
                    responses.append(parse_log(os.path.join(root, name)))
                except (LogCheckSkipped, OSError) as err:
                    click.secho(f"Left out of the rip log comparison: {err}", fg="yellow")
    rip = rip_from_cambia(responses)
    return None if rip is None else (rip, flacs)


def rip_log_check_for(path: str, source: str | None, fmt: str | None, *, uploads_flac: bool) -> RipLogCheck | None:
    """The run's comparison of a CD FLAC with the group's, or None: setting off, no CD FLAC going up, no log read."""
    if not (cfg.upload.compare_rip_logs and source == "CD" and fmt == "FLAC" and uploads_flac):
        return None
    read = read_album_rip(path)
    return None if read is None else RipLogCheck(rip=read[0], flac_files=read[1])


def decode_riplog(response: dict) -> bytes:
    """The log file of a riplog answer: base64 of the raw file, checked against its SHA-256 when given."""
    log = response.get("log")
    if not isinstance(log, str):
        raise LogFetchFailed("the tracker sent no log")
    try:
        raw = base64.b64decode(log, validate=True)
    except (binascii.Error, ValueError) as err:
        raise LogFetchFailed("its log is not in base64") from err
    digest = response.get("log_sha256")
    if isinstance(digest, str) and digest and hashlib.sha256(raw).hexdigest() != digest.lower():
        raise LogFetchFailed("its log does not match its SHA-256")
    return raw


async def log_ids_of(site: "BaseGazelleApi", torrent_id: int) -> tuple[int, ...]:
    """A torrent's log ids, from one torrent call: RED's group answer lists none."""
    try:
        answer = await site.api_call("torrent", params={"id": torrent_id})
    except RequestFailedError as err:
        raise LogFetchFailed(f"could not look it up: {err}") from err
    torrent = answer.get("torrent")
    listed = torrent.get("ripLogIds") if isinstance(torrent, dict) else None
    found = tuple(log_id for value in listed or () if (log_id := numeric_id(value)) is not None)
    if not isinstance(listed, list) or not found or len(found) != len(listed):
        raise LogFetchFailed("the tracker lists no log for it")
    return found


async def fetch_rip(site: "BaseGazelleApi", torrent_id: int, log_ids: Sequence[int]) -> Rip:
    """A torrent's rip, from one riplog call per log."""
    responses = []
    for log_id in log_ids:
        try:
            answer = await site.api_call("riplog", params={"id": torrent_id, "logid": log_id})
        except RequestFailedError as err:
            raise LogFetchFailed(f"could not fetch its log: {err}") from err
        raw = decode_riplog(answer)
        try:
            responses.append(await anyio.to_thread.run_sync(cambia.parse_log_content, raw))
        except ValueError as err:
            raise LogFetchFailed("cambia could not read its log") from err
    rip = rip_from_cambia(responses)
    if rip is None:
        raise LogFetchFailed("its log lists no track")
    return rip


def _skipped(candidate: Candidate, reason: str) -> Outcome:
    return Outcome(candidate.torrent, compared=False, within=False, label=None, reason=reason)


def _spend(check: RipLogCheck, site: "BaseGazelleApi", requests: int) -> None:
    check.spent[site.site_code] = check.spent.get(site.site_code, 0) + requests


async def _compare_candidate(
    check: RipLogCheck, site: "BaseGazelleApi", candidate: Candidate, bounds: RipLogBounds
) -> Outcome:
    """One candidate, its logs fetched within what its cost said: a log id lookup first when the group gave none."""
    torrent_id = numeric_id(candidate.torrent.get("id"))
    if torrent_id is None:
        return _skipped(candidate, "the tracker gave no torrent id")
    try:
        log_ids = candidate.log_ids
        if log_ids is None:
            _spend(check, site, 1)
            log_ids = await log_ids_of(site, torrent_id)
            if len(log_ids) != len(check.rip.discs):
                return _skipped(candidate, f"{len(log_ids)} logs for your {len(check.rip.discs)} discs")
        _spend(check, site, len(log_ids))
        theirs = await fetch_rip(site, torrent_id, log_ids)
    except LogFetchFailed as err:
        return _skipped(candidate, str(err))
    decision = compare(check.rip, theirs, bounds)
    label = verdict(check.rip.score, candidate.score) if decision.within else None
    return Outcome(candidate.torrent, compared=True, within=decision.within, label=label, reason=decision.reason)


def _group_id(group: dict) -> int | None:
    info = group.get("group")
    return numeric_id(group.get("groupId") or (info.get("id") if isinstance(info, dict) else None))


async def _outcomes(
    check: RipLogCheck, site: "BaseGazelleApi", found: list[Candidate], bounds: RipLogBounds
) -> tuple[Outcome, ...]:
    """Each candidate in order, while the cap allows its whole cost; a session turned away skips the rest."""
    outcomes: list[Outcome] = []
    turned_away = False
    for candidate in found:
        if turned_away:
            outcomes.append(_skipped(candidate, "the tracker turned the session away"))
        elif cost(candidate, check.rip) > REQUESTS_PER_TRACKER - check.spent.get(site.site_code, 0):
            outcomes.append(_skipped(candidate, "request cap"))
        else:
            try:
                outcomes.append(await _compare_candidate(check, site, candidate, bounds))
            except (LoginError, RateLimitedError):
                turned_away = True
                outcomes.append(_skipped(candidate, "the tracker turned the session away"))
            except RequestError as err:
                outcomes.append(_skipped(candidate, f"could not fetch its log: {err}"))
    return tuple(outcomes)


async def compare_group(
    check: RipLogCheck, site: "BaseGazelleApi", group: dict, flagged: Collection[int]
) -> GroupComparison | None:
    """Our rip against the group's candidates, as a torrentgroup answer gives them; None when nothing is compared.

    None too when the tracker has no bounds (DIC). Kept per tracker and group: asked again, it sends nothing.
    """
    bounds = site.RIP_LOG_BOUNDS
    group_id = _group_id(group)
    if bounds is None or group_id is None:
        return None
    key = (site.site_code, group_id)
    if key in check.results:
        return check.results[key]
    found = candidates(group, check.rip, check.flac_files, flagged)
    if not found:
        return None
    comparison = GroupComparison(candidates=len(found), outcomes=await _outcomes(check, site, found, bounds))
    check.results[key] = comparison
    return comparison
