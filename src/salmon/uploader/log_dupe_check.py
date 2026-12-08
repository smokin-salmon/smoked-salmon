"""Comparing the user's CD rip with the logs of a group's CD FLACs before an upload, within a request cap (#1228).

The decisions are ``salmon.uploader.log_dupes``'s; this module reads the album, fetches the logs, prints and asks.
Every request goes through ``api_call`` (so ``_request`` and its rate limit), GETs only, and at most
REQUESTS_PER_TRACKER of them per tracker per upload, across every group asked about on that tracker.
"""

import base64
import binascii
import hashlib
import os
import sys
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

import anyio
import anyio.to_thread
import asyncclick as click
import cambia

from salmon import cfg, interaction
from salmon.common.files import is_apple_double
from salmon.common.strings import numeric_id
from salmon.errors import LoginError, RateLimitedError, RequestError, RequestFailedError
from salmon.trackers.rip_log_bounds import RipLogBounds
from salmon.uploader.log_dupes import (
    SAME_AUDIO,
    Candidate,
    Rip,
    UnclearDiscs,
    candidates,
    compare,
    cost,
    logless,
    rip_from_cambia,
    unfetchable,
    verdict,
)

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
    """A group's candidates (CD FLACs with a log and our track count) and what comparing them gave.

    group_info is the group's own fields (its year), which a torrent's description falls back on. logless, its CD
    FLACs with our track count and no log, named without a request; unfetchable, how many with our track count have
    a log the group lists no id for.
    """

    candidates: int
    outcomes: tuple[Outcome, ...]
    group_info: dict = field(default_factory=dict)
    logless: tuple[dict, ...] = ()
    unfetchable: int = 0


@dataclass
class RipLogCheck:
    """One upload's rip and what comparing it spent and found, per tracker: made once per upload, never module-wide.

    spent counts the torrent and riplog calls per tracker; groups_fetched, the trackers whose one torrentgroup call
    (a search row lists no file nor log id) is used. results is per tracker and group, None when nothing was
    compared; asked, where "Upload anyway?" was asked, and refused, where the answer was no.
    """

    rip: Rip
    flac_files: int
    spent: dict[str, int] = field(default_factory=dict)
    groups_fetched: set[str] = field(default_factory=set)
    results: dict[tuple[str, int], GroupComparison | None] = field(default_factory=dict)
    asked: set[tuple[str, int]] = field(default_factory=set)
    refused: set[tuple[str, int]] = field(default_factory=set)


def _album_logs(path: str) -> tuple[list[str], int]:
    """The .log files under path, in order, and its number of FLAC files."""
    logs, flacs = [], 0
    for root, _folders, files in os.walk(path):
        for name in sorted(files):
            lower = name.lower()
            if is_apple_double(name):
                continue
            if lower.endswith(".flac"):
                flacs += 1
            elif lower.endswith(".log"):
                logs.append(os.path.join(root, name))
    return logs, flacs


async def read_album_rip(path: str) -> tuple[Rip, int] | None:
    """The album's rip, from every rip log under it, and its number of FLAC files; None when no log is read.

    A .log cambia can't read (another program's, or one it would crash on) is left out, with one line.
    """
    logs, flacs = await anyio.to_thread.run_sync(_album_logs, path)
    responses, names = [], []
    for log in logs:
        name = os.path.relpath(log, path)
        try:
            response = await _parsed_safely(await anyio.Path(log).read_bytes())
        except OSError as err:
            click.secho(f"Left out of the rip log comparison: could not read {name}: {err.strerror}", fg="yellow")
            continue
        if response is None:
            click.secho(f"Left out of the rip log comparison: cambia could not read {name}.", fg="yellow")
            continue
        responses.append(response)
        names.append(name)
    try:
        rip = rip_from_cambia(responses)
    except UnclearDiscs as err:
        click.secho(
            f"No rip log comparison: {names[err.index]} holds appended logs without a TOC, so which disc each track is "
            "on is unknown.",
            fg="yellow",
        )
        return None
    return None if rip is None else (rip, flacs)


async def rip_logs_after_script(
    check: RipLogCheck | None,
    path: str,
    source: str | None,
    fmt: str | None,
    *,
    uploads_flac: bool,
    skip_log_check: bool,
) -> RipLogCheck | None:
    """The comparison for the trackers still to come, once pre_torrent changed the album's logs: the rip read again,
    as rip_log_check_for reads it (a log the script added included).

    What was spent and answered stays; what was compared with the old rip goes. None when no log is left to read.
    """
    fresh = await rip_log_check_for(path, source, fmt, uploads_flac=uploads_flac, skip_log_check=skip_log_check)
    if check is None or fresh is None:
        return fresh
    return replace(check, rip=fresh.rip, flac_files=fresh.flac_files, results={})


