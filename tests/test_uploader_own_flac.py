"""Uploading only transcodes of the user's own FLAC into an edition that holds none (#1300), and a rip's lineage.

The runs go against the local fake tracker of helpers.uploader_dry_run and a fake image host, never a real one.
"""

from types import SimpleNamespace
from typing import Any

import asyncclick as click
import pytest
from helpers.uploader_24bit import flac24, up_24bit
from helpers.uploader_dry_run import GROUP_ID, _album, _lossy_with_spectrals, _returning_async
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_only_missing import TwoSites, _requests, _uploads
from torf import Torrent

import salmon.images
from salmon import cfg
from salmon.config.validations import TrackerImageSettings
from salmon.errors import ImageUploadFailed
from salmon.tagger.review import CHOSEN_UNKNOWN_YEARS
from salmon.uploader.description import ask_torrent_notes
from salmon.uploader.record import recording

pytestmark = pytest.mark.usefixtures("image_uploads")

HI_RES = "FLAC 24bit Lossless"
THE_REST = ["FLAC Lossless", "MP3 320", "MP3 V0 (VBR)"]
MP3S = ["MP3 320", "MP3 V0 (VBR)"]
OWN_SOURCE = "[b]Source:[/b] the uploader's own FLAC of this release\n"
NO_FLAC = "Upload transcodes of your own FLAC there? The FLAC itself is not uploaded."
SAME_RIP = "Are your files the same rip as that torrent?"
ASKS_LINEAGE = "rip's lineage"
LINEAGE = "Technics SL-1200 > Ortofon 2M Blue > RME ADI-2 > Audacity"
FLAC_16 = flac24(11, encoding="Lossless")
FLAC_16_VINYL = {**FLAC_16, "media": "Vinyl"}


def _confirming(monkeypatch, **answers: bool) -> list[str]:
    """Answer the yes or no questions named here, any other with its default. Returns every question asked."""
    questions = {"no_flac": NO_FLAC, "same_rip": SAME_RIP, "lineage": ASKS_LINEAGE}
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
    return [Torrent.read_stream(form["file_input"][1]).name or "" for form in _forms(run)]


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


# A vinyl rip's lineage


def _vinyl(monkeypatch, tmp_path, *held: dict[str, Any], lineage: bool = False, **kwargs: Any):
    """Transcodes only of a vinyl rip, with the real question for its lineage, answered from the album's file."""
    monkeypatch.setattr("salmon.interaction.TerminalInteraction.edit", _returning_async(None))
    files = {"Lineage.txt": LINEAGE.encode()} if lineage else None
    kwargs = {"media": "Vinyl", "files": files, "ask_torrent_notes": ask_torrent_notes, **kwargs}
    return _transcodes_only(monkeypatch, tmp_path, *held, **kwargs)


@pytest.mark.parametrize(
    ("site", "lineage", "uploads"),
    [
        ("OPS", False, MP3S),
        ("OPS", True, [HI_RES, *THE_REST]),
        ("RED", False, [HI_RES, *THE_REST]),
        ("RED", True, [HI_RES, *THE_REST]),
    ],
    ids=["OPS without", "OPS with", "RED without", "RED with"],
)
def test_a_vinyl_rips_lineage_decides_its_flac_conversions(
    monkeypatch, tmp_path, site: str, lineage: bool, uploads: list[str]
) -> None:
    asked = _confirming(monkeypatch, no_flac=True, lineage=lineage)
    with recording() as record:
        run = _vinyl(monkeypatch, tmp_path, site=site, lineage=lineage)

    output = _output(run)
    assert run.result.exit_code == 0, output
    assert sum(ASKS_LINEAGE in question for question in asked) == 1
    assert _uploads(run.tracker, site) == uploads
    assert all(form["release_desc"].startswith(f"{LINEAGE}\n\n") is lineage for form in _forms(run))
    assert ("No 24bit 96.0 kHz or 16bit 48.0 kHz for OPS" in output) is (uploads == MP3S)
    assert ("lineage of your Vinyl rip" in output) is not lineage
    # What OPS did not get is still to do.
    assert record.complete is (uploads != MP3S)


