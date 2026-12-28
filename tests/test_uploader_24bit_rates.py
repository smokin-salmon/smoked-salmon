"""What an edition holds, told apart by sample rate on RED and OPS (#1300): `salmon up` against the fake tracker."""

from collections import Counter
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers.uploader_24bit import answering, flac24, tracks, up_24bit
from helpers.uploader_dry_run import GROUP_ID, RENAMED, album_file_list
from helpers.user_scripts import Script, configure
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_only_missing import TwoSites, _requests, _uploads

import salmon.uploader
from salmon import interaction
from salmon.errors import RequestFailedError
from salmon.trackers.red import RedApi
from salmon.uploader import dupe_checker, tracker_run
from salmon.uploader.rate_places import at_rate
from salmon.uploader.record import recording
from salmon.uploader.same_rip import source_flac_to_cite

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


CAT2_AT_96 = {**AT_96, "remasterCatalogueNumber": "CAT2"}


@pytest.mark.parametrize("picked", [AT_192, UNKNOWN], ids=["known picked", "unknown picked"])
@pytest.mark.parametrize("beside", [(), (CAT2_AT_96,)], ids=["alone", "beside another edition's 24-96"])
@pytest.mark.parametrize(("answer", "made"), [("1", []), ("2", [HI_RES])], ids=["at 96", "at 192"])
def test_an_unknown_rate_beside_a_held_24_192_is_asked_for_the_24_96(
    monkeypatch, tmp_path, picked: dict[str, Any], beside: tuple[dict[str, Any], ...], answer: str, made: list[str]
) -> None:
    # The 24/192 settles that ours is held, not whether its 24/96 is: that one goes into the edition of the FLAC picked,
    # which may itself be the 24/96. What another edition holds settles nothing.
    held = (AT_192, UNKNOWN, *beside)
    pick = held.index(picked) + 1
    run = _only_missing(monkeypatch, tmp_path, *held, answers=f"{pick}\n{answer}\n")

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert output.count(ASKED) == 1
    assert _uploads(run.tracker, "RED") == [*made, *THE_REST]


def test_a_flac_picked_and_then_said_to_be_at_another_rate_is_not_cited(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, AT_192, UNKNOWN, answers="2\n1\n")

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert output.count(ASKED) == 1
    assert "Are your files the same rip as that torrent?" not in output
    assert "Your FLAC is not at the sample rate of http://" in output


def test_yyy_counts_an_unknown_rate_as_held_and_says_why(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, UNKNOWN, yes_all=True)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert ASKED not in output
    assert _uploads(run.tracker, "RED") == THE_REST
    assert "counts as the same format: neither its description nor its folder name gives its sample rate" in output


@pytest.mark.parametrize(
    ("description", "folder", "reason"),
    [
        # Its own rate only as "96k", after its capture's with a depth.
        (
            "Lineage: Rega P3 > RME ADI-2 @ 24/192 > Audition > 96k FLAC",
            "",
            "it names several sample rates (96 and 192 kHz)",
        ),
        # A folder that kept the name of what it was made from.
        ("Downsampled with SoX", "[24-192]", "192 kHz may be the sample rate of what it was made from"),
        ("No EQ and downsampled with SoX", "[24-192]", "192 kHz may be the sample rate of what it was made from"),
        ("SRC: iZotope RX", "[24-192]", "192 kHz may be the sample rate of what it was made from"),
        ("Converted from my 24/192 rip", "[24-192]", "192 kHz may be the sample rate of what it was made from"),
        ("Vinyl rip, 24/192 to 96", "", "it names several sample rates (96 and 192 kHz)"),
    ],
    ids=["96k", "downsampled", "no EQ and downsampled", "SRC", "converted from", "192 to 96"],
)
def test_yyy_never_sends_a_second_24_96_beside_one_that_may_be(
    monkeypatch, tmp_path, description: str, folder: str, reason: str
) -> None:
    held = flac24(11, folder, description=description)
    run = _only_missing(monkeypatch, tmp_path, held, rate=96000, yes_all=True)

    assert run.result.exit_code == 0, run.result.output
    assert _uploads(run.tracker, "RED") == THE_REST
    assert reason in run.result.output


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