async def rip_log_check_for(
    path: str, source: str | None, fmt: str | None, *, uploads_flac: bool, skip_log_check: bool
) -> RipLogCheck | None:
    """The run's comparison of a CD FLAC with the group's, or None: setting off, --skip-log-check (no log is read
    then), no CD FLAC going up, no log read."""
    if skip_log_check or not (cfg.upload.compare_rip_logs and source == "CD" and fmt == "FLAC" and uploads_flac):
        return None
    read = await read_album_rip(path)
    return None if read is None else RipLogCheck(rip=read[0], flac_files=read[1])


def most_rip_log_requests(media: str | None, fmt: str | None, target: "BaseGazelleApi") -> int:
    """The most requests comparing a release's rip logs sends to TARGET: the cap, and the group a search row names."""
    if cfg.upload.compare_rip_logs and media == "CD" and fmt == "FLAC" and target.RIP_LOG_BOUNDS is not None:
        return REQUESTS_PER_TRACKER + 1
    return 0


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
    if not isinstance(listed, list) or not listed:
        raise LogFetchFailed("the tracker lists no log for it")
    found = tuple(log_id for value in listed if (log_id := numeric_id(value)) is not None)
    if len(found) != len(listed):
        raise LogFetchFailed("the tracker lists no log for it")
    return found


# Some malformed logs make cambia panic, which aborts the process (and under salmon web, the server): no except
# catches it. So a child parses each log first, the album's and the fetched ones alike, and only a log it read is
# parsed here.
_PARSE_IN_A_CHILD = "import sys, cambia; cambia.parse_log_content(sys.stdin.buffer.read())"
PARSE_SECONDS = 30


async def _parsed_safely(raw: bytes) -> "cambia.CambiaResponse | None":
    """A log as cambia parses it, once a child parsed it without failing or ending within PARSE_SECONDS; else None."""
    with anyio.move_on_after(PARSE_SECONDS):
        child = await anyio.run_process([sys.executable, "-I", "-c", _PARSE_IN_A_CHILD], input=raw, check=False)
        if child.returncode == 0:
            try:
                return await anyio.to_thread.run_sync(cambia.parse_log_content, raw)
            except ValueError:
                return None
    return None


