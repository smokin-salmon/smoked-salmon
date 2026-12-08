"""Whether two CD rips' logs are within a tracker's reporting bounds for the same mastering (#1228).

The bounds are RED's and OPS's own, from their tracker classes; the two TOC tables are the ones both trackers' wiki
pages give (end sectors, CD 1 then CD 2).
"""

import random
from collections.abc import Sequence

import cambia
import pytest
from helpers.rip_logs import appended, eac_log, xld_log

from salmon.trackers.base import BaseGazelleApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.trackers.rip_log_bounds import RipLogBounds
from salmon.uploader import log_dupes
from salmon.uploader.log_dupes import (
    Candidate,
    Decision,
    Rip,
    RipDisc,
    RipTrack,
    UnclearDiscs,
    candidates,
    compare,
    cost,
    flac_count,
    logless,
    rip_from_cambia,
    verdict,
)


def bounds_of(tracker: type[BaseGazelleApi]) -> RipLogBounds:
    assert tracker.RIP_LOG_BOUNDS is not None
    return tracker.RIP_LOG_BOUNDS


RED = bounds_of(RedApi)
OPS = bounds_of(OpsApi)

TABLE_1 = ([12437, 25697, 38784, 49692, 61214], [12404, 25664, 38751, 49659, 61189])
TABLE_2 = ([116951, 124531, 145506, 163839, 175856], [116919, 124499, 145486, 163806, 175824])
BASE = TABLE_1[0]
BOTH = pytest.mark.parametrize("bounds", [RED, OPS], ids=["RED", "OPS"])


def disc(
    ends: list[int],
    peaks: Sequence[float | None] | None = None,
    *,
    ripper: str = "EAC",
    crcs: list[str] | None = None,
    has_toc: bool = True,
    range_rip: bool = False,
) -> RipDisc:
    track_peaks: list[float | None] = list(peaks) if peaks is not None else [0.9] * len(ends)
    crcs = crcs if crcs is not None else [f"{n:08X}" for n in range(len(ends))]
    tracks = tuple(
        RipTrack(
            end_sector=end if has_toc else None,
            peak=None if peak is None else round(peak * 1_000_000),
            crc=crc,
        )
        for end, peak, crc in zip(ends, track_peaks, crcs, strict=True)
    )
    return RipDisc(tracks=tracks, ripper=ripper, has_toc=has_toc, range_rip=range_rip)


def rip(*discs: RipDisc, score: int | None = 100) -> Rip:
    return Rip(discs=discs, score=score)


def shifted(ends: list[int], shifts: list[int]) -> list[int]:
    return [end + shift for end, shift in zip(ends, shifts, strict=True)]


@BOTH
def test_table_1_is_within(bounds) -> None:
    assert compare(rip(disc(TABLE_1[0])), rip(disc(TABLE_1[1])), bounds).within is True


@BOTH
def test_table_2_drift_of_13_is_outside(bounds) -> None:
    decision = compare(rip(disc(TABLE_2[0])), rip(disc(TABLE_2[1])), bounds)
    assert decision.within is False
    assert "13" in decision.reason


@pytest.mark.parametrize(
    ("shifts", "within"),
    [
        ([36] * 5, True),
        ([37] * 5, False),
        ([33, 33, 33, 33, 25], True),  # Table 1: an average of 31.4, the last track included
        ([40, 31, 31, 31, 31], True),  # The largest shift is over 37, the average is not
    ],
)
def test_ops_takes_the_average_of_every_track(shifts: list[int], within: bool) -> None:
    assert compare(rip(disc(BASE)), rip(disc(shifted(BASE, shifts))), OPS).within is within


@pytest.mark.parametrize(
    ("shifts", "within"),
    [
        ([49] * 5, True),
        ([50] * 5, False),
        ([52, 45, 45, 45, 45], False),  # The average is under 50, the largest is not
    ],
)
def test_red_takes_the_largest_shift(shifts: list[int], within: bool) -> None:
    assert compare(rip(disc(BASE)), rip(disc(shifted(BASE, shifts))), RED).within is within


@BOTH
def test_drift_is_on_signed_shifts(bounds) -> None:
    decision = compare(rip(disc(BASE)), rip(disc(shifted(BASE, [5, -5, 5, -5, 5]))), bounds)
    assert decision.within is False
    assert "10" in decision.reason


