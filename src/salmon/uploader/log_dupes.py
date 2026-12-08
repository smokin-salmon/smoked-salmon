"""Whether a CD rip is likely the same mastering as another, from both rips' logs (#1228).

Pure: no request, no question. ``compare`` decides for two rips and a tracker's bounds, with a short reason; each rule
is a function of its own returning its decision, in the order the design gives (docs/plans/1228-log-dupes-design.md),
and ``compare`` only applies them. An edition on RED and OPS is its audio (TOC and peaks), so a rip is compared with
every CD FLAC of the group, whatever its edition heading.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Literal

import cambia

from salmon.checks.logs import log_score
from salmon.common.strings import numeric_id
from salmon.trackers.rip_log_bounds import RipLogBounds

FULL_SCALE = 1_000_000  # A peak of 100.0 % (EAC) or 1.000000 (XLD), in millionths
SAME_AUDIO = "same audio: every track's CRC matches"  # The reason of a match without a TOC


@dataclass(frozen=True, slots=True)
class RipTrack:
    """One track as a log gives it: its end sector (None without a TOC), peak in millionths, and copy CRC."""

    end_sector: int | None
    peak: int | None
    crc: str | None


@dataclass(frozen=True, slots=True)
class RipDisc:
    """One disc of a rip, from its log: ripper is "EAC", "XLD" or another ripper's name."""

    tracks: tuple[RipTrack, ...]
    ripper: str
    has_toc: bool
    range_rip: bool = False


@dataclass(frozen=True, slots=True)
class Rip:
    """A rip, one disc per TOC its logs give, and its log score (None when none could be read)."""

    discs: tuple[RipDisc, ...]
    score: int | None


@dataclass(frozen=True, slots=True)
class Decision:
    """Whether two rips are within a tracker's reporting thresholds, and why in a few words."""

    within: bool
    reason: str


@dataclass
class _DiscRead:
    """One disc's logs as they are read: an appended rerip log's copy of a track replaces the earlier one."""

    ends: dict[int, int] = field(default_factory=dict)
    tracks: dict[int, tuple[int | None, str | None]] = field(default_factory=dict)
    ripper: str = ""
    range_rip: bool = False

    def add(self, parsed: cambia.ParsedLog) -> None:
        self.ripper = parsed.ripper.name
        self.ends.update({entry.track: entry.end_sector for entry in parsed.toc.raw.entries})
        for track in parsed.tracks:
            peak = None if track.peak_level is None else round(track.peak_level * FULL_SCALE)
            self.tracks[track.num] = (peak, track.test_and_copy.copy_hash or None)
            self.range_rip = self.range_rip or track.is_range

    def disc(self) -> RipDisc | None:
        # The TOC's tracks the log ripped: an enhanced CD's data track is in its TOC only. A track left unripped
        # leaves one FLAC fewer, which the candidates' file count already tells apart.
        numbers = sorted(number for number in self.ends if number in self.tracks) if self.ends else sorted(self.tracks)
        if not numbers:
            return None
        tracks = tuple(RipTrack(self.ends.get(number), *self.tracks[number]) for number in numbers)
        return RipDisc(tracks=tracks, ripper=self.ripper, has_toc=bool(self.ends), range_rip=self.range_rip)


class UnclearDiscs(ValueError):
    """A log file holds appended logs, one of them without a TOC: which disc each track is on is unknown.

    index is the file's place among the parses given. The log check refuses these logs too (checks/logs.py).
    """

    def __init__(self, index: int) -> None:
        super().__init__("appended logs without a TOC")
        self.index = index


def rip_from_cambia(responses: Sequence[cambia.CambiaResponse]) -> Rip | None:
    """A rip from its logs as cambia parsed them, one disc per TOC; None when no log holds a track.

    A log without a TOC has no TOC id: each such file is a disc of its own. The score is the lowest of the logs', and
    unknown when one of them is.

    Raises:
        UnclearDiscs: A file holds appended logs and one has no TOC: they would merge into one disc.
    """
    reads: dict[str, _DiscRead] = {}
    for index, response in enumerate(responses):
        logs = response.parsed.parsed_logs
        if len(logs) > 1 and not all(parsed.toc.accurip_tocid.hash for parsed in logs):
            raise UnclearDiscs(index)
        for parsed in logs:
            reads.setdefault(parsed.toc.accurip_tocid.hash or f"no TOC, log {index}", _DiscRead()).add(parsed)
    discs = tuple(disc for read in reads.values() if (disc := read.disc()) is not None)
    if not discs:
        return None
    scores = [log_score(response) for response in responses]
    known = [score for score in scores if score is not None]
    return Rip(discs=discs, score=min(known) if known and len(known) == len(scores) else None)


def counted(number: int, thing: str) -> str:
    """A number of things, in words: "1 disc", "2 discs"."""
    return f"{number} {thing}{'' if number == 1 else 's'}"


