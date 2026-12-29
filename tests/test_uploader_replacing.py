"""Uploading a conversion in place of a torrent flagged trumpable (#1299): the decision, the question, the reminder.

The runs go against the local fake tracker of helpers.uploader_dry_run and a fake image host, never a real one.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import asyncclick as click
import pytest
from aiohttp import web
from helpers.uploader_24bit import answering, flac24, up_24bit
from helpers.uploader_dry_run import FIRST_TORRENT_ID, GROUP_ID, _success
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_only_missing import TwoSites, _requests, _uploads

from salmon.errors import RequestFailedError, UnknownOutcomeError
from salmon.trackers.base import BaseGazelleApi, TagRules
from salmon.trackers.dic import DICApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader.description import ask_torrent_notes
from salmon.uploader.missing_formats import edition_holdings
from salmon.uploader.rate_places import UploadFormat
from salmon.uploader.record import recording
from salmon.uploader.replacing import Replacements, can_replace, filed_under, flag_reason, may_be_filed_under

pytestmark = pytest.mark.usefixtures("image_uploads")

ASKS = "Upload yours to replace it?"
FLAC_16 = "FLAC Lossless"
SOURCE = flac24(11, "[24-192]")
HELD_24_96 = flac24(13, "[24-96]")
FLAGGED_ID = 12
FLAGGED = flac24(FLAGGED_ID, encoding="Lossless", trumpable=True, reported=False, size=325_058_560)
MP3S = [flac24(14, format="MP3", encoding="320"), flac24(15, format="MP3", encoding="V0 (VBR)")]
ONLY_16 = ("--conversions", "16bit")


class Flagging(TwoSites):
    """TwoSites, whose torrent answer gives `reasons`; None: it fails."""

    def __init__(self, held: dict[str, list[dict[str, Any]]], reasons: Any = None) -> None:
        super().__init__(held)
        self._reasons = reasons

    def _usual_answer(self, request: web.Request, fields: list[tuple[str, Any]]) -> web.StreamResponse:
        if request.query.get("action") == "torrent" and self._reasons is not None:
            torrent = {"id": int(request.query["id"]), "trumpable": True, "trumpable_reasons": self._reasons}
            return _success({"group": {"id": GROUP_ID}, "torrent": torrent})
        return super()._usual_answer(request, fields)


def _run(monkeypatch, tmp_path: Path, tracker: TwoSites, *args: str, site: str = "RED", **kwargs: Any):
    """`salmon up` on a 24/192 album to one site; `--skip-flac-upload` is one of `args` for transcodes only."""
    kwargs = {"yes_all": False, "input": "\n" * 20, **kwargs}
    return up_24bit(monkeypatch, tmp_path, tracker, *args, trackers=(site,), **kwargs)


def _transcodes_only(monkeypatch, tmp_path: Path, tracker: TwoSites, *args: str, **kwargs: Any):
    return _run(monkeypatch, tmp_path, tracker, "--skip-flac-upload", "-g", str(GROUP_ID), *(args or ONLY_16), **kwargs)


def _output(run) -> str:
    return click.unstyle(run.result.output)


def _reads(run, site: str = "RED") -> int:
    """The requests for one torrent: what reads the reason it is flagged for."""
    return _requests(run.tracker)[(site, "GET", "torrent")]


def _reminder(run, fault: str = " (Bad tags)") -> list[str]:
    url = run.tracker.url
    old, new = f"{url}/torrents.php?torrentid={FLAGGED_ID}", f"{url}/torrents.php?torrentid={FIRST_TORRENT_ID}"
    return [
        "Report the torrent your 16bit 48.0 kHz replaces on RED, or yours is deleted as a dupe:",
        f"  Old torrent: {old}",
        f"  Yours: {new}",
        f"  Report page: {url}/reportsv2.php?action=report&id={FLAGGED_ID}",
        f"  To paste into the report: {old} is flagged trumpable{fault}. {new} replaces it.",
    ]


# The question, from every way a run comes to its conversions


def test_a_yes_uploads_the_conversion_and_ends_the_run_on_what_to_report(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"]))

    output = _output(run)
    assert run.result.exit_code == 0, output
    assert _uploads(run.tracker, "RED") == [FLAC_16]
    assert output.splitlines()[-5:] == _reminder(run)
    # Once when it is up, and again at the end.
    assert output.count("Report page: ") == 2
    assert len(asked) == 1
    old = f"{run.tracker.url}/torrents.php?torrentid={FLAGGED_ID}"
    assert "This edition's 16bit 48.0 kHz on RED is flagged trumpable: Bad tags\n" in output
    assert f"  2020 / Label / CAT1 / WEB / FLAC / Lossless (310 MiB): {old}\n" in output
    assert "Yours may replace it only if it does not have that fault." in output
    assert "DUPE RISK" not in output
    assert _reads(run) == 1


def test_a_no_leaves_the_conversion_out(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, False)
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"]))

    output = _output(run)
    assert len(asked) == 1
    assert _uploads(run.tracker, "RED") == []
    assert "DUPE RISK: this edition already has 16bit 48.0 kHz" in output
    assert "you chose not to replace it" in output
    assert "Report page: " not in output


def test_yyy_never_replaces_and_says_that_a_run_without_it_asks(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"]), yes_all=True)

    output = _output(run)
    assert asked == []
    assert _uploads(run.tracker, "RED") == []
    assert "flagged trumpable: a run without -yyy (upload.yes_all) asks whether yours replaces it." in output
    assert "Report page: " not in output
    assert _reads(run) == 0


def test_m_asks_before_it_says_the_edition_has_every_format(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    held = [SOURCE, HELD_24_96, FLAGGED, *MP3S]
    run = _run(monkeypatch, tmp_path, Flagging({"RED": held}, ["Bad tags"]), input="1\n" + "\n" * 20)

    output = _output(run)
    assert run.result.exit_code == 0, output
    assert len(asked) == 1
    assert _uploads(run.tracker, "RED") == [FLAC_16]
    assert "has every format" not in output
    assert "Not uploading 16bit" not in output
    assert output.splitlines()[-5:] == _reminder(run)
    assert _reads(run) == 1


@pytest.mark.parametrize("yes_all", [True, False], ids=["-yyy", "no"])
def test_m_without_a_yes_skips_the_tracker_and_says_the_torrent_is_flagged(monkeypatch, tmp_path, yes_all) -> None:
    answering(monkeypatch, ASKS, False)
    held = [SOURCE, HELD_24_96, FLAGGED, *MP3S]
    run = _run(monkeypatch, tmp_path, Flagging({"RED": held}), input="1\n" + "\n" * 20, yes_all=yes_all)

    output = _output(run)
    assert _uploads(run.tracker, "RED") == []
    assert "RED has every format of this upload: skipping it." in output
    [line] = [line for line in output.splitlines() if line.startswith("Not uploading 16bit 48.0 kHz to RED: ")]
    assert "flagged trumpable" in line


def test_a_conversion_of_our_uploaded_flac_is_asked_about(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    tracker = Flagging({"RED": [FLAGGED]}, ["Bad tags"])
    run = _run(monkeypatch, tmp_path, tracker, "-g", str(GROUP_ID), *ONLY_16)

    output = _output(run)
    assert run.result.exit_code == 0, output
    assert len(asked) == 1
    assert _uploads(run.tracker, "RED") == ["FLAC 24bit Lossless", FLAC_16]
    assert output.splitlines()[-1].endswith(f"torrentid={FIRST_TORRENT_ID + 1} replaces it.")


def test_one_the_run_does_not_make_by_default_can_be_picked_and_is_then_reminded_of(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("salmon.uploader.cfg.upload.conversions", ["320"])
    asked = answering(monkeypatch, ASKS, True)
    tracker = Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"])
    # The 16-bit FLAC, second on the list.
    run = _run(monkeypatch, tmp_path, tracker, "--skip-flac-upload", "-g", str(GROUP_ID), input="2\n" + "\n" * 20)

    output = _output(run)
    assert run.result.exit_code == 0, output
    assert asked == []
    assert _uploads(run.tracker, "RED") == [FLAC_16]
    [risk] = [line for line in output.splitlines() if line.startswith("DUPE RISK: ")]
    assert "flagged trumpable" in risk
    assert output.splitlines()[-5:] == _reminder(run, fault="")
    assert _reads(run) == 0


def _picking(monkeypatch, tmp_path: Path, *held: dict[str, Any]):
    """Transcodes only into an edition with these 24-bit FLACs, our 24/96 picked by number: it is first on the list, as
    SOURCE is on the list of the FLACs that may be the source."""
    monkeypatch.setattr("salmon.uploader.cfg.upload.conversions", ["320"])
    answering(monkeypatch, ASKS, False)
    args = ("--skip-flac-upload", "-g", str(GROUP_ID))
    return _run(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, *held]}), *args, input="1\n1\n" + "\n" * 20)


def test_a_flagged_flac_of_unknown_rate_is_reminded_of_with_that_said(monkeypatch, tmp_path) -> None:
    at_96, unknown = flac24(21, "[24-96]", trumpable=True), flac24(22, trumpable=True)
    output = _output(_picking(monkeypatch, tmp_path, at_96, unknown))

    end = output[output.index("Done uploading") :]
    first, second = end.split("Report the torrent your 24bit 96.0 kHz replaces on RED")[1:]
    assert "torrentid=21\n" in first
    assert "sample rate is not known" not in first
    assert "torrentid=22\n" in second
    assert "Its sample rate is not known: report it only if it is the same format as yours." in second


# A yes given with `m` that the rest of the turn takes back


def test_a_yes_the_lineage_rule_refuses_says_so_and_leaves_the_run_incomplete(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    source = flac24(11, "[24-192]", media="Vinyl")
    flagged = {**FLAGGED, "media": "Vinyl", "trumpable_reasons": ["Bad tags"]}
    tracker = Flagging({"OPS": [source, flagged]})
    with recording() as record:
        run = _run(
            monkeypatch,
            tmp_path,
            tracker,
            *ONLY_16,
            site="OPS",
            media="Vinyl",
            input="1\n" + "\n" * 20,
            ask_torrent_notes=ask_torrent_notes,
        )

    output = _output(run)
    assert len(asked) == 1
    assert _uploads(run.tracker, "OPS") == []
    assert "the lineage of your Vinyl rip is not given" in output
    assert "this edition already has it" not in output
    assert not record.complete


def test_a_yes_the_edition_takes_back_leaves_the_run_incomplete(monkeypatch, tmp_path) -> None:
    answers = {ASKS: True, "Use RED's edition fields?": False}
    asked: list[str] = []

    async def confirm(_self: Any, text: str, *, default: bool | None = False, **_kwargs: Any) -> bool:
        asked.extend(question for question in answers if question in text)
        return next((answer for question, answer in answers.items() if question in text), bool(default))

    monkeypatch.setattr("salmon.interaction.TerminalInteraction.confirm", confirm)
    held = [{**torrent, "remasterCatalogueNumber": "CAT-1"} for torrent in (SOURCE, HELD_24_96, FLAGGED, *MP3S)]
    with recording() as record:
        run = _run(monkeypatch, tmp_path, Flagging({"RED": held}, ["Bad tags"]), input="1\n" + "\n" * 20)

    assert asked == list(answers)
    assert _uploads(run.tracker, "RED") == []
    assert "it is filed under another edition than yours would be" in _output(run)
    assert not record.complete


# RED's reason


def test_ops_gives_the_reason_with_the_group_and_is_not_asked_for_it(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    flagged = {**FLAGGED, "trumpable_reasons": ["Bad folders"]}
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"OPS": [SOURCE, flagged]}), site="OPS")

    output = _output(run)
    assert len(asked) == 1
    assert _uploads(run.tracker, "OPS") == [FLAC_16]
    assert "This edition's 16bit 48.0 kHz on OPS is flagged trumpable: Bad folders\n" in output
    assert _reads(run, "OPS") == 0


def test_a_failed_read_of_the_reason_still_asks(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, FLAGGED]}))

    output = _output(run)
    assert run.result.exit_code == 0, output
    assert len(asked) == 1
    assert "is flagged trumpable. The reason is not known: see its page.\n" in output
    assert output.splitlines()[-5:] == _reminder(run, fault="")


def test_nothing_flagged_sends_no_request_for_a_reason(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, True)
    held = {**FLAGGED, "trumpable": False}
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, held]}, ["Bad tags"]))

    assert asked == []
    assert _uploads(run.tracker, "RED") == []
    assert "flagged trumpable" not in _output(run)
    assert _reads(run) == 0


def test_a_run_reads_at_most_four_reasons_on_a_tracker(monkeypatch) -> None:
    asked = answering(monkeypatch, ASKS, False)
    read: list[int] = []

    async def api_call(action: str, params: dict[str, Any]) -> dict[str, Any]:
        read.append(params["id"])
        return {"torrent": {"trumpable_reasons": ["Bad tags"]}}

    def site(code: str) -> Any:
        return SimpleNamespace(site_code=code, site_string=code, base_url="", TAG_RULES=RED, api_call=api_call)

    async def settle_each(replacements: Replacements) -> None:
        # A group that changes during the run: another torrent holds the format each time it is read.
        for code, ids in (("RED", range(30, 36)), ("OPS", range(40, 41))):
            for torrent_id in ids:
                group = {"group": {}, "torrents": [{**FLAGGED, "id": torrent_id}]}
                holdings = edition_holdings(group, RELEASE, {"16bit": TO_16}, rules=RED)
                await replacements.settle(site(code), holdings, {"16bit"}, filed_under(RELEASE))

    anyio.run(settle_each, Replacements())

    assert read == [30, 31, 32, 33, 40]
    assert len(asked) == 7


# What is left to report, however the run ends


def _failing_upload(monkeypatch, error: BaseException, *, first: int = 1) -> None:
    """Make the run's upload number `first`, and those after it, raise this instead of being sent."""
    real, count = BaseGazelleApi.upload, 0

    async def upload(self, *args: Any, **kwargs: Any):
        nonlocal count
        count += 1
        if count >= first:
            raise error
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(BaseGazelleApi, "upload", upload)