@pytest.mark.parametrize(
    ("held", "answers", "goes_up"),
    [(AT_96, "", True), (UNKNOWN, "1\n", True), (UNKNOWN, "2\n", False), (AT_192, "", False)],
)
def test_the_users_script_runs_on_the_album_when_it_goes_up(monkeypatch, tmp_path, held, answers, goes_up) -> None:
    script = Script(tmp_path / "mine.py")
    configure(monkeypatch, pre_torrent=script.command)

    run = _only_missing(monkeypatch, tmp_path, held, answers=answers)

    assert run.result.exit_code == 0, run.result.output
    # Whether the album goes up is known before its script would run: the question comes first.
    assert (RENAMED in script.folders) is goes_up
    assert ("Not uploading WEB / FLAC / 24bit Lossless to RED" not in run.result.output) is goes_up


# A torrent with the user's own files


@pytest.mark.parametrize("says", ["", "[24-96]"], ids=["no rate named", "another rate named"])
@pytest.mark.parametrize("trackers", [("RED",), ("RED", "OPS")], ids=["first", "later"])
def test_a_torrent_of_our_very_files_holds_the_album_and_not_its_24_96(
    monkeypatch, tmp_path, says: str, trackers: tuple[str, ...]
) -> None:
    ours = flac24(13, says, fileList=album_file_list())
    # Nothing on RED when OPS is the one looked at. No question: -yyy or not, the files are the answer.
    tracker = TwoSites({trackers[-1]: [ours]})
    run = up_24bit(monkeypatch, tmp_path, tracker, trackers=trackers, yes_all=False, input="1\n" + "\n" * 30)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert ASKED not in output
    assert "Not uploading WEB / FLAC / 24bit Lossless to " + trackers[-1] in output
    assert _uploads(run.tracker, trackers[-1]) == [HI_RES, *THE_REST]


def test_telling_the_rates_apart_sends_no_other_request(monkeypatch, tmp_path) -> None:
    """The reads before the first upload are those of a group whose rate changes nothing."""

    def reads(name: str, held: dict[str, Any], answers: str = "") -> Counter[tuple[str, str, str]]:
        (tmp_path / name).mkdir()
        run = _only_missing(monkeypatch, tmp_path / name, held, answers=answers)
        assert run.result.exit_code == 0, run.result.output
        requests = _requests(run.tracker)
        return Counter({request: count for request, count in requests.items() if request[1] == "GET"})

    same_place = reads("same", AT_192)
    asked = reads("asked", UNKNOWN, "2\n")
    assert asked == same_place
    # Another place: the album goes up, which reads what any album's upload reads.
    other_place = reads("other", AT_96)
    answered = reads("answered", UNKNOWN, "1\n")
    assert answered == other_place
    with monkeypatch.context() as without:
        without.setattr(RedApi, "TAG_RULES", replace(RedApi.TAG_RULES, splits_24bit_by_rate=False))
        before = reads("before", AT_192)
    assert before == same_place


# The FLAC transcodes are made from


def test_transcodes_only_takes_the_flac_at_our_rate_without_asking_which(monkeypatch, tmp_path) -> None:
    run = _transcodes_only(monkeypatch, tmp_path, AT_96, AT_192, yes_all=True)

    assert run.result.exit_code == 0, run.result.output
    assert "Which one are these transcodes made from?" not in run.result.output
    assert "Not picking the FLAC" not in run.result.output
    assert _uploads(run.tracker, "RED") == THE_REST


@pytest.mark.parametrize("yes_all", [True, False])
def test_transcodes_only_asks_which_flac_when_each_is_another_edition(monkeypatch, tmp_path, yes_all) -> None:
    # The transcodes are filed in the edition of the one picked, which their rates don't tell.
    run = _transcodes_only(monkeypatch, tmp_path, CAT2_AT_96, AT_192, yes_all=yes_all, input="\n\n\na\n")

    output = run.result.output
    assert ("Not picking the FLAC" if yes_all else "Which one are these transcodes made from? [1-2]") in output
    assert _uploads(run.tracker, "RED") == []


