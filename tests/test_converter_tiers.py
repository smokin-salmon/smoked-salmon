"""tier_plan: each track's target in a 16-bit or 24-bit conversion, by sample-rate tier (#1282).

A track only goes down a tier (44.1/48, 88.2/96, 176.4/192 kHz), never within one, never up.
"""

import itertools
from typing import Any

import pytest

from salmon.converter.tiers import Kind, TierPlan, tier_plan

TIER_RATES = {44100, 48000, 88200, 96000, 176400, 192000}
KINDS: tuple[Kind, Kind] = ("16bit", "24bit")


def _info(*formats: tuple[int, int]) -> dict[str, dict[str, Any]]:
    """Audio info of one file per (bit depth, rate), named by them: 24-192.flac."""
    return {
        f"{bits}-{rate / 1000:g}.flac": {"precision": bits, "sample rate": rate, "channels": 2, "duration": 60}
        for bits, rate in formats
    }


def _plan(kind: Kind, *formats: tuple[int, int]) -> TierPlan:
    plan = tier_plan(kind, _info(*formats))
    assert isinstance(plan, TierPlan), plan
    return plan


# The issue's examples: each kind's output per file, or the reason none is offered.
EXAMPLES = [
    (
        ((24, 48000), (16, 48000)),
        {"24-48.flac": (16, 48000), "16-48.flac": (16, 48000)},
        # One rate: today's reason.
        "its sample rate is 48 kHz; this needs 176.4 kHz or more.",
    ),
    (
        ((24, 44100), (24, 96000)),
        {"24-44.1.flac": (16, 44100), "24-96.flac": (16, 44100)},
        "no track is at 176.4 kHz or more.",
    ),
    (
        ((24, 96000), (24, 192000)),
        {"24-96.flac": (16, 48000), "24-192.flac": (16, 48000)},
        {"24-96.flac": (24, 96000), "24-192.flac": (24, 96000)},
    ),
    (
        ((24, 88200), (24, 96000), (24, 192000)),
        {"24-88.2.flac": (16, 48000), "24-96.flac": (16, 48000), "24-192.flac": (16, 48000)},
        {"24-88.2.flac": (24, 88200), "24-96.flac": (24, 96000), "24-192.flac": (24, 96000)},
    ),
    (
        ((16, 44100), (24, 48000)),
        {"16-44.1.flac": (16, 44100), "24-48.flac": (16, 48000)},
        "no track is at 176.4 kHz or more.",
    ),
    (
        ((16, 44100), (24, 192000)),
        {"16-44.1.flac": (16, 44100), "24-192.flac": (16, 44100)},
        {"16-44.1.flac": (16, 44100), "24-192.flac": (24, 96000)},
    ),
]


@pytest.mark.parametrize(("formats", "sixteen", "twenty_four"), EXAMPLES, ids=[str(n) for n in range(1, 7)])
def test_the_issue_examples(formats, sixteen, twenty_four) -> None:
    for kind, expected in zip(KINDS, (sixteen, twenty_four), strict=True):
        plan = tier_plan(kind, _info(*formats))
        if isinstance(expected, str):
            assert plan == expected
        else:
            assert isinstance(plan, TierPlan), plan
            assert dict(plan.output) == expected


@pytest.mark.parametrize(
    ("kind", "formats", "hybrid", "label"),
    [
        ("24bit", ((24, 88200), (24, 96000), (24, 192000)), True, (24, 96000)),
        ("16bit", ((16, 44100), (24, 48000)), True, (16, 48000)),
        # The bit depths differ: a hybrid too.
        ("24bit", ((16, 44100), (24, 192000)), True, (24, 96000)),
        ("24bit", ((24, 96000), (24, 192000)), False, (24, 96000)),
        ("16bit", ((24, 44100), (24, 96000)), False, (16, 44100)),
    ],
)
def test_a_hybrid_output_is_labelled_by_its_highest_bit_depth_and_rate(kind, formats, hybrid, label) -> None:
    plan = _plan(kind, *formats)

    assert (plan.hybrid, plan.label) == (hybrid, label)