def test_a_replacement_that_did_not_go_up_is_not_reminded_of(monkeypatch, tmp_path) -> None:
    answering(monkeypatch, ASKS, True)
    _failing_upload(monkeypatch, RequestFailedError("refused"))
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"]))

    assert "refused" in _output(run)
    assert "Report page: " not in _output(run)


# An error that is not the tracker's refusal may come after the tracker stored the torrent.
@pytest.mark.parametrize("error", [UnknownOutcomeError("the answer was lost"), KeyError("status")], ids=repr)
def test_an_upload_of_unknown_outcome_is_to_be_checked_before_the_report(monkeypatch, tmp_path, error) -> None:
    answering(monkeypatch, ASKS, True)
    _failing_upload(monkeypatch, error)
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"]))

    output = _output(run)
    end = output.splitlines()[-4:]
    assert end[0].startswith("salmon can't tell whether your 16bit 48.0 kHz went up on RED.")
    assert f"{run.tracker.url}/torrents.php?id={GROUP_ID}" in end[0]
    assert "only if yours is there" in end[0]
    assert end[1:] == [
        f"  Old torrent: {run.tracker.url}/torrents.php?torrentid={FLAGGED_ID}",
        f"  Report page: {run.tracker.url}/reportsv2.php?action=report&id={FLAGGED_ID}",
        "  Its fault, for the report: Bad tags",
    ]