@pytest.mark.parametrize(
    ("last", "red", "ops"),
    [
        (183, True, False),  # A 150-sector postgap on the last track
        (-117, True, False),  # The same, the other rip holding it
        (120, False, False),  # Not a postgap
    ],
)
def test_a_postgap_on_the_last_track(last: int, red: bool, ops: bool) -> None:
    theirs = rip(disc(shifted(BASE, [33, 33, 33, 33, last])))
    assert compare(rip(disc(BASE)), theirs, RED).within is red
    assert compare(rip(disc(BASE)), theirs, OPS).within is ops


@pytest.mark.parametrize(
    ("ours", "theirs", "red", "ops"),
    [
        (("EAC", 0.987), ("XLD", 0.987), True, True),
        (("EAC", 1.0), ("XLD", 0.998), True, True),
        (("XLD", 0.998), ("EAC", 1.0), True, True),
        (("EAC", 1.0), ("XLD", 0.985), False, False),
        (("EAC", 0.987), ("EAC", 0.988), False, True),
        (("XLD", 1.0), ("XLD", 0.998), False, True),
        (("XLD", 0.5), ("XLD", 0.506), False, False),
    ],
)
def test_peaks(ours: tuple[str, float], theirs: tuple[str, float], red: bool, ops: bool) -> None:
    def one_track_at(ripper: str, peak: float) -> Rip:
        return rip(disc(BASE, [peak, 0.9, 0.9, 0.9, 0.9], ripper=ripper))

    assert compare(one_track_at(*ours), one_track_at(*theirs), RED).within is red
    assert compare(one_track_at(*ours), one_track_at(*theirs), OPS).within is ops


@BOTH
def test_a_missing_peak_is_no_match(bounds) -> None:
    assert compare(rip(disc(BASE)), rip(disc(BASE, [None, 0.9, 0.9, 0.9, 0.9])), bounds).within is False


@BOTH
def test_a_range_rip_is_no_match(bounds) -> None:
    assert compare(rip(disc(BASE)), rip(disc(BASE, range_rip=True)), bounds).within is False


@BOTH
def test_bonus_tracks_are_no_match(bounds) -> None:
    ends = [n * 10000 for n in range(1, 16)]
    decision = compare(rip(disc(ends[:12])), rip(disc(ends)), bounds)
    assert decision.within is False
    assert "15" in decision.reason


@BOTH
def test_another_disc_count_is_no_match(bounds) -> None:
    decision = compare(rip(disc(BASE)), rip(disc(BASE), disc(TABLE_2[0])), bounds)
    assert decision == Decision(False, "2 discs against your 1")
    assert compare(rip(disc(BASE), disc(TABLE_2[0])), rip(disc(BASE)), bounds).reason == "1 disc against your 2"


@BOTH
def test_two_discs_match_only_when_each_does(bounds) -> None:
    first, second = disc(BASE), disc([10000, 20000, 30000, 40000])
    other_second = disc([10300, 20300, 30300, 40300])
    assert compare(rip(first, second), rip(first, other_second), bounds).within is False
    assert compare(rip(first, second), rip(second, first), bounds).within is True


@BOTH
def test_discs_pair_whichever_way_they_match(bounds) -> None:
    # Our first disc is within both of theirs, our second within their first only: the second takes it.
    ends = [10000, 20000, 30000, 40000]
    ours = rip(disc([end + 20 for end in ends]), disc([end - 25 for end in ends]))
    theirs = rip(disc(ends), disc([end + 40 for end in ends]))
    assert compare(ours, theirs, bounds).within is True


@BOTH
def test_two_silent_tracks_are_within(bounds) -> None:
    peaks = [0.0, 0.9, 0.9, 0.9, 0.9]
    assert compare(rip(disc(BASE, peaks)), rip(disc(BASE, peaks)), bounds).within is True


def test_a_rip_with_a_log_of_unknown_score_has_an_unknown_score(monkeypatch: pytest.MonkeyPatch) -> None:
    scores = iter([100, None])
    monkeypatch.setattr(log_dupes, "log_score", lambda _response: next(scores))
    logs = [eac_log(BASE, [0.9] * 5), eac_log(TABLE_2[0], [0.9] * 5)]
    found = rip_from_cambia([cambia.parse_log_content(log) for log in logs])
    assert found is not None
    assert len(found.discs) == 2
    assert found.score is None


def test_appended_logs_of_two_discs_are_two_discs() -> None:
    found = rip_from_cambia(
        [cambia.parse_log_content(appended(eac_log(BASE, [0.9] * 5), eac_log(TABLE_2[0], [0.9] * 5)))]
    )
    assert found is not None
    assert sorted([track.end_sector for track in disc.tracks] for disc in found.discs) == [BASE, TABLE_2[0]]