def test_yyy_never_uses_the_lineage_file(monkeypatch, tmp_path) -> None:
    asked = _confirming(monkeypatch)
    # A held FLAC of other files, so -yyy goes on from our own: today it made the FLAC conversions too.
    held = flac24(11, "[24-192]", media="Vinyl")
    run = _vinyl(monkeypatch, tmp_path, held, site="OPS", lineage=True, yes_all=True)

    assert run.result.exit_code == 0, _output(run)
    assert not any(ASKS_LINEAGE in question for question in asked)
    assert _uploads(run.tracker, "OPS") == MP3S
    assert not any(LINEAGE in form["release_desc"] for form in _forms(run))


def test_a_run_naming_only_a_refused_conversion_gives_the_reason_once(monkeypatch, tmp_path) -> None:
    _confirming(monkeypatch, no_flac=True)
    run = _vinyl(monkeypatch, tmp_path, site="OPS", args=("--conversions", "16bit"))

    assert _forms(run) == []
    assert "No conversion made for this upload:" in _output(run)
    assert _output(run).count("lineage of your Vinyl rip") == 1


def test_a_held_conversion_is_not_missed_for_want_of_a_lineage(monkeypatch, tmp_path) -> None:
    _confirming(monkeypatch, no_flac=True)
    with recording() as record:
        run = _vinyl(monkeypatch, tmp_path, FLAC_16_VINYL, site="OPS", args=("--conversions", "16bit,320"))

    assert _uploads(run.tracker, "OPS") == ["MP3 320"]
    assert record.complete
    assert "lineage of your Vinyl rip" not in _output(run)


def test_a_symlinked_lineage_file_is_not_read_through_the_runs_copy(monkeypatch, tmp_path) -> None:
    _confirming(monkeypatch, no_flac=True, lineage=True)
    real = _album

    def linked(folder):
        (tmp_path / "secret.txt").write_text("not for a tracker")
        album = real(folder)
        (album / "lineage.txt").symlink_to(tmp_path / "secret.txt")
        return album

    monkeypatch.setattr("helpers.uploader_24bit._album", linked)
    run = _vinyl(monkeypatch, tmp_path, site="RED")

    assert run.result.exit_code == 0, _output(run)
    assert _forms(run)
    assert not any("not for a tracker" in form["release_desc"] for form in _forms(run))


@pytest.mark.parametrize(("same_rip", "uploads"), [(True, [HI_RES, *THE_REST]), (False, MP3S)])
def test_m_is_held_to_the_lineage_when_its_conversions_are_of_our_own_flac(
    monkeypatch, tmp_path, same_rip: bool, uploads: list[str]
) -> None:
    _confirming(monkeypatch, same_rip=same_rip)
    tracker = TwoSites({"OPS": [flac24(11, "[24-192]", media="Vinyl")]})
    run = up_24bit(
        monkeypatch,
        tmp_path,
        tracker,
        media="Vinyl",
        trackers=("OPS",),
        yes_all=False,
        input="1\n" + "\n" * 20,
        ask_torrent_notes=ask_torrent_notes,
    )

    assert run.result.exit_code == 0, _output(run)
    assert _uploads(run.tracker, "OPS") == uploads


def test_the_conversions_of_our_uploaded_flac_need_no_lineage(monkeypatch, tmp_path) -> None:
    _confirming(monkeypatch)
    run = up_24bit(
        monkeypatch,
        tmp_path,
        TwoSites({}),
        media="Vinyl",
        trackers=("OPS",),
        ask_torrent_notes=ask_torrent_notes,
    )

    assert run.result.exit_code == 0, _output(run)
    # The album, then its 24/96.
    assert _uploads(run.tracker, "OPS") == [HI_RES, HI_RES, *THE_REST]


def test_a_web_release_of_our_own_flac_needs_no_lineage(monkeypatch, tmp_path) -> None:
    asked = _confirming(monkeypatch, no_flac=True)
    run = _vinyl(monkeypatch, tmp_path, site="OPS", media="WEB")

    assert run.result.exit_code == 0, _output(run)
    assert "Would you like to add notes to the torrent description?" in asked
    assert _uploads(run.tracker, "OPS") == [HI_RES, *THE_REST]


# Nothing left to upload: no image goes up (#1343)


MP3S_HELD = [
    flac24(21, media="Vinyl", format="MP3", encoding="320"),
    flac24(22, media="Vinyl", format="MP3", encoding="V0 (VBR)"),
]
FLAC_24_VINYL = flac24(11, "[24-192]", media="Vinyl")