@pytest.mark.parametrize("error", [click.Abort(), RequestFailedError("refused"), RuntimeError("a bug")], ids=repr)
def test_a_run_that_stops_after_the_replacement_is_up_still_reminds(monkeypatch, tmp_path, error) -> None:
    answering(monkeypatch, ASKS, True)
    _failing_upload(monkeypatch, error, first=2)
    tracker = Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"])
    run = _transcodes_only(monkeypatch, tmp_path, tracker, "--conversions", "16bit,320")

    output = _output(run)
    assert _uploads(run.tracker, "RED") == [FLAC_16]
    assert output.count("Report page: ") == 2
    assert "\n".join(_reminder(run)) in output


def test_a_dry_run_says_what_it_would_remind_of(monkeypatch, tmp_path) -> None:
    answering(monkeypatch, ASKS, True)
    tracker = Flagging({"RED": [SOURCE, FLAGGED]}, ["Bad tags"])
    run = _transcodes_only(monkeypatch, tmp_path, tracker, *ONLY_16, "--dry-run")

    output = _output(run)
    url = run.tracker.url
    assert run.tracker.not_gets() == []
    assert (
        f"Dry run: would remind you to report {url}/torrents.php?torrentid={FLAGGED_ID} once your 16bit 48.0 kHz is up "
        f"in its place, at {url}/reportsv2.php?action=report&id={FLAGGED_ID}." in output
    )
    assert "Report page: " not in output


