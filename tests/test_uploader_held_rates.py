"""The one decision of what an edition holds, by sample rate (#1300): held_in_group and edition_holdings."""

from typing import Any

import pytest
from helpers.uploader_24bit import HI_RES, flac24

from salmon.trackers.base import TagRules
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader.dupe_checker import held_in_group
from salmon.uploader.missing_formats import edition_holdings
from salmon.uploader.rate_places import UploadFormat

RED, OPS = RedApi.TAG_RULES, OpsApi.TAG_RULES
NOT_SPLIT = TagRules()
OURS = {"source": "WEB", **HI_RES, "year": 2020, "edition_title": None}
TO_24_96 = {"24bit": UploadFormat("FLAC", "24bit Lossless", 96000)}

AT_96, AT_192, UNKNOWN = flac24(11, "[24-96]"), flac24(12, "[24-192]"), flac24(13)
AT_48 = flac24(14, "[24-48]")


def _group(*torrents: dict[str, Any]) -> dict[str, Any]:
    return {"group": {"id": 7, "year": 2020}, "torrents": list(torrents)}


@pytest.mark.parametrize("rules", [RED, OPS], ids=["RED", "OPS"])
@pytest.mark.parametrize(
    ("rate", "held", "holding"),
    [
        (192000, AT_96, False),
        (192000, AT_192, True),
        (176400, AT_192, True),
        (192000, UNKNOWN, True),
        (96000, AT_192, False),
        (96000, AT_96, True),
        (96000, AT_48, True),
        (48000, AT_96, True),
        (96000, UNKNOWN, True),
        # Rates no place names, and a rate we do not know: as before.
        (352800, AT_96, True),
        (None, AT_96, True),
    ],
)
def test_a_24bit_flac_is_held_by_one_of_its_place_or_of_an_unknown_one(rules, rate, held, holding) -> None:
    release = {**OURS, "sample_rate": rate}

    assert bool(held_in_group(_group(held), release, rules)) is holding
    assert bool(edition_holdings(_group(held), release, {}, rules=rules).source.torrents) is holding


@pytest.mark.parametrize("rate", [96000, 192000])
@pytest.mark.parametrize("held", [AT_96, AT_192, UNKNOWN])
def test_without_the_two_places_any_24bit_flac_is_the_same_format(rate: int, held: dict[str, Any]) -> None:
    release = {**OURS, "sample_rate": rate}

    for rules in (NOT_SPLIT, None):
        assert held_in_group(_group(held), release, rules) == [held]


def test_a_16bit_flac_is_held_whatever_its_rate() -> None:
    held = {**flac24(15, "[24-96]"), "encoding": "Lossless"}
    release = {**OURS, "encoding": "Lossless", "sample_rate": 48000}

    assert held_in_group(_group(held), release, RED) == [held]


@pytest.mark.parametrize(
    ("beside", "held"),
    [((), False), ((AT_192,), False), ((AT_96,), True), ((AT_48,), True), ((UNKNOWN,), True), ((AT_192, AT_96), True)],
)
def test_the_24_96_made_of_a_24_192_is_held_by_the_lower_place_alone(beside, held: bool) -> None:
    ours = flac24(20)  # Just uploaded: the source, whatever the group says of it
    release = {**OURS, "sample_rate": 192000}

    holdings = edition_holdings(_group(ours, *beside), release, TO_24_96, source={"id": 20}, rules=RED)

    assert bool(holdings.held_conversions) is held


@pytest.mark.parametrize(
    ("source", "ours", "held"),
    [
        (AT_96, False, True),
        (UNKNOWN, False, True),
        (AT_192, False, False),
        # Our own rip: what its text says or leaves out changes nothing.
        (UNKNOWN, True, False),
    ],
)
def test_a_source_that_is_not_our_rip_can_hold_the_24bit_conversion(source, ours: bool, held: bool) -> None:
    release = {**OURS, "sample_rate": 192000}

    holdings = edition_holdings(_group(source), release, TO_24_96, source=source, rules=RED, source_is_ours=ours)
    assert bool(holdings.held_conversions) is held

    # Without the two places, the source is never a conversion's holder, as before.
    before = edition_holdings(_group(source), release, TO_24_96, source=source, rules=NOT_SPLIT, source_is_ours=ours)
    assert not before.held_conversions


def test_a_holding_says_the_rate_it_was_read_at_or_why_it_is_not_known() -> None:
    release = {**OURS, "sample_rate": 96000}

    known = edition_holdings(_group(AT_96), release, {}, rules=RED).source
    assert not known.unsure
    assert known.reason == "this edition has 2020 / Label / CAT1 / WEB / FLAC / 24bit Lossless, at 96 kHz"
    unknown = edition_holdings(_group(UNKNOWN), release, {}, rules=RED).source
    assert unknown.unsure
    assert unknown.reason == (
        "this edition has 2020 / Label / CAT1 / WEB / FLAC / 24bit Lossless, which counts as the same format: neither "
        "its description nor its folder name gives its sample rate"
    )
    # Held by a known one as well: sure.
    assert not edition_holdings(_group(UNKNOWN, AT_96), release, {}, rules=RED).source.unsure
    # Nothing to tell: as before.
    assert edition_holdings(_group(AT_96), release, {}).source.reason == (
        "this edition has 2020 / Label / CAT1 / WEB / FLAC / 24bit Lossless"
    )


def test_a_better_rate_in_the_same_place_is_held_and_said_to_be_better() -> None:
    held = edition_holdings(_group(AT_48), {**OURS, "sample_rate": 96000}, {}, rules=RED).source

    assert held.torrents
    assert "at 48 kHz (yours could replace it if the store sells it so; salmon doesn't do that)" in held.reason