def _upload(monkeypatch, tmp_path, held: dict[str, list[dict[str, Any]]], *trackers: str, **kwargs: Any):
    """A vinyl rip that is a lossy master, with its spectrals: each group question takes its default, `m` or yes."""
    return up_24bit(
        monkeypatch,
        tmp_path,
        TwoSites(held),
        media="Vinyl",
        trackers=trackers,
        multi_tracker_upload=len(trackers) > 1,
        check_spectrals=_lossy_with_spectrals,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("held", "args"),
    [
        (MP3S_HELD, ()),
        ([FLAC_16_VINYL, *MP3S_HELD], ()),
        ([], ("--conversions", "16bit")),
        ([], ("--conversions", "none")),
    ],
    ids=["only the FLACs missing", "only the 24/96 missing", "only a refused one named", "none named"],
)
def test_transcodes_only_with_none_left_sends_no_image(monkeypatch, tmp_path, image_uploads, held, args) -> None:  # noqa: F811
    _confirming(monkeypatch, no_flac=True)
    run = _vinyl(monkeypatch, tmp_path, *held, site="OPS", args=args, check_spectrals=_lossy_with_spectrals)

    assert run.result.exit_code == 0, _output(run)
    assert _forms(run) == []
    assert image_uploads == []


def test_choosing_no_conversion_sends_no_image(monkeypatch, tmp_path, image_uploads) -> None:  # noqa: F811
    _confirming(monkeypatch, no_flac=True)
    # The lossy report's comment, then the conversions.
    run = _vinyl(monkeypatch, tmp_path, site="OPS", input="\n0\n", check_spectrals=_lossy_with_spectrals)

    assert "Select formats to convert" in _output(run)
    assert _forms(run) == []
    assert image_uploads == []


@pytest.mark.parametrize(
    "held",
    [[FLAC_24_VINYL], [FLAC_24_VINYL, flac24(12, "[24-96]", media="Vinyl"), FLAC_16_VINYL]],
    ids=["only the refused FLACs missing", "all held"],
)
def test_m_with_nothing_left_leaves_the_images_to_the_next_tracker(monkeypatch, tmp_path, image_uploads, held) -> None:  # noqa: F811
    run = _upload(monkeypatch, tmp_path, {"OPS": [*held, *MP3S_HELD]}, "OPS", "RED", yes_all=True)

    assert run.result.exit_code == 0, _output(run)
    assert _uploads(run.tracker, "OPS") == []
    assert _uploads(run.tracker, "RED") == [HI_RES, HI_RES, *THE_REST]
    # Once each, for RED: the cover too, for its new group.
    assert sorted(name for name, _url in image_uploads) == ["01 Full.png", "01 Zoom.png", "cover.jpg"]
    output = _output(run)
    assert output.index("Uploading to http") < output.index("Uploading spectrals for")
    reports = [str(sent.fields) for sent in run.tracker.sent if sent.query.get("action") == "takereport"]
    assert len(reports) == 5
    assert all(url in report for report in reports for name, url in image_uploads if name != "cover.jpg")


@pytest.mark.parametrize("left", [True, False], ids=["MP3s left", "nothing left"])
def test_spectrals_that_fail_stop_the_first_tracker_only_when_it_has_something_left(
    monkeypatch, tmp_path, left: bool
) -> None:
    def down() -> None:
        raise ImageUploadFailed("the host is down")

    monkeypatch.setitem(salmon.images.HOSTS, "imgbox", SimpleNamespace(ImageUploader=down))
    monkeypatch.setattr(cfg.image, "ops", TrackerImageSettings(specs_uploader="imgbox"))
    held = [FLAC_24_VINYL] if left else [FLAC_24_VINYL, *MP3S_HELD]
    run = _upload(monkeypatch, tmp_path, {"OPS": held}, "OPS", "RED", yes_all=True)

    # As when they fail before a first tracker that gets the FLAC: the run stops there.
    assert run.result.exit_code == int(left), _output(run)
    assert ("Not uploading to OPS without its spectrals." in _output(run)) is left
    assert _uploads(run.tracker, "OPS") == []
    assert _uploads(run.tracker, "RED") == ([] if left else [HI_RES, HI_RES, *THE_REST])