def test_a_torrent_already_reported_is_said_to_be(monkeypatch, tmp_path) -> None:
    asked = answering(monkeypatch, ASKS, False)
    held = {**FLAGGED, "reported": True}
    run = _transcodes_only(monkeypatch, tmp_path, Flagging({"RED": [SOURCE, held]}, ["Bad tags"]))

    assert len(asked) == 1
    assert "It is already reported: someone may be replacing it." in _output(run)


# The decision

RELEASE = {
    **{"source": "WEB", "format": "FLAC", "encoding": "24bit Lossless", "year": 2020, "edition_title": None},
    **{"label": "Label", "catno": "CAT1", "sample_rate": 192000},
}
TO_16 = UploadFormat("FLAC", "Lossless", 48000)
TO_24 = UploadFormat("FLAC", "24bit Lossless", 96000)
UNFLAGGED = {**FLAGGED, "id": 16, "trumpable": False}
OTHER_CATNO = {**FLAGGED, "remasterCatalogueNumber": "CAT2"}
ANOTHER_HOLDS_IT = "another holds it too"
RED, OPS, DIC = RedApi.TAG_RULES, OpsApi.TAG_RULES, DICApi.TAG_RULES


def _verdict(*held: dict[str, Any], rules: TagRules = RED, target: UploadFormat = TO_16):
    group = {"group": {"id": GROUP_ID, "year": 2020}, "torrents": list(held)}
    [holding] = edition_holdings(group, RELEASE, {"ours": target}, rules=rules).conversions
    return can_replace(holding, rules, filed_under(RELEASE))


