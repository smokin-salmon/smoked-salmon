"""Uploading only transcodes of the user's own FLAC into an edition that holds none (#1300), and a rip's lineage.

The runs go against the local fake tracker of helpers.uploader_dry_run and a fake image host, never a real one.
"""

from io import BytesIO
from typing import Any

import asyncclick as click
import pytest
from helpers.uploader_24bit import flac24, up_24bit
from helpers.uploader_dry_run import GROUP_ID, _lossy_with_spectrals
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_only_missing import TwoSites, _requests, _uploads
from torf import Torrent

from salmon.tagger.review import CHOSEN_UNKNOWN_YEARS

pytestmark = pytest.mark.usefixtures("image_uploads")

HI_RES = "FLAC 24bit Lossless"
THE_REST = ["FLAC Lossless", "MP3 320", "MP3 V0 (VBR)"]
MP3S = ["MP3 320", "MP3 V0 (VBR)"]
OWN_SOURCE = "[b]Source:[/b] the uploader's own FLAC of this release\n"
NO_FLAC = "Upload transcodes of your own FLAC there? The FLAC itself is not uploaded."
SAME_RIP = "Are your files the same rip as that torrent?"
FLAC_16 = flac24(11, encoding="Lossless")
FLAC_16_VINYL = {**FLAC_16, "media": "Vinyl"}


def _confirming(monkeypatch, **answers: bool) -> list[str]:
    """Answer the yes or no questions named here, any other with its default. Returns every question asked."""
    questions = {"no_flac": NO_FLAC, "same_rip": SAME_RIP}
    asked: list[str] = []

    async def confirm(_self: Any, text: str, *, default: bool | None = False, **_kwargs: Any) -> bool:
        asked.append(click.unstyle(text))
        return next((answer for key, answer in answers.items() if questions[key] in text), bool(default))

    monkeypatch.setattr("salmon.interaction.TerminalInteraction.confirm", confirm)
    return asked


def _transcodes_only(monkeypatch, tmp_path, *held: dict[str, Any], site: str = "RED", args=(), **kwargs: Any):
    kwargs = {"yes_all": False, "input": "\n" * 20, **kwargs}
    args = ("--skip-flac-upload", "-g", str(GROUP_ID), *args)
    return up_24bit(monkeypatch, tmp_path, TwoSites({site: list(held)}), *args, trackers=(site,), **kwargs)


def _output(run) -> str:
    return click.unstyle(run.result.output)


def _forms(run) -> list[dict[str, Any]]:
    """The form of each torrent the run sent."""
    return [
        dict(sent.fields) for sent in run.tracker.sent if sent.method == "POST" and sent.query.get("action") == "upload"
    ]


def _folders(run) -> list[str]:
    """The folder of each torrent the run sent, by the files sent."""
    return [Torrent.read_stream(BytesIO(form["file_input"][1])).name or "" for form in _forms(run)]


# No FLAC of ours in the edition


def test_transcodes_of_our_own_flac_go_up_where_the_edition_holds_none(monkeypatch, tmp_path) -> None:
    asked = _confirming(monkeypatch, no_flac=True)
    run = _transcodes_only(monkeypatch, tmp_path)

    output = _output(run)
    assert run.result.exit_code == 0, output
    assert len([question for question in asked if NO_FLAC in question]) == 1
    assert (
        f"Group {GROUP_ID} on RED has no WEB FLAC 24bit Lossless in this release's edition (2020 / Label / CAT1) to "
        "transcode from." in output
    )
    assert "A wrong year, edition title or group looks the same." in output
    assert _uploads(run.tracker, "RED") == [HI_RES, *THE_REST]
    # The one 24-bit FLAC sent is the 24/96, never the album itself.
    folders = _folders(run)
    assert len(folders) == 4
    assert all(folder.endswith("]") for folder in folders), folders
    assert "[24-96000]" in folders[0]
    assert all(OWN_SOURCE in form["release_desc"] for form in _forms(run))
    assert not any("torrentid=" in form["release_desc"] for form in _forms(run))