def test_each_track_says_why() -> None:
    sixteen = _plan("16bit", (16, 44100), (24, 48000), (24, 96000))
    twenty_four = _plan("24bit", (16, 44100), (24, 48000), (24, 88200), (24, 96000), (24, 192000))

    assert {name: target.reason for name, target in sixteen.targets.items()} == {
        "16-44.1.flac": "16-bit, left as it is",
        "24-48.flac": "at 48 kHz, to 16-bit at the same rate",
        "24-96.flac": "96 kHz to 48 kHz, its own family's rate in the 44.1/48 kHz tier",
    }
    assert {name: target.reason for name, target in twenty_four.targets.items()} == {
        "16-44.1.flac": "16-bit, left as it is",
        "24-48.flac": "below the 88.2/96 kHz tier, left as it is",
        "24-88.2.flac": "already at 88.2 kHz, left as it is",
        "24-96.flac": "already at 96 kHz, left as it is",
        "24-192.flac": "192 kHz to 96 kHz, its own family's rate in the 88.2/96 kHz tier",
    }
    assert _plan("16bit", (24, 44100), (24, 96000)).targets["24-96.flac"].reason == (
        "96 kHz to 44.1 kHz, the 44.1/48 kHz tier's only rate in this release"
    )
    assert _plan("24bit", (24, 192000)).targets["24-192.flac"].reason == (
        "192 kHz to 96 kHz, the family most of the tracks going down are in"
    )


def test_the_plan_lines_group_the_tracks_by_reason() -> None:
    plan = _plan("24bit", (24, 88200), (24, 96000), (24, 176400), (24, 192000))

    # In the order of their first file.
    assert plan.lines() == [
        "176.4 kHz to 88.2 kHz, its own family's rate in the 88.2/96 kHz tier: 24-176.4.flac",
        "192 kHz to 96 kHz, its own family's rate in the 88.2/96 kHz tier: 24-192.flac",
        "already at 88.2 kHz, left as it is: 24-88.2.flac",
        "already at 96 kHz, left as it is: 24-96.flac",
    ]

    assert plan.file_targets() == {
        "24-88.2.flac": None,
        "24-96.flac": None,
        "24-176.4.flac": 88200,
        "24-192.flac": 96000,
    }
    assert plan.rates == (88200, 96000)


def test_a_plan_whose_tracks_share_one_reason_has_no_lines() -> None:
    assert _plan("16bit", (24, 96000), (24, 96000)).lines() == []


# What today's _conversion_verdicts gives a source at one rate: (target rate, or the reason none is offered).
TODAY = {
    32000: (
        "its sample rate is 32 kHz; this needs 44.1 kHz or more.",
        "its sample rate is 32 kHz; this needs 176.4 kHz or more.",
    ),
    44100: (44100, "its sample rate is 44.1 kHz; this needs 176.4 kHz or more."),
    48000: (48000, "its sample rate is 48 kHz; this needs 176.4 kHz or more."),
    88200: (44100, "its sample rate is 88.2 kHz; this needs 176.4 kHz or more."),
    96000: (48000, "its sample rate is 96 kHz; this needs 176.4 kHz or more."),
    176400: (44100, 88200),
    192000: (48000, 96000),
    352800: (44100, 88200),
    384000: (48000, 96000),
}


@pytest.mark.parametrize("rate", sorted(TODAY))
def test_single_rate_sources_are_as_today(rate: int) -> None:
    for kind, bits, expected in zip(KINDS, (16, 24), TODAY[rate], strict=True):
        plan = tier_plan(kind, _info((24, rate)) | {"b.flac": {"precision": 24, "sample rate": rate}})
        if isinstance(expected, str):
            assert plan == expected
            continue
        assert isinstance(plan, TierPlan), plan
        assert set(plan.output.values()) == {(bits, expected)}
        assert plan.label == (bits, expected)
        assert not plan.hybrid
        assert plan.lines() == []


def test_ties_go_to_the_family_of_the_highest_rate() -> None:
    plan = _plan("16bit", (24, 176400), (24, 192000))

    assert set(plan.output.values()) == {(16, 48000)}
    # Its reason says so, not that most of the tracks are in that family.
    tie = "the family of the highest rate, as many tracks going down are in each"
    assert {name: target.reason for name, target in plan.targets.items()} == {
        "24-176.4.flac": f"176.4 kHz to 48 kHz, {tie}",
        "24-192.flac": f"192 kHz to 48 kHz, {tie}",
    }