@pytest.mark.parametrize(
    ("held", "rules", "replaceable", "said", "flagged"),
    [
        ([FLAGGED], RED, True, "only if it does not have that fault", [FLAGGED_ID]),
        ([FLAGGED], OPS, True, "only if it does not have that fault", [FLAGGED_ID]),
        ([{**FLAGGED, "reported": True}], RED, True, "only if it does not have that fault", [FLAGGED_ID]),
        ([FLAGGED], DIC, False, None, []),
        ([], RED, False, None, []),
        ([UNFLAGGED], RED, False, None, []),
        ([FLAGGED, UNFLAGGED], RED, False, ANOTHER_HOLDS_IT, []),
        ([FLAGGED, {**FLAGGED, "id": 17}], RED, False, ANOTHER_HOLDS_IT, [FLAGGED_ID, 17]),
        ([OTHER_CATNO], RED, False, "filed under another edition", []),
        # An original release: ours goes up as an edition of its year, beside it.
        ([{key: value for key, value in FLAGGED.items() if not key.startswith("remaster")}], RED, False, "edition", []),
    ],
    ids=["RED", "OPS", "reported", "DIC", "none", "unflagged", "one of two", "both", "edition", "original"],
)
def test_what_can_be_replaced(held, rules, replaceable: bool, said: str | None, flagged: list[int]) -> None:
    verdict = _verdict(*held, rules=rules)

    assert verdict.replaceable is replaceable
    assert verdict.said is (said is not None)
    assert said is None or said in verdict.reason
    assert [torrent["id"] for torrent in verdict.flagged] == flagged


def test_a_flagged_24bit_flac_is_replaced_only_when_its_rate_is_known() -> None:
    assert _verdict(flac24(21, "[24-96]", trumpable=True), target=TO_24).replaceable
    unknown = _verdict(flac24(21, trumpable=True), target=TO_24)
    assert not unknown.replaceable
    assert "its sample rate is not known" in unknown.reason


def test_before_the_edition_is_settled_the_one_it_may_take_counts_too() -> None:
    worded = {**FLAGGED, "remasterCatalogueNumber": "CAT-1"}
    source = {**SOURCE, "remasterCatalogueNumber": "CAT-1"}
    group = {"group": {"id": GROUP_ID}, "torrents": [source, worded]}

    assert not filed_under(RELEASE)(worded)
    assert may_be_filed_under(RELEASE, group, source)(worded)
    assert may_be_filed_under(RELEASE, group, None)(worded)
    assert may_be_filed_under(RELEASE, group, source)(FLAGGED)
    assert not may_be_filed_under(RELEASE, group, source)(OTHER_CATNO)


@pytest.mark.parametrize(
    ("given", "reason"),
    [
        (["Bad tags", "Bad folders"], "Bad tags, Bad folders"),
        ({"1": "Bad tags"}, "Bad tags"),
        ("Bad tags", "Bad tags"),
        (["Artist &amp; title\n\x1b[31m missing\u200b"], "Artist & title [31m missing"),
        (["x" * 400], "x" * 300 + "..."),
        ([None, "", "\u200b", "Bad tags"], "Bad tags"),
        *((nothing, "") for nothing in ([], "", None, True, 5)),
    ],
)
def test_a_reason_is_read_whatever_its_form(given: Any, reason: str) -> None:
    assert flag_reason({"trumpable_reasons": given}) == reason
    assert flag_reason({}) == ""
