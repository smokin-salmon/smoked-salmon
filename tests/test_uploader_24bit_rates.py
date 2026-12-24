"""What an edition holds, told apart by sample rate on RED and OPS (#1300): `salmon up` against the fake tracker."""

from collections import Counter
from dataclasses import replace
from typing import Any

import pytest
from helpers.uploader_24bit import flac24, up_24bit
from helpers.uploader_dry_run import GROUP_ID
from helpers.user_scripts import Script, configure
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_only_missing import TwoSites, _requests, _uploads

from salmon.trackers.red import RedApi

pytestmark = pytest.mark.usefixtures("image_uploads")

HI_RES = "FLAC 24bit Lossless"
THE_REST = ["FLAC Lossless", "MP3 320", "MP3 V0 (VBR)"]


def _transcodes_only(monkeypatch, tmp_path, *held: dict[str, Any], **kwargs: Any):
    tracker = TwoSites({"RED": list(held)})
    args = ("--skip-flac-upload", "-g", str(GROUP_ID))
    return up_24bit(monkeypatch, tmp_path, tracker, *args, trackers=("RED",), **kwargs)


# Transcodes only


def test_transcodes_only_never_makes_the_24_96_the_edition_holds(monkeypatch, tmp_path) -> None:
    # Ours is 24/192 and the edition holds only a 24/96, which was taken for our source: a source never counts as
    # held, so -yyy made a second 24/96.
    run = _transcodes_only(monkeypatch, tmp_path, flac24(11, "[24-96]"))

    assert run.result.exit_code == 0, run.result.output
    assert _uploads(run.tracker, "RED") == THE_REST
    assert "DUPE RISK: this edition already has 24bit 96.0 kHz" in run.result.output


# Only what is missing, and the group question


ASKED = "Which is it?"
AT_96, AT_192, UNKNOWN = flac24(11, "[24-96]"), flac24(12, "[24-192]"), flac24(13)
MP3S = ["MP3 320", "MP3 V0 (VBR)"]


def _only_missing(monkeypatch, tmp_path, *held: dict[str, Any], answers: str = "\n", rate: int = 192000, **kwargs: Any):
    """RED alone: the group the search finds, its question's default (`m`), the rename's and the review's, `answers`."""
    tracker = TwoSites({"RED": list(held)})
    kwargs = {"trackers": ("RED",), "yes_all": False, **kwargs}
    return up_24bit(monkeypatch, tmp_path, tracker, rate=rate, input=f"1\n\n\n\n{answers}" + "\n" * 20, **kwargs)


def test_a_24_192_goes_up_beside_a_24_96_and_no_second_24_96_is_made(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, AT_96)

    assert run.result.exit_code == 0, run.result.output
    assert _uploads(run.tracker, "RED") == [HI_RES, *THE_REST]
    assert ASKED not in run.result.output
    assert "Not uploading 24bit 96.0 kHz to RED: this edition has 2020 / Label / CAT1 / WEB / FLAC / 24bit" in (
        run.result.output
    )


def test_a_24_96_goes_up_beside_a_24_192(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, AT_192, rate=96000)

    assert run.result.exit_code == 0, run.result.output
    assert _uploads(run.tracker, "RED") == [HI_RES, *THE_REST]
    assert ASKED not in run.result.output


def test_the_24_96_a_held_24_192_leaves_missing_goes_up_alone(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, AT_192)

    assert run.result.exit_code == 0, run.result.output
    # The one 24-bit FLAC sent is the 24/96: the album itself is held.
    assert _uploads(run.tracker, "RED") == [HI_RES, *THE_REST]
    assert "Not uploading WEB / FLAC / 24bit Lossless to RED" in run.result.output
    assert "24bit 96.0 kHz" in run.result.output


@pytest.mark.parametrize(
    ("answer", "uploads", "album_sent"),
    [
        ("1", [HI_RES, *THE_REST], True),  # Held at 96: ours goes up, and no 24/96 is made of it
        ("2", [HI_RES, *THE_REST], False),  # Held at 192: ours stays, and its 24/96 goes up
        ("u", THE_REST, False),  # Not known: neither
    ],
)
def test_an_unknown_rate_is_asked_once_and_decides_both_24bit_flacs(
    monkeypatch, tmp_path, answer: str, uploads: list[str], album_sent: bool
) -> None:
    run = _only_missing(monkeypatch, tmp_path, UNKNOWN, answers=f"{answer}\n")

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert output.count(ASKED) == 1
    assert _uploads(run.tracker, "RED") == uploads
    assert ("Not uploading WEB / FLAC / 24bit Lossless to RED" not in output) is album_sent


def test_yyy_counts_an_unknown_rate_as_held_and_says_why(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, UNKNOWN, yes_all=True)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert ASKED not in output
    assert _uploads(run.tracker, "RED") == THE_REST
    assert "counts as the same format: neither its description nor its folder name gives its sample rate" in output