def test_a_rate_still_rules_out_a_flac_within_its_edition(monkeypatch, tmp_path) -> None:
    held = [AT_96, AT_192, flac24(14, "[24-192]", remasterCatalogueNumber="CAT2")]
    run = _transcodes_only(monkeypatch, tmp_path, *held, yes_all=False, input="\n\n\na\n")

    output = run.result.output
    assert "Which one are these transcodes made from? [1-2]" in output
    choices = [line for line in output.splitlines() if ">> 2020" in line]
    assert [line.rpartition("=")[2] for line in choices] == ["12", "14"]


def test_a_torrent_of_our_very_files_settles_the_edition_too(monkeypatch, tmp_path) -> None:
    ours = flac24(11, "[24-192]", fileList=album_file_list())
    run = _transcodes_only(monkeypatch, tmp_path, ours, CAT2_AT_96, yes_all=True)

    assert run.result.exit_code == 0, run.result.output
    assert "Not picking the FLAC" not in run.result.output
    assert "torrentid=11" in run.result.output.split("Not uploading the FLAC: transcoding from")[1].splitlines()[0]


@pytest.mark.parametrize("only_missing", [True, False])
def test_the_one_flac_at_our_rate_may_be_another_edition_when_ours_has_no_year(monkeypatch, only_missing) -> None:
    # The rates leave one FLAC of the two, but our release prints no year: whether it is our edition is asked.
    monkeypatch.setattr(salmon.uploader.cfg.upload, "yes_all", True)
    group = {"group": {"id": GROUP_ID, "year": 2020}, "torrents": [AT_96, AT_192]}
    release: Any = SimpleNamespace(
        metadata={"source": "WEB", "format": "FLAC", "encoding": "24bit Lossless", "year": None},
        track_data=tracks(192000),
        files_at_our_rate=None,
    )
    site: Any = SimpleNamespace(
        base_url="https://tracker.test", site_string="RED", site_code="RED", TAG_RULES=RedApi.TAG_RULES
    )
    if only_missing:
        run: Any = SimpleNamespace(failed_trackers=[])
        turn = anyio.run(tracker_run._only_missing, release, site, run, group)
        assert turn is tracker_run.Turn.SKIPPED
        assert run.failed_trackers == ["RED"]
    else:
        ours = at_rate(release.metadata, release.track_data)
        to_cite = partial(source_flac_to_cite, rules=RedApi.TAG_RULES)
        cited = anyio.run(to_cite, group, ours, None, site.base_url)
        assert cited is None


def test_a_flac_at_another_rate_is_never_called_the_same_rip(monkeypatch, tmp_path) -> None:
    run = _transcodes_only(monkeypatch, tmp_path, AT_96, yes_all=False, input="\n" * 20)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert "Are your files the same rip as that torrent?" not in output
    assert "Your FLAC is not at the sample rate of http://" in output
    assert "transcoding from your own FLAC" in output


def test_transcodes_only_cites_a_torrent_of_our_very_files_whatever_rate_it_names(monkeypatch, tmp_path) -> None:
    ours = flac24(11, "[24-96]", fileList=album_file_list())
    run = _transcodes_only(monkeypatch, tmp_path, ours)

    assert run.result.exit_code == 0, run.result.output
    assert "transcoding from http://" in run.result.output
    # It is our 24/192: the 24/96 is missing.
    assert _uploads(run.tracker, "RED") == [HI_RES, *THE_REST]


def test_a_torrent_of_our_very_files_stays_in_the_choice_beside_an_unknown_one(monkeypatch, tmp_path) -> None:
    ours = flac24(11, "[24-96]", fileList=album_file_list())
    # The group's, the rename's and the review's defaults, then the first FLAC of the two.
    run = _transcodes_only(monkeypatch, tmp_path, ours, UNKNOWN, yes_all=False, input="\n\n\n1\n" + "\n" * 20)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert "Which one are these transcodes made from?" in output
    assert "torrentid=11" in output.split("Not uploading the FLAC: transcoding from")[1].splitlines()[0]


# The group question's lines