def test_appended_logs_without_a_toc_can_not_be_told_apart() -> None:
    # Two discs' logs, or a disc and its rerip log: without a TOC, which disc a track is on is unknown.
    logs = appended(eac_log(BASE, [0.9] * 5, toc=False), eac_log(TABLE_2[0], [0.8] * 5, toc=False))
    with pytest.raises(UnclearDiscs):
        rip_from_cambia([cambia.parse_log_content(logs)])


def test_one_log_without_a_toc_is_a_disc_of_its_crcs() -> None:
    found = rip_from_cambia([cambia.parse_log_content(eac_log(BASE, [0.9] * 5, toc=False))])
    assert found is not None
    (only,) = found.discs
    assert only.has_toc is False
    assert len(only.tracks) == 5


@BOTH
def test_an_enhanced_cds_data_track_is_left_out(bounds) -> None:
    ends = [13499, 31499, 50000]
    # The data session starts 11400 sectors after the audio one ends, as on a real disc (cambia checks it).
    logs = [eac_log(ends, [0.9, 0.9, 0.9], data_track=(50000 + 1 + 11400, 79400)) for _ in range(2)]
    ours, theirs = (rip_from_cambia([cambia.parse_log_content(log)]) for log in logs)
    assert ours is not None and theirs is not None
    assert [track.end_sector for track in ours.discs[0].tracks] == ends
    assert compare(ours, theirs, bounds).within is True


@BOTH
def test_without_a_toc_only_equal_crcs_match(bounds) -> None:
    crcs = ["0A0A0A0A", "1B1B1B1B", "2C2C2C2C", "3D3D3D3D", "4E4E4E4E"]
    ours = rip(disc(BASE, crcs=crcs, has_toc=False))
    same = compare(ours, rip(disc(BASE, crcs=crcs)), bounds)
    assert same.within is True
    assert "CRC" in same.reason
    other = compare(ours, rip(disc(BASE, crcs=[*crcs[:4], "5F5F5F5F"])), bounds)
    assert other.within is False


@pytest.mark.parametrize(
    ("ours", "theirs", "label"),
    [
        (100, 100, "dupe"),
        (99, 100, "dupe"),
        (None, 100, "dupe"),  # Theirs is 100: no score of ours beats it
        (100, 85, "trump"),
        (85, 85, "dupe"),
        (80, 85, "dupe"),
        (None, 85, None),
        (100, None, None),
    ],
)
def test_verdict(ours: int | None, theirs: int | None, label: str | None) -> None:
    assert verdict(ours, theirs) == label


def _random_ends(rng: random.Random) -> list[int]:
    end = rng.randint(0, 200)
    ends = []
    for _ in range(rng.randint(5, 20)):
        end += rng.randint(2000, 30000)
        ends.append(end)
    return ends


def test_a_constant_shift_under_the_bound_always_matches() -> None:
    rng = random.Random(1228)
    for _ in range(200):
        ends = _random_ends(rng)
        red_shift, ops_shift = rng.randint(-49, 49), rng.randint(-36, 36)
        assert compare(rip(disc(ends)), rip(disc([end + red_shift for end in ends])), RED).within
        assert compare(rip(disc(ends)), rip(disc([end + ops_shift for end in ends])), OPS).within


def test_a_drift_of_10_or_more_never_matches() -> None:
    rng = random.Random(1228)
    for _ in range(200):
        ends = _random_ends(rng)
        shift = rng.randint(-20, 20)
        shifts = [shift] * len(ends)
        # On a track before the last, which RED's postgap exception never leaves out.
        shifts[rng.randrange(len(ends) - 1)] += rng.choice((-1, 1)) * rng.randint(10, 40)
        theirs = rip(disc(shifted(ends, shifts)))
        assert not compare(rip(disc(ends)), theirs, RED).within
        assert not compare(rip(disc(ends)), theirs, OPS).within


def test_eac_and_xld_logs_read_to_one_scale() -> None:
    ends, peaks = [13499, 31499, 50000], [0.987, 1.0, 0.5]
    eac = rip_from_cambia([cambia.parse_log_content(eac_log(ends, peaks))])
    xld = rip_from_cambia([cambia.parse_log_content(xld_log(ends, peaks))])
    assert eac is not None and xld is not None
    for read, ripper in ((eac, "EAC"), (xld, "XLD")):
        (only,) = read.discs
        assert only.ripper == ripper
        assert only.has_toc is True
        assert [track.end_sector for track in only.tracks] == [13499, 31499, 50000]
        assert [track.peak for track in only.tracks] == [987000, 1000000, 500000]
        assert [track.crc for track in only.tracks] == ["00000001", "00000002", "00000003"]


