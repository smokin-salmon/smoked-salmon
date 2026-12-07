"""A tracker's bounds for reporting a CD rip as the same mastering as another, read from both rips' logs (#1228).

Set on the tracker classes (``RIP_LOG_BOUNDS``) from knowledge/tracker-rules.md (maintainers repo, 2026-12-07); the
comparison in ``salmon.uploader.log_dupes`` reads them and holds no tracker numbers. These are bounds for reporting,
not verdicts: moderators decide.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RipLogBounds:
    """Every bound set must hold for two rips to be within the tracker's reporting thresholds.

    Shifts are the differences of the two rips' end sectors, track by track; peaks are in millionths (0 to 1 000 000).
    """

    # The largest shift minus the smallest, on signed shifts: under this.
    max_drift: int = 10
    # The largest shift in absolute value: under this (RED).
    max_largest_shift: int | None = None
    # The average of the absolute shifts over every track, the last included: under this (OPS).
    max_average_shift: int | None = None
    # Two peaks differ by under this many millionths (RED).
    max_peak_difference: int | None = None
    # Two peaks differ by under this percent of the smaller one (OPS: the smaller of relative and percentage points,
    # which on peaks of 1 or under is the relative one).
    max_peak_percent: int | None = None
    # A last track whose shift differs from the others' by this many sectors, give or take the drift bound, is a
    # postgap: left out of the shift and the drift (RED).
    postgap: int | None = None
    # A track an EAC log peaks at full scale (1 000 000) and an XLD log in this range, low end included, does not
    # count against the match (RED).
    full_scale_xld: tuple[int, int] | None = None