def verdict(our_score: int | None, their_score: int | None) -> Literal["dupe", "trump"] | None:
    """For two rips within the bounds: a likely dupe when theirs scores 100, or ours no better; a likely trump when
    ours scores better than theirs (ours is cambia's score: the tracker may score it otherwise).

    None when their score is unknown, or under 100 and ours unknown: within the thresholds, but neither label.
    """
    if their_score is None:
        return None
    if their_score >= 100:
        return "dupe"
    if our_score is None:
        return None
    return "trump" if our_score > their_score else "dupe"


def compare(ours: Rip, theirs: Rip, bounds: RipLogBounds) -> Decision:
    """Whether two rips are within the bounds: every one of our discs within its own disc of theirs."""
    if len(ours.discs) != len(theirs.discs):
        return Decision(False, f"{counted(len(theirs.discs), 'disc')} against your {len(ours.discs)}")
    if len(ours.discs) == 1:
        return compare_disc(ours.discs[0], theirs.discs[0], bounds)
    within = [[compare_disc(our, their, bounds).within for their in theirs.discs] for our in ours.discs]
    for number, row in enumerate(within, 1):
        if not any(row):
            return Decision(False, f"your disc {number} is within none of its discs")
    if not _each_paired(within):
        return Decision(False, "no pairing of the discs has each within its own")
    return Decision(True, f"each of the {len(ours.discs)} discs within")


def _each_paired(within: list[list[bool]]) -> bool:
    """Whether each of our discs (a row) pairs with a disc of theirs (a column) it is within, no disc twice.

    A matching by augmenting paths: a disc of ours takes a free disc of theirs, or one whose holder can move to
    another. Greedy pairing would miss one where our first disc takes the disc our second needs.
    """
    holder: dict[int, int] = {}  # Their disc: the disc of ours paired with it

    def place(ours: int, tried: set[int]) -> bool:
        for theirs, fits in enumerate(within[ours]):
            if fits and theirs not in tried:
                tried.add(theirs)
                if theirs not in holder or place(holder[theirs], tried):
                    holder[theirs] = ours
                    return True
        return False

    return all(place(ours, set()) for ours in range(len(within)))


def compare_disc(ours: RipDisc, theirs: RipDisc, bounds: RipLogBounds) -> Decision:
    """Whether one disc of ours is within the bounds of one disc of theirs."""
    if len(ours.tracks) != len(theirs.tracks):
        return Decision(False, f"{counted(len(theirs.tracks), 'track')} against your {len(ours.tracks)}")
    if ours.range_rip or theirs.range_rip:
        return Decision(False, "a range rip: no peak per track")
    if not (ours.has_toc and theirs.has_toc):
        return _same_crcs(ours, theirs)
    toc = _toc(ours, theirs, bounds)
    if not toc.within:
        return toc
    peaks = _peaks(ours, theirs, bounds)
    return toc if peaks.within else peaks


def _same_crcs(ours: RipDisc, theirs: RipDisc) -> Decision:
    """A log without a TOC: within only when every track's copy CRC matches, which is the same audio."""
    if all(o.crc and o.crc == t.crc for o, t in zip(ours.tracks, theirs.tracks, strict=True)):
        return Decision(True, SAME_AUDIO)
    return Decision(False, "a log without a TOC, and the CRCs differ")


def _drift(shifts: list[int]) -> int:
    return max(shifts) - min(shifts)


def _without_postgap(shifts: list[int], bounds: RipLogBounds) -> list[int]:
    """The shifts without the last track's when it is a postgap the bounds leave out."""
    if bounds.postgap is None or len(shifts) < 2:
        return shifts
    rest = shifts[:-1]
    if any(_drift([*rest, shifts[-1] + gap]) < bounds.max_drift for gap in (bounds.postgap, -bounds.postgap)):
        return rest
    return shifts


def _toc(ours: RipDisc, theirs: RipDisc, bounds: RipLogBounds) -> Decision:
    """The TOC bounds: shift and drift, from the two rips' end sectors track by track."""
    pairs = [(o.end_sector, t.end_sector) for o, t in zip(ours.tracks, theirs.tracks, strict=True)]
    shifts = [t - o for o, t in pairs if o is not None and t is not None]
    if len(shifts) != len(pairs):
        return Decision(False, "a track missing from a TOC")
    shifts = _without_postgap(shifts, bounds)
    drift = _drift(shifts)
    if drift >= bounds.max_drift:
        return Decision(False, f"TOC drift of {drift} sectors")
    largest = max(abs(shift) for shift in shifts)
    if bounds.max_largest_shift is not None and largest >= bounds.max_largest_shift:
        return Decision(False, f"TOC shift of {largest} sectors")
    average = sum(abs(shift) for shift in shifts) / len(shifts)
    if bounds.max_average_shift is not None and average >= bounds.max_average_shift:
        return Decision(False, f"average TOC shift of {average:g} sectors")
    return Decision(True, f"TOC shift of {largest} sectors, drift of {drift}")


def _full_scale(ours: RipDisc, our_peak: int, theirs: RipDisc, their_peak: int, bounds: RipLogBounds) -> bool:
    """Whether the bounds leave out a track an EAC log peaks at full scale and an XLD log just under it."""
    if bounds.full_scale_xld is None:
        return False
    by_ripper = {ours.ripper: our_peak, theirs.ripper: their_peak}
    low, high = bounds.full_scale_xld
    return by_ripper.get("EAC") == FULL_SCALE and low <= by_ripper.get("XLD", -1) < high