def test_a_sixteen_bit_track_above_48_khz_refuses_both() -> None:
    info = _info((16, 96000), (24, 192000))

    reason = "a 16-bit track is at 96 kHz, above 48 kHz; it could not be left as it is."
    assert (tier_plan("16bit", info), tier_plan("24bit", info)) == (reason, reason)


def test_a_24_bit_track_below_44_1_refuses_16bit() -> None:
    plan = tier_plan("16bit", _info((24, 32000), (24, 96000)))

    assert plan == "a 24-bit track is at 32 kHz; a 16-bit FLAC needs 44.1 kHz or more."


def test_no_24_bit_track_refuses_16bit() -> None:
    assert tier_plan("16bit", _info((16, 44100), (16, 48000))) == "this release is already 16-bit."


# Properties, over every source of 1 to 3 tracks drawn from these formats.
FORMATS = [(16, 44100), (16, 48000), (24, 44100), (24, 48000), (24, 88200), (24, 96000), (24, 176400), (24, 192000)]
SOURCES = [sources for size in (1, 2, 3) for sources in itertools.combinations_with_replacement(FORMATS, size)]


def _tier(rate: int) -> int:
    return 0 if rate < 88200 else 1 if rate < 176400 else 2


def _plans():
    for formats in SOURCES:
        info = {f"{n:02d}.flac": {"precision": bits, "sample rate": rate} for n, (bits, rate) in enumerate(formats)}
        for kind in KINDS:
            plan = tier_plan(kind, info)
            if isinstance(plan, TierPlan):
                yield kind, info, plan


def test_properties_of_every_plan() -> None:
    plans = list(_plans())
    assert len(plans) > 100
    for kind, info, plan in plans:
        target_tier = 0 if kind == "16bit" else 1
        source_rates = {track["sample rate"] for track in info.values()}
        for name, track in info.items():
            bits, rate = plan.output[name]
            source_tier, out_tier = _tier(track["sample rate"]), _tier(rate)
            # Never up, never within a tier.
            assert rate <= track["sample rate"]
            assert out_tier < source_tier or rate == track["sample rate"]
            # 16-bit tracks are copied, and so are the 24bit kind's tracks at or below its tier.
            if track["precision"] == 16:
                assert plan.targets[name].rate is None
            if source_tier <= target_tier:
                assert rate == track["sample rate"]
            assert rate in TIER_RATES
            assert bits == (16 if kind == "16bit" else track["precision"])
        for low, high in ((44100, 48000), (88200, 96000)):
            out_rates = {rate for _bits, rate in plan.output.values()}
            if {low, high} <= out_rates:
                assert {low, high} <= source_rates, (kind, info)
        # Something is converted: a plan's output is never its source.
        assert any(target.rate is not None for target in plan.targets.values()), (kind, info)
        named = [name for line in plan.lines() for name in line.rpartition(": ")[2].split(", ")]
        assert sorted(named) == (sorted(info) if plan.lines() else [])


@pytest.mark.parametrize("rate", [64000, 50000, 120000])
def test_a_track_at_a_rate_no_tier_names_refuses_both(rate: int) -> None:
    info = _info((24, rate), (24, 192000))

    reason = f"a track is at {rate / 1000:g} kHz, a rate no tier names."
    assert (tier_plan("16bit", info), tier_plan("24bit", info)) == (reason, reason)


def test_the_plan_groups_name_the_files_of_each_reason() -> None:
    plan = _plan("24bit", (24, 88200), (24, 96000), (24, 176400), (24, 192000))

    assert plan.groups() == [
        ("176.4 kHz to 88.2 kHz, its own family's rate in the 88.2/96 kHz tier", ["24-176.4.flac"]),
        ("192 kHz to 96 kHz, its own family's rate in the 88.2/96 kHz tier", ["24-192.flac"]),
        ("already at 88.2 kHz, left as it is", ["24-88.2.flac"]),
        ("already at 96 kHz, left as it is", ["24-96.flac"]),
    ]
    assert _plan("16bit", (24, 96000), (24, 96000)).groups() == []