@pytest.mark.parametrize("yes_all", [True, False], ids=["-yyy", "no"])
def test_without_a_yes_nothing_goes_up_and_no_image_either(monkeypatch, tmp_path, yes_all: bool, image_uploads) -> None:  # noqa: F811
    asked = _confirming(monkeypatch)
    run = _transcodes_only(monkeypatch, tmp_path, yes_all=yes_all, check_spectrals=_lossy_with_spectrals)

    output = _output(run)
    assert any(NO_FLAC in question for question in asked) is not yes_all
    assert _forms(run) == []
    assert image_uploads == []
    assert "has no WEB FLAC 24bit Lossless in this release's edition" in output
    assert "Aborting upload..." in output


def test_a_yes_uploads_the_images_the_no_did_not(monkeypatch, tmp_path, image_uploads) -> None:  # noqa: F811
    _confirming(monkeypatch, no_flac=True)
    run = _transcodes_only(monkeypatch, tmp_path, check_spectrals=_lossy_with_spectrals)

    assert run.result.exit_code == 0, _output(run)
    assert image_uploads


def test_the_16bit_flac_the_edition_holds_is_left_out(monkeypatch, tmp_path) -> None:
    asked = _confirming(monkeypatch, no_flac=True)
    run = _transcodes_only(monkeypatch, tmp_path, FLAC_16)

    assert run.result.exit_code == 0, _output(run)
    assert any(NO_FLAC in question for question in asked)
    assert _uploads(run.tracker, "RED") == [HI_RES, *MP3S]
    assert "DUPE RISK: this edition already has 16bit 48.0 kHz" in _output(run)


def test_the_transcodes_take_the_sites_edition_wording(monkeypatch, tmp_path) -> None:
    _confirming(monkeypatch, no_flac=True)
    run = _transcodes_only(monkeypatch, tmp_path, {**FLAC_16, "remasterCatalogueNumber": "CAT-1"})

    assert run.result.exit_code == 0, _output(run)
    assert {form["remaster_catalogue_number"] for form in _forms(run)} == {"CAT-1"}
    assert _uploads(run.tracker, "RED") == [HI_RES, *MP3S]


@pytest.mark.parametrize(
    ("site", "reviewed", "refusal"),
    [
        ("OPS", {}, "Not uploading to OPS: its form needs a year, and this release has no edition year."),
        (
            "RED",
            {"label": None, "catno": None, "upc": None},
            "Not uploading to RED: nothing tells this edition apart",
        ),
    ],
    ids=["no year on OPS", "nothing to tell it by"],
)
def test_an_edition_the_site_cannot_take_is_refused_before_the_question(
    monkeypatch,
    tmp_path,
    image_uploads,  # noqa: F811
    site: str,
    reviewed: dict[str, Any],
    refusal: str,
) -> None:
    asked = _confirming(monkeypatch, no_flac=True)
    reviewed = {"year": None, CHOSEN_UNKNOWN_YEARS: ["year"], **reviewed}
    run = _transcodes_only(monkeypatch, tmp_path, site=site, reviewed=reviewed, check_spectrals=_lossy_with_spectrals)

    assert refusal in _output(run)
    assert not any(NO_FLAC in question for question in asked)
    assert _forms(run) == []
    assert image_uploads == []


def test_a_run_with_no_held_flac_sends_the_requests_of_one_with_it(monkeypatch, tmp_path) -> None:
    _confirming(monkeypatch, no_flac=True)
    (tmp_path / "held").mkdir()
    (tmp_path / "none").mkdir()

    held = _transcodes_only(monkeypatch, tmp_path / "held", flac24(11, "[24-192]"))
    none = _transcodes_only(monkeypatch, tmp_path / "none")

    assert _uploads(held.tracker, "RED") == _uploads(none.tracker, "RED") == [HI_RES, *THE_REST]
    assert _requests(none.tracker) == _requests(held.tracker)