def test_a_later_tracker_asks_about_its_own_torrent(monkeypatch, tmp_path) -> None:
    tracker = TwoSites({"RED": [AT_96], "OPS": [UNKNOWN]})
    # Each tracker: the group found, `m`; then the conversions' two questions for RED.
    run = up_24bit(
        monkeypatch,
        tmp_path,
        tracker,
        "--conversions",
        "24bit,320",
        trackers=("RED", "OPS"),
        yes_all=False,
        input="1\n\n\n\n1\n\n1\n" + "\n" * 20,
    )

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert output.count(ASKED) == 1
    assert "edition on OPS" in output
    assert _uploads(run.tracker, "RED") == [HI_RES, "MP3 320"]
    assert _uploads(run.tracker, "OPS") == [HI_RES, "MP3 320"]


def test_everything_held_is_said_only_when_every_rate_is_known(monkeypatch, tmp_path) -> None:
    mp3 = {**flac24(14), "format": "MP3", "encoding": "320"}
    said = "RED has every format of this upload: skipping it."
    args = ("--conversions", "24bit,320")

    (tmp_path / "known").mkdir()
    known = up_24bit(monkeypatch, tmp_path / "known", TwoSites({"RED": [AT_96, AT_192, mp3]}), *args, trackers=("RED",))
    assert _uploads(known.tracker, "RED") == []
    assert said in known.result.output

    (tmp_path / "unknown").mkdir()
    unknown = up_24bit(monkeypatch, tmp_path / "unknown", TwoSites({"RED": [UNKNOWN, mp3]}), *args, trackers=("RED",))
    assert _uploads(unknown.tracker, "RED") == []
    assert said not in unknown.result.output
    assert "RED may already have every format of this upload" in unknown.result.output


def test_the_users_script_runs_for_an_album_the_answer_lets_up(monkeypatch, tmp_path) -> None:
    script = Script(tmp_path / "mine.py")
    configure(monkeypatch, pre_torrent=script.command)

    run = _only_missing(monkeypatch, tmp_path, UNKNOWN, answers="1\n")

    assert run.result.exit_code == 0, run.result.output
    assert _uploads(run.tracker, "RED")[0] == HI_RES
    # On the album's own folder first, before anything is asked or sent for its upload.
    assert script.folders and "[24-" not in script.folders[0]


def test_telling_the_rates_apart_sends_no_other_request(monkeypatch, tmp_path) -> None:
    """The reads before the first upload are those of a group whose rate changes nothing."""

    def reads(name: str, held: dict[str, Any], answers: str = "") -> Counter[tuple[str, str, str]]:
        (tmp_path / name).mkdir()
        run = _only_missing(monkeypatch, tmp_path / name, held, answers=answers)
        assert run.result.exit_code == 0, run.result.output
        requests = _requests(run.tracker)
        return Counter({request: count for request, count in requests.items() if request[1] == "GET"})

    same_place = reads("same", AT_192)
    assert reads("asked", UNKNOWN, "2\n") == same_place
    # Another place: the album goes up, which reads what any album's upload reads.
    other_place = reads("other", AT_96)
    assert reads("answered", UNKNOWN, "1\n") == other_place
    with monkeypatch.context() as without:
        without.setattr(RedApi, "TAG_RULES", replace(RedApi.TAG_RULES, splits_24bit_by_rate=False))
        assert reads("before", AT_192) == same_place


# The FLAC transcodes are made from


def test_transcodes_only_takes_the_flac_at_our_rate_without_asking_which(monkeypatch, tmp_path) -> None:
    run = _transcodes_only(monkeypatch, tmp_path, AT_96, AT_192, yes_all=True)

    assert run.result.exit_code == 0, run.result.output
    assert "Which one are these transcodes made from?" not in run.result.output
    assert "Not picking the FLAC" not in run.result.output
    assert _uploads(run.tracker, "RED") == THE_REST


def test_a_flac_at_another_rate_is_never_called_the_same_rip(monkeypatch, tmp_path) -> None:
    run = _transcodes_only(monkeypatch, tmp_path, AT_96, yes_all=False, input="\n" * 20)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert "Are your files the same rip as that torrent?" not in output
    assert "Your FLAC is not at the sample rate of http://" in output
    assert "transcoding from your own FLAC" in output


# The group question's lines


def test_the_group_question_says_what_it_knows_of_each_24bit_flac(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, AT_96)

    output = run.result.output
    # The search gives no rate, so the question before the group is read can only say so.
    assert "DUPE RISK: this edition already has 2020 / " in output
    assert "counts as the same format: the search result does not give its sample rate" in output


def test_a_full_group_names_the_flac_at_another_rate_as_no_dupe(monkeypatch, tmp_path) -> None:
    tracker = TwoSites({"RED": [AT_96]})
    # A group id typed at the search: its question is asked from the group itself.
    tracker._found = False
    run = up_24bit(monkeypatch, tmp_path, tracker, trackers=("RED",), yes_all=False, input=f"{GROUP_ID}\n" + "\n" * 20)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert "DUPE RISK: this edition already has 2020" not in output
    assert "Not a dupe: this edition's 2020 / Label / CAT1 / WEB / FLAC / 24bit Lossless is at 96 kHz" in output
    assert _uploads(run.tracker, "RED") == [HI_RES, *THE_REST]