def _file_list(flacs: int) -> str:
    entries = [f"{number:02} Track.flac{{{{{{2000000}}}}}}" for number in range(1, flacs + 1)]
    return "|||".join([*entries, "rip.log{{{4000}}}"])


def torrent(
    torrent_id: int,
    *,
    media: str = "CD",
    fmt: str = "FLAC",
    has_log: bool = True,
    flacs: int = 10,
    log_ids: list[int] | None = None,
    score: int | None = 100,
) -> dict:
    found: dict = {"id": torrent_id, "media": media, "format": fmt, "encoding": "Lossless", "hasLog": has_log}
    found["fileList"] = _file_list(flacs)
    if log_ids is not None:
        found["ripLogIds"] = log_ids
    if score is not None:
        found["logScore"] = score
    return found


ONE_DISC = rip(disc(BASE))


def ids(found: list[Candidate]) -> list[int]:
    return [candidate.torrent["id"] for candidate in found]


def test_flac_count() -> None:
    assert flac_count("01 a.flac{{{1}}}|||02 b.FLAC{{{2}}}|||rip.log{{{3}}}|||folder.jpg{{{4}}}") == 2
    assert flac_count("CD 1/01 a.flac{{{1}}}|||CD 2/01 b.flac{{{2}}}") == 2
    assert flac_count("") == 0


def test_candidates_keep_logged_cd_flacs_with_our_track_count() -> None:
    group = {
        "torrents": [
            torrent(1, log_ids=[11]),
            torrent(2, has_log=False),
            torrent(3, media="WEB"),
            torrent(4, flacs=12),
            torrent(5, log_ids=[51, 52]),  # Kept: the comparison says it has another log count
            torrent(6, fmt="MP3"),
            torrent(7),  # RED: no log ids in the group
        ]
    }
    found = candidates(group, ONE_DISC, 10, flagged=())
    assert ids(found) == [1, 5, 7]
    assert [candidate.log_ids for candidate in found] == [(11,), (51, 52), None]


def test_a_cd_flac_without_a_file_list_or_with_no_log_ids_is_dropped() -> None:
    no_file_list = torrent(1)
    del no_file_list["fileList"]
    group = {"torrents": [no_file_list, torrent(2, log_ids=[]), torrent(3, log_ids=[31])]}
    assert ids(candidates(group, ONE_DISC, 10, flagged=())) == [3]


def test_logless_names_cd_flacs_without_a_log_and_our_file_count() -> None:
    no_file_list = {key: value for key, value in torrent(6, has_log=False).items() if key != "fileList"}
    group = {
        "torrents": [
            torrent(1, has_log=False),
            torrent(2),  # A log: a candidate instead
            torrent(3, has_log=False, flacs=7),
            torrent(4, has_log=False, media="WEB"),
            {**torrent(5), "hasLog": None},  # Not said
            no_file_list,
            torrent(7, has_log=False, fmt="MP3"),
            torrent(8, has_log=False),
        ]
    }
    assert [found["id"] for found in logless(group, 10)] == [1, 8]
    assert ids(candidates(group, ONE_DISC, 10, flagged=())) == [2]


def test_flagged_torrents_come_first() -> None:
    group = {"torrents": [torrent(1), torrent(2), torrent(3), torrent(4)]}
    assert ids(candidates(group, ONE_DISC, 10, flagged={3, 2})) == [2, 3, 1, 4]


def test_a_missing_log_score_is_none() -> None:
    (found,) = candidates({"torrents": [torrent(1, score=None)]}, ONE_DISC, 10, flagged=())
    assert found.score is None


def test_cost() -> None:
    two_discs = rip(disc(BASE), disc(TABLE_2[0]))
    assert cost(Candidate(torrent=torrent(1), log_ids=(7,), score=100), ONE_DISC) == 1
    assert cost(Candidate(torrent=torrent(1), log_ids=(7, 8), score=100), two_discs) == 2
    assert cost(Candidate(torrent=torrent(1), log_ids=None, score=100), two_discs) == 3


def test_discs_in_any_order_with_a_shift_under_the_bound_are_within() -> None:
    rng = random.Random(1228)
    for _ in range(200):
        discs = [_random_ends(rng) for _ in range(rng.randint(2, 6))]
        shift = rng.randint(-36, 36)  # Under OPS's average and RED's largest
        theirs = [[end + shift for end in ends] for ends in discs]
        rng.shuffle(theirs)
        for bounds in (RED, OPS):
            ours_rip, theirs_rip = rip(*map(disc, discs)), rip(*map(disc, theirs))
            assert compare(ours_rip, theirs_rip, bounds).within is True, (discs, theirs)
