"""Whether a CD rip is likely the same mastering as another, from both rips' logs (#1228).

Pure: no request, no question. ``compare`` decides for two rips and a tracker's bounds, with a short reason; each rule
is a function of its own returning its decision, in the order the design gives (docs/plans/1228-log-dupes-design.md),
and ``compare`` only applies them. An edition on RED and OPS is its audio (TOC and peaks), so a rip is compared with
every CD FLAC of the group, whatever its edition heading.
"""

from dataclasses import dataclass
from typing import Literal

from salmon.trackers.rip_log_bounds import RipLogBounds

FULL_SCALE = 1_000_000  # A peak of 100.0 % (EAC) or 1.000000 (XLD), in millionths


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


def verdict(our_score: int | None, their_score: int | None) -> Literal["dupe", "trump"] | None:
    """For two rips within the bounds: a likely dupe unless ours scores better, which is a likely trump.

    None when either score is unknown: within the thresholds, but neither label.
    """
    if our_score is None or their_score is None:
        return None
    return "trump" if our_score > their_score else "dupe"


def compare(ours: Rip, theirs: Rip, bounds: RipLogBounds) -> Decision:
    """Whether two rips are within the bounds: every one of our discs within its own disc of theirs.

    Discs pair greedily: each of ours takes the first disc of theirs not taken yet that is within the bounds.
    """
    if len(ours.discs) != len(theirs.discs):
        return Decision(False, f"{len(theirs.discs)} discs against your {len(ours.discs)}")
    if len(ours.discs) == 1:
        return compare_disc(ours.discs[0], theirs.discs[0], bounds)
    free = list(theirs.discs)
    for number, our_disc in enumerate(ours.discs, 1):
        taken = next((disc for disc in free if compare_disc(our_disc, disc, bounds).within), None)
        if taken is None:
            return Decision(False, f"your disc {number} is within none of its discs")
        free.remove(taken)
    return Decision(True, f"each of the {len(ours.discs)} discs within")


def compare_disc(ours: RipDisc, theirs: RipDisc, bounds: RipLogBounds) -> Decision:
    """Whether one disc of ours is within the bounds of one disc of theirs."""
    if len(ours.tracks) != len(theirs.tracks):
        return Decision(False, f"{len(theirs.tracks)} tracks against your {len(ours.tracks)}")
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
        return Decision(True, "same audio: every track's CRC matches")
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
