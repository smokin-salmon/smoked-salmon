"""The conversions offered a release whose files differ in sample rate: by tier for a WEB release (#1282)."""

from pathlib import Path
from typing import Any

import anyio
import pytest

from salmon.converter.tiers import TierPlan, tier_plan
from salmon.cross_upload import CrossUploadOptions, CrossUploadRefused, Release, _conversion_tasks
from salmon.trackers.dic import DICApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader.conversion_choice import _conversion_verdicts, choose_conversions, get_downconversion_options

WEB = {"format": "FLAC", "encoding": "24bit Lossless", "source": "WEB"}
REFUSED = "the tracker takes no conversion whose files differ in bit depth or sample rate."


def _tracks(*formats: tuple[int, int]) -> dict[str, dict[str, Any]]:
    return {
        f"{number:02d}.flac": {"precision": bits, "sample rate": rate, "channels": 2, "duration": 60}
        for number, (bits, rate) in enumerate(formats, 1)
    }


def _names(options: list[dict[str, Any]]) -> list[str]:
    return [option["name"] for option in options]


def test_a_web_release_at_96_and_44_1_khz_gets_its_16bit_conversion(capsys) -> None:
    options = get_downconversion_options(WEB, _tracks((24, 96000), (24, 44100)))

    assert _names(options) == ["16bit 44.1 kHz", "MP3 320", "MP3 V0"]
    sixteen = options[0]
    assert (sixteen["target_bitdepth"], sixteen["target_sample_rate"]) == (16, 44100)
    assert isinstance(sixteen["plan"], TierPlan)
    assert sixteen["plan"].file_targets() == {"01.flac": 44100, "02.flac": 44100}
    out = capsys.readouterr().out
    assert "different sample rates" not in out
    assert "No 24bit conversion" not in out


def test_a_web_release_refused_its_16bit_conversion_says_why_once(capsys) -> None:
    options = get_downconversion_options(WEB, _tracks((24, 32000), (24, 96000)))

    assert _names(options) == ["MP3 320", "MP3 V0"]
    out = capsys.readouterr().out
    reason = tier_plan("16bit", _tracks((24, 32000), (24, 96000)))
    assert reason == "a 24-bit track is at 32 kHz; a 16-bit FLAC needs 44.1 kHz or more."
    assert out.count(f"No 16bit conversion: {reason}") == 1
    assert "No 24bit conversion" not in out


def test_a_quiet_ask_prints_no_refusal(capsys) -> None:
    get_downconversion_options(WEB, _tracks((24, 32000), (24, 96000)), quiet=True)

    assert capsys.readouterr().out == ""


def test_a_web_release_with_a_192_khz_track_refused_its_24bit_conversion_says_why_once(capsys) -> None:
    tracks = _tracks((16, 96000), (24, 192000))
    reason = tier_plan("24bit", tracks)
    assert isinstance(reason, str)

    get_downconversion_options(WEB, tracks, rules=RedApi.TAG_RULES)

    assert capsys.readouterr().out.count(f"No 24bit conversion: {reason}") == 1


@pytest.mark.parametrize("rules", [RedApi.TAG_RULES, OpsApi.TAG_RULES], ids=["RED", "OPS"])
def test_a_web_release_up_to_192_khz_gets_a_hybrid_24bit_conversion(rules) -> None:
    options = get_downconversion_options(WEB, _tracks((24, 88200), (24, 96000), (24, 192000)), rules=rules)

    assert _names(options) == ["24bit 96.0 kHz (hybrid)", "16bit 48.0 kHz", "MP3 320", "MP3 V0"]
    assert (options[0]["target_bitdepth"], options[0]["target_sample_rate"]) == (24, 96000)


@pytest.mark.parametrize("source", ["CD", "Vinyl", None])
def test_another_media_at_mixed_rates_still_gets_only_the_transcodes(capsys, source: str | None) -> None:
    options = get_downconversion_options({**WEB, "source": source}, _tracks((24, 96000), (24, 44100)))

    assert _names(options) == ["MP3 320", "MP3 V0"]
    message = "No lossless downconversion: the files have different sample rates (44.1, 96 kHz)."
    assert capsys.readouterr().out.count(message) == 1


# DIC's rules, and none: whether a tracker takes a hybrid conversion is not known, so it is refused.
@pytest.mark.parametrize("rules", [DICApi.TAG_RULES, None], ids=["DIC", "no-rules"])
def test_a_tracker_that_takes_no_hybrid_conversion_is_offered_the_others_and_told_why(capsys, rules) -> None:
    tracks = _tracks((24, 88200), (24, 96000), (24, 192000))

    verdicts = _conversion_verdicts(WEB, tracks, rules)
    options = get_downconversion_options(WEB, tracks, rules=rules)

    assert verdicts["24bit"] == (None, REFUSED)
    assert _names(options) == ["16bit 48.0 kHz", "MP3 320", "MP3 V0"]
    assert capsys.readouterr().out.count(f"No 24bit conversion: {REFUSED}") == 1


def test_a_hybrid_asked_for_on_such_a_tracker_says_why_it_is_not_made(capsys) -> None:
    tracks = _tracks((24, 88200), (24, 96000), (24, 192000))
    options = get_downconversion_options(WEB, tracks, quiet=True, rules=DICApi.TAG_RULES)

    chosen = anyio.run(lambda: choose_conversions(WEB, tracks, options, conversions=("24bit",), rules=DICApi.TAG_RULES))

    assert chosen == []
    assert f"  24bit: {REFUSED}" in capsys.readouterr().out


# cross-upload and same-tracker conversions: the same options, by the target's rules.


def _release(media: str, *formats: tuple[int, int]) -> Release:
    torrent = {"format": "FLAC", "encoding": "24bit Lossless", "media": media}
    return Release(
        label="1", response={"torrent": torrent, "group": {}}, path=Path(), data={}, track_data=_tracks(*formats)
    )


def test_downconvert_of_a_mixed_web_flac_plans_its_tier_conversions() -> None:
    release = _release("WEB", (24, 88200), (24, 96000), (24, 192000))
    asked = CrossUploadOptions(inputs=("1",), source="RED", target="OPS", downconvert=True)

    on_ops = _conversion_tasks(release, asked, OpsApi.TAG_RULES)
    on_dic = _conversion_tasks(release, asked, DICApi.TAG_RULES)

    assert _names(on_ops) == ["24bit 96.0 kHz (hybrid)", "16bit 48.0 kHz"]
    assert _names(on_dic) == ["16bit 48.0 kHz"]


def test_downconvert_of_a_mixed_flac_of_another_media_is_still_refused() -> None:
    release = _release("Vinyl", (24, 96000), (24, 44100))
    asked = CrossUploadOptions(inputs=("1",), source="RED", target="OPS", downconvert=True)

    with pytest.raises(CrossUploadRefused, match="--downconvert: the files have different sample rates"):
        _conversion_tasks(release, asked, OpsApi.TAG_RULES)