def _peaks_close(a: int, b: int, bounds: RipLogBounds) -> bool:
    difference = abs(a - b)
    if difference == 0:
        return True  # Two silent tracks (0) too, which a percent of the smaller cannot tell
    if bounds.max_peak_difference is not None and difference >= bounds.max_peak_difference:
        return False
    return bounds.max_peak_percent is None or difference * 100 < min(a, b) * bounds.max_peak_percent


def _peaks(ours: RipDisc, theirs: RipDisc, bounds: RipLogBounds) -> Decision:
    """The peak bounds, track by track."""
    for number, (o, t) in enumerate(zip(ours.tracks, theirs.tracks, strict=True), 1):
        if o.peak is None or t.peak is None:
            return Decision(False, f"no peak for track {number}")
        if _full_scale(ours, o.peak, theirs, t.peak, bounds):
            continue
        if not _peaks_close(o.peak, t.peak, bounds):
            peaks = f"{o.peak / FULL_SCALE:.6f}, {t.peak / FULL_SCALE:.6f}"
            return Decision(False, f"track {number}'s peaks differ ({peaks})")
    return Decision(True, "peaks within")


@dataclass(frozen=True, slots=True)
class Candidate:
    """A torrent of the group whose log is worth fetching, as the group gives it.

    log_ids is None when the group does not list them (RED): a torrent call gives them. score is its logScore, None
    when the group gives none.
    """

    torrent: dict
    log_ids: tuple[int, ...] | None
    score: int | None


def flac_count(file_list: str) -> int:
    """The FLAC files of a tracker's fileList: entries of name{{{size}}} joined by |||."""
    return sum(entry.split("{{{", 1)[0].lower().endswith(".flac") for entry in file_list.split("|||"))


def _log_ids(torrent: dict) -> tuple[int, ...] | None | Literal[False]:
    """The torrent's log ids when the group lists them, None when it does not; False when it lists none, or one that
    is not an id."""
    listed = torrent.get("ripLogIds")
    if listed is None:
        return None
    if not isinstance(listed, list) or not listed:
        return False
    found = tuple(log_id for value in listed if (log_id := numeric_id(value)) is not None)
    return found if len(found) == len(listed) else False


def _logged_with_our_count(torrent: object, our_flacs: int) -> bool:
    if not isinstance(torrent, dict):
        return False
    if (torrent.get("media"), torrent.get("format")) != ("CD", "FLAC") or torrent.get("hasLog") is not True:
        return False
    file_list = torrent.get("fileList")
    return isinstance(file_list, str) and flac_count(file_list) == our_flacs


def _candidate(torrent: dict, ours: Rip, our_flacs: int) -> Candidate | None:
    if not _logged_with_our_count(torrent, our_flacs):
        return None
    log_ids = _log_ids(torrent)
    if log_ids is False:
        return None
    score = torrent.get("logScore")
    return Candidate(torrent, log_ids, score if isinstance(score, int) and not isinstance(score, bool) else None)


def candidates(group: dict, ours: Rip, our_flacs: int, flagged: Collection[object]) -> list[Candidate]:
    """The group's torrents to compare with our rip: logged CD FLACs with our number of FLAC files.

    Those in flagged (the edition's own, already named as a dupe risk) first, then in the group's order.
    """
    found = [
        candidate
        for torrent in group.get("torrents") or []
        if isinstance(torrent, dict) and (candidate := _candidate(torrent, ours, our_flacs)) is not None
    ]
    return sorted(found, key=lambda candidate: candidate.torrent.get("id") not in flagged)


def unfetchable(group: dict, our_flacs: int) -> int:
    """The group's CD FLACs with a log and our number of FLAC files that it lists no log id for, or one that is not
    an id: not compared, since their log cannot be fetched."""
    return sum(
        _logged_with_our_count(torrent, our_flacs) and _log_ids(torrent) is False
        for torrent in group.get("torrents") or []
    )


def logless(group: dict, our_flacs: int) -> list[dict]:
    """The group's CD FLACs without a log and with our number of FLAC files, in every edition: if one is the same
    mastering, a logged rip would likely trump it. One whose log or files the group does not say is not named."""
    return [
        torrent
        for torrent in group.get("torrents") or []
        if isinstance(torrent, dict)
        and (torrent.get("media"), torrent.get("format")) == ("CD", "FLAC")
        and torrent.get("hasLog") is False
        and isinstance(file_list := torrent.get("fileList"), str)
        and flac_count(file_list) == our_flacs
    ]


def cost(candidate: Candidate, ours: Rip) -> int:
    """The requests comparing a candidate takes: its logs, and first a torrent call when the group lists none.

    Without the group's list, one log per disc of ours; the torrent call tells the count, checked against the cap then.
    """
    return len(candidate.log_ids) if candidate.log_ids is not None else 1 + len(ours.discs)