async def fetch_rip(site: "BaseGazelleApi", torrent_id: int, log_ids: Sequence[int]) -> Rip:
    """A torrent's rip, from one riplog call per log."""
    responses = []
    for log_id in log_ids:
        try:
            answer = await site.api_call("riplog", params={"id": torrent_id, "logid": log_id})
        except RequestFailedError as err:
            raise LogFetchFailed(f"could not fetch its log: {err}") from err
        response = await _parsed_safely(decode_riplog(answer))
        if response is None:
            raise LogFetchFailed("cambia could not read its log")
        responses.append(response)
    try:
        rip = rip_from_cambia(responses)
    except UnclearDiscs as err:
        raise LogFetchFailed("its log holds appended logs without a TOC") from err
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
    """One candidate, its logs fetched within the cap: a log id lookup first when the group gave none.

    However many logs it has (a rerip log, both discs in one file), compare tells by the discs they hold.
    """
    torrent_id = numeric_id(candidate.torrent.get("id"))
    if torrent_id is None:
        return _skipped(candidate, "the tracker gave no torrent id")
    try:
        log_ids = candidate.log_ids
        if log_ids is None:
            _spend(check, site, 1)
            log_ids = await log_ids_of(site, torrent_id)
            if len(log_ids) > REQUESTS_PER_TRACKER - check.spent.get(site.site_code, 0):
                return _skipped(candidate, "request cap")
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
    check: RipLogCheck, site: "BaseGazelleApi", group: dict, flagged: Collection[object]
) -> GroupComparison | None:
    """Our rip against the group's candidates, as a torrentgroup answer gives them, and its CD FLACs with no log;
    None when it has neither.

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
    unlogged = tuple(logless(group, check.flac_files))
    comparison = None
    if found or unlogged:
        outcomes = await _outcomes(check, site, found, bounds)
        comparison = GroupComparison(
            len(found),
            outcomes,
            group_info=group.get("group") or {},
            logless=unlogged,
            unfetchable=unfetchable(group, check.flac_files),
        )
    check.results[key] = comparison
    return comparison


def held_ids(held: Iterable[dict]) -> set[int]:
    """The ids of the torrents the DUPE RISK lines named: a search row names them torrentId, a fetched group id."""
    return {number for torrent in held if (number := numeric_id(torrent.get("id", torrent.get("torrentId"))))}


def _logged_cd_flac(torrent: object) -> bool:
    if not isinstance(torrent, dict):
        return False
    return (torrent.get("media"), torrent.get("format")) == ("CD", "FLAC") and torrent.get("hasLog") is True


async def _group_to_compare(check: RipLogCheck, site: "BaseGazelleApi", group_id: int, rset: dict) -> dict | None:
    """The group with its torrents' file lists and log ids: rset when it is a fetched group, else one torrentgroup.

    Fetched only when the search row shows a CD FLAC with a log, and once per tracker per upload. None: not compared.
    """
    if "group" in rset:
        return rset
    if site.site_code in check.groups_fetched or not any(_logged_cd_flac(t) for t in rset.get("torrents") or []):
        return None
    check.groups_fetched.add(site.site_code)
    try:
        return await site.torrentgroup(group_id)
    except RequestError as err:
        click.secho(f"Rip logs: could not fetch group {group_id} from {site.site_string}: {err}", fg="yellow")
        return None


def _within_lines(site: "BaseGazelleApi", outcome: Outcome, our_score: int | None, described: str) -> list[str]:
    torrent_id = outcome.torrent.get("id")
    if outcome.reason == SAME_AUDIO:
        lines = [f"  Same audio as torrent {torrent_id} ({described}): every track's CRC matches"]
    else:
        colon = ":" if outcome.label else ""
        lines = [f"  Within {site.site_string}'s reporting thresholds of torrent {torrent_id} ({described}){colon}"]
    their_score = outcome.torrent.get("logScore")
    if outcome.label == "dupe":
        scores = f"its log scores {their_score}"
        if our_score is not None:
            scores = f"your log scores {our_score}, its {their_score}"
        lines.append(f"    likely a dupe ({scores})")
    elif outcome.label == "trump":
        lines.append(f"    a likely trump, if {site.site_string} scores your log higher than {their_score}")
    return lines


def print_comparison(
    site: "BaseGazelleApi", comparison: GroupComparison, describe: Callable[[dict, dict], str], our_score: int | None
) -> None:
    """The comparison under the torrent list: the torrents within the thresholds, those with no log, and those not
    compared, by reason."""
    compared = [outcome for outcome in comparison.outcomes if outcome.compared]
    if comparison.candidates:
        heading = (
            f"compared {len(compared)} of {comparison.candidates} CD FLACs with your track count on {site.site_string}"
        )
    elif comparison.unfetchable:
        heading = f"no CD FLAC with your track count on {site.site_string} has a log salmon can fetch"
    else:
        heading = f"no CD FLAC with your track count on {site.site_string} has a log"
    click.secho(f"\nRip logs: {heading}", fg="cyan", bold=True)
    within = [outcome for outcome in compared if outcome.within]
    for outcome in within:
        lines = _within_lines(site, outcome, our_score, describe(outcome.torrent, comparison.group_info))
        color = {"dupe": "red", "trump": "green"}.get(outcome.label or "")
        click.secho("\n".join(lines), fg=color)
    for torrent in comparison.logless:
        click.secho(
            f"  Torrent {torrent.get('id')} ({describe(torrent, comparison.group_info)}) has no log: if it is the same "
            "mastering, your logged rip would likely trump it.",
            fg="green",
        )
    for outcome in compared:
        if not outcome.within:
            click.secho(f"  Not within: torrent {outcome.torrent.get('id')} ({outcome.reason})")
    skipped: dict[str, list[str]] = {}
    for outcome in comparison.outcomes:
        if not outcome.compared:
            skipped.setdefault(outcome.reason, []).append(str(outcome.torrent.get("id")))
    for reason, ids in skipped.items():
        click.secho(f"  Not compared: torrent{'s' if len(ids) > 1 else ''} {', '.join(ids)} ({reason})", dim=True)
    if compared and not within:
        click.secho(f"  None of these is within {site.site_string}'s reporting thresholds; moderators still decide.")


async def _refuses_to_upload_anyway(
    check: RipLogCheck, key: tuple[str, int], comparison: GroupComparison, flagged: Collection[object]
) -> bool:
    """With a torrent within the bounds, a likely dupe, a likely trump or neither, "Upload anyway?", once per tracker
    and group; True when the answer is no, now or then.

    Not asked with -yyy, nor when every torrent within is one the DUPE RISK lines already named.
    """
    if key in check.refused:
        return True
    within = {outcome.torrent.get("id") for outcome in comparison.outcomes if outcome.within}
    if not within or within <= set(flagged) or key in check.asked or await interaction.assume_defaults():
        return False
    check.asked.add(key)
    if await interaction.confirm("Upload anyway?", default=True):
        return False
    check.refused.add(key)
    return True


async def rip_log_answer(
    check: RipLogCheck | None,
    site: "BaseGazelleApi",
    group_id: int,
    rset: dict,
    *,
    flagged: Collection[object],
    describe: Callable[[dict, dict], str],
    only_new: bool = False,
) -> bool:
    """Compare our rip with the group's CD FLACs and print it; with a torrent within the thresholds (a likely dupe, a
    likely trump or neither), ask "Upload anyway?". A CD FLAC with no log is named, never asked about. True when the
    user said no.

    rset is the group as printed: a search row or a fetched group. Compared once per tracker and group, and printed
    again from that after, unless only_new.
    """
    if check is None or site.RIP_LOG_BOUNDS is None:
        return False
    key = (site.site_code, group_id)
    if key in check.results:
        if only_new:
            return False
        comparison = check.results[key]
    else:
        group = await _group_to_compare(check, site, group_id, rset)
        comparison = None if group is None else await compare_group(check, site, group, flagged)
    if comparison is None:
        return False
    print_comparison(site, comparison, describe, check.rip.score)
    return await _refuses_to_upload_anyway(check, key, comparison, flagged)