def test_a_later_trackers_group_question_knows_our_rate(monkeypatch, tmp_path) -> None:
    tracker = TwoSites({"OPS": [UNKNOWN]})
    run = up_24bit(monkeypatch, tmp_path, tracker, trackers=("RED", "OPS"), input="\n" * 30)

    assert run.result.exit_code == 0, run.result.output
    assert "counts as the same format: the search result does not give its sample rate" in run.result.output


def test_the_group_question_says_what_it_knows_of_each_24bit_flac(monkeypatch, tmp_path) -> None:
    run = _only_missing(monkeypatch, tmp_path, AT_96)

    output = run.result.output
    # The search gives no rate, so the question before the group is read can only say so.
    assert "DUPE RISK: this edition already has 2020 / " in output
    assert "counts as the same format: the search result does not give its sample rate" in output


@pytest.mark.parametrize("given", [True, False], ids=["--group-id", "typed at the search"])
def test_a_full_group_with_our_very_files_is_a_dupe_whatever_rate_it_names(monkeypatch, tmp_path, given) -> None:
    tracker = TwoSites({"RED": [flac24(11, "[24-96]", fileList=album_file_list())]})
    tracker._found = False
    args = ("-g", str(GROUP_ID)) if given else ()
    typed = "" if given else f"{GROUP_ID}\n"
    run = up_24bit(monkeypatch, tmp_path, tracker, *args, trackers=("RED",), yes_all=False, input=typed + "\n" * 20)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert "DUPE RISK: this edition already has 2020" in output
    assert "Not a dupe" not in output


# The search row gives only the edition title: "24-96", so ours is said to go beside it. The group has more to say.
MORE_THAN_ITS_ROW = pytest.mark.parametrize(
    "held",
    [
        flac24(11, "[24-96]", remasterTitle="24-96", fileList=album_file_list()),
        flac24(11, "[24-192]", remasterTitle="24-96"),
    ],
    ids=["our very files", "a folder that disagrees"],
)


@MORE_THAN_ITS_ROW
def test_what_the_search_row_could_not_tell_is_named_after_the_review(monkeypatch, tmp_path, held) -> None:
    tracker = TwoSites({"RED": [held]})
    run = up_24bit(monkeypatch, tmp_path, tracker, trackers=("RED",), yes_all=False, input="1\n" + "\n" * 20)

    output = run.result.output
    assert run.result.exit_code == 0, output
    before, asked_again, after = output.partition("The reviewed edition is already in group")
    assert "Not a dupe: this edition's" in before
    assert asked_again
    assert "DUPE RISK: this edition already has 2020" in after


@MORE_THAN_ITS_ROW
@pytest.mark.parametrize(
    ("yes_all", "answer", "questions"),
    [(True, False, 0), (False, False, 1), (False, True, 1)],
    ids=["-yyy", "no", "yes"],
)
def test_what_the_search_row_could_not_tell_is_asked_on_a_later_tracker(
    monkeypatch, tmp_path, held, yes_all: bool, answer: bool, questions: int
) -> None:
    asked = answering(monkeypatch, "Upload to this group anyway?", answer)
    tracker = TwoSites({"OPS": [held]})
    with recording() as record:
        run = up_24bit(monkeypatch, tmp_path, tracker, trackers=("RED", "OPS"), yes_all=yes_all, input="\n" * 30)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert ("Skipping upload to OPS." in output) is not answer
    # A no is the user's choice, as a skip at the group question; -yyy's is not.
    assert record.complete is not yes_all
    no_dupe, _, dupe = output.partition("DUPE RISK: this edition already has 2020")
    assert "Not a dupe: this edition's" in no_dupe
    assert dupe
    assert len(asked) == questions
    assert _uploads(run.tracker, "RED")[0] == HI_RES
    assert _uploads(run.tracker, "OPS")[:1] == ([HI_RES] if answer else [])
    # Its editions are read once before the album goes up, as any group's, and what it holds once after.
    assert _requests(run.tracker)[("OPS", "GET", "torrentgroup")] == (2 if answer else 1)


@MORE_THAN_ITS_ROW
def test_a_group_its_question_read_in_full_is_not_asked_about_again(monkeypatch, tmp_path, held) -> None:
    tracker = TwoSites({"RED": [held]})
    # The search finds nothing: the group is typed, and its question asked from the group itself.
    tracker._found = False
    run = up_24bit(
        monkeypatch, tmp_path, tracker, trackers=("RED",), yes_all=False, input=f"{GROUP_ID}\ny\n" + "\n" * 20
    )

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert output.count("DUPE RISK: this edition already has 2020") == 1
    assert _uploads(run.tracker, "RED")[0] == HI_RES


@pytest.mark.parametrize(
    ("title", "picked", "reviewed", "only_missing", "stops"),
    [
        ("24-96", "", "", False, True),
        ("24-96", "", "", True, False),
        ("", "", "", False, False),
        # The review moved ours out of the torrent's edition, or into it.
        ("24-96", "", "Deluxe Edition", False, False),
        ("24-96", "Deluxe Edition", "", False, True),
    ],
    ids=["beside ours", "only the missing formats", "named already", "reviewed out of it", "reviewed into it"],
)
def test_a_group_that_cannot_be_read_again_leaves_only_what_its_question_named(
    monkeypatch, title, picked, reviewed, only_missing, stops
) -> None:
    """What the row's title alone put beside ours is not known to be, when the group can't be read after the review."""
    row = {key: value for key, value in flac24(11, remasterTitle=title).items() if key != "fileList"}
    for field in ("description", "filePath"):
        del row[field]
    result = {"groupId": GROUP_ID, "groupName": "Album", "artist": "Artist", "groupYear": 2020, "torrents": [row]}
    ours = at_rate({"source": "WEB", "format": "FLAC", "encoding": "24bit Lossless", "year": 2020}, tracks(192000))

    async def torrentgroup(_group_id: Any) -> dict[str, Any]:
        raise RequestFailedError("down")

    async def prompt(_text: str, **_kwargs: Any) -> str:
        return "y"

    monkeypatch.setattr(interaction, "prompt", prompt)
    site: Any = SimpleNamespace(
        base_url="https://tracker.test", site_string="RED", site_code="RED", torrentgroup=torrentgroup
    )
    site.TAG_RULES = RedApi.TAG_RULES

    async def pick_then_recheck() -> tuple[int | None, dict[str, Any] | None]:
        weighed = {**ours, "edition_title": picked}
        await dupe_checker._confirm_group_id(site, GROUP_ID, [result], release=weighed)
        release = {**ours, "edition_title": reviewed}
        return await dupe_checker.recheck_edition(site, GROUP_ID, release, weighed, only_missing=only_missing)

    if stops:
        with pytest.raises(RequestFailedError):
            anyio.run(pick_then_recheck)
    else:
        outcome = anyio.run(pick_then_recheck)
        assert outcome == (GROUP_ID, {})


@pytest.mark.parametrize(
    ("trackers", "found"),
    [(("RED",), False), (("RED",), True), (("RED", "OPS"), True)],
    ids=["group typed", "only what is missing", "only what is missing, later"],
)
def test_a_torrent_of_the_files_a_script_then_resampled_is_not_at_our_rate(
    monkeypatch, tmp_path, trackers: tuple[str, ...], found: bool
) -> None:
    # Ours is the 24/96 that pre_upload made of the 24/192 the edition holds.
    script = Script(
        tmp_path / "resample.py", "for flac in folder.rglob('*.flac'): flac.write_bytes(flac.read_bytes() + b'96')"
    )
    configure(monkeypatch, pre_upload=script.command)
    tracker = TwoSites({trackers[-1]: [flac24(12, "[24-192]", fileList=album_file_list())]})
    tracker._found = found
    picked = "1" if found else str(GROUP_ID)
    run = up_24bit(
        monkeypatch, tmp_path, tracker, trackers=trackers, rate=96000, yes_all=False, input=picked + "\n" * 30
    )

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert len(script.runs) == 1
    assert found or "DUPE RISK: this edition already has 2020" not in output  # A search row can't tell
    assert _uploads(run.tracker, trackers[-1]) == [HI_RES, *THE_REST]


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
