"""`salmon up` on a release with no year: the edition its transcodes go into, and one with nothing to tell it by
(#1318, points 4 and 5).

The runs here go against the local fake tracker of helpers.uploader_dry_run and a fake image host, never a real one.
"""

from typing import Any

import asyncclick as click
import pytest
from helpers.checks_do_not_upload import write_lists
from helpers.uploader_dry_run import GROUP_ID, METADATA, _retag, _returning_async
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_reviewed_edition import GroupTracker, _tags_release, _torrent, _up

from salmon import cfg, interaction
from salmon.tagger.review import CHOSEN_UNKNOWN_YEARS

# Covers go to the fake image host.
pytestmark = pytest.mark.usefixtures("image_uploads")

SKIP_FLAC = ("-g", str(GROUP_ID), "--skip-flac-upload")
FLAC_1999 = {**_torrent(11), "remasterYear": 1999}
# The group's year is 2020, which an original release has for its own.
ORIGINAL_FLAC = {
    **_torrent(11),
    "remastered": False,
    "remasterYear": 0,
    "remasterRecordLabel": "",
    "remasterCatalogueNumber": "",
}


def _reviewed(**changes: Any) -> dict[str, Any]:
    """The reviewed release: no year, as the user chose, and `changes`."""
    return {**METADATA, "year": None, CHOSEN_UNKNOWN_YEARS: ["year"], **changes}


def _run(
    monkeypatch,
    tmp_path,
    torrents: list[dict[str, Any]],
    metadata: dict[str, Any],
    args: tuple[str, ...] = SKIP_FLAC,
    found: bool = False,
    **kwargs: Any,
):
    """Run `salmon up` against a group holding `torrents`, the review giving `metadata`. Typed, not -yyy."""
    kwargs.setdefault("yes_all", False)
    run = _up(
        monkeypatch,
        tmp_path,
        GroupTracker(torrents, found=found),
        args,
        review_metadata_with_ai=_returning_async(metadata),
        **kwargs,
    )
    assert run.result.exception is None or isinstance(run.result.exception, SystemExit), run.result.output
    return run


def _posts(run) -> list[dict[str, Any]]:
    """The form of each torrent the run uploaded."""
    return [
        dict(sent.fields) for sent in run.tracker.sent if sent.method == "POST" and sent.query.get("action") == "upload"
    ]


def _output(run) -> str:
    return click.unstyle(run.result.output)


# Point 4: the transcodes of a picked FLAC go into its edition


@pytest.mark.parametrize("trackers", [None, ("OPS",)], ids=["RED", "OPS"])
@pytest.mark.parametrize(("flac", "year"), [(FLAC_1999, "1999"), (ORIGINAL_FLAC, "2020")], ids=["remaster", "original"])
def test_transcodes_of_a_picked_flac_are_sent_with_its_year(monkeypatch, tmp_path, flac, year, trackers) -> None:
    # The FLAC (1), upload (yes), the edition fields (yes), then the defaults.
    run = _run(monkeypatch, tmp_path, [flac], _reviewed(), trackers=trackers, input="\n\n\n1\n" + "\n" * 8)

    assert run.result.exit_code == 0, _output(run)
    posts = _posts(run)
    assert [post["format"] for post in posts] == ["MP3", "MP3"], _output(run)
    assert [post["remaster_year"] for post in posts] == [year, year]
    assert not [name for post in posts for name in post if name.startswith("unknown_")]


def test_transcodes_of_a_flac_picked_with_m_are_sent_with_its_year(monkeypatch, tmp_path) -> None:
    # The group (1) and yes before the review, as a 2020 release; then the folder name and upload. Asked again with no
    # year: only what is missing (m), then the FLAC (1).
    run = _run(
        monkeypatch,
        tmp_path,
        [FLAC_1999],
        _reviewed(),
        args=(),
        found=True,
        construct_rls_data=_returning_async(_tags_release(2020)),
        input="1\n\n\n\nm\n1\n" + "\n" * 8,
    )

    assert run.result.exit_code == 0, _output(run)
    assert [(post["format"], post["remaster_year"]) for post in _posts(run)] == [("MP3", "1999")] * 2, _output(run)


def test_a_flacs_edition_the_list_forbids_skips_the_tracker(monkeypatch, tmp_path) -> None:
    write_lists(monkeypatch, tmp_path / "lists", RED="[[entry]]\nlabel = 'La Bel'\nnote = 'Bootleg label.'\n")
    flac = {**FLAC_1999, "remasterRecordLabel": "La Bel"}

    run = _run(monkeypatch, tmp_path, [flac], _reviewed(), input="\n\n\n1\n" + "\n" * 8)

    assert "Not uploading to RED: the label La Bel is on RED's Do-Not-Upload list: Bootleg label." in _output(run)
    assert _posts(run) == []


# Point 5: an edition with nothing to tell it by is not uploaded

NOTHING_APART = "nothing tells this edition apart (no year, record label, catalogue number or edition title)"
# A FLAC of an edition of an unknown year, with no label, catalogue number or title either.
BARE_FLAC = {**_torrent(11), "remasterYear": 0, "remasterRecordLabel": "", "remasterCatalogueNumber": ""}


def _bare(**changes: Any) -> dict[str, Any]:
    """The reviewed release with nothing to tell its edition by."""
    # The tracks are for the validator, which runs again on what the editor gives.
    tracks = {"1": {"1": {"artists": [("Artist", "main")]}}}
    return _reviewed(label=None, catno=None, upc=None, edition_title=None, tracks=tracks, **changes)


def _edition_text(label: str = "", catno: str = "", title: str = "", upc: str = "") -> str:
    return f"Label         : {label}\nCatalog Number: {catno}\nEdition Title : {title}\nUPC           : {upc}"


def _editor(monkeypatch, *typed: str) -> list[str]:
    """Give the edition editor `typed` in turn, then nothing, as closing it unchanged. Returns what it was opened on."""
    opened: list[str] = []
    real = interaction.edit

    async def edit(text: str, *args: Any, **kwargs: Any) -> str | None:
        if not text.startswith("Label "):
            return await real(text, *args, **kwargs)
        opened.append(text)
        return typed[len(opened) - 1] if len(opened) <= len(typed) else None

    monkeypatch.setattr(interaction, "edit", edit)
    return opened


def _tagged() -> tuple[list[str], dict[str, Any]]:
    """The folders the files were retagged in, and the fake that records them."""
    tagged: list[str] = []

    async def tag_files(path: str, *args: Any, **kwargs: Any) -> None:
        tagged.append(path)
        await _retag(path, *args, **kwargs)

    return tagged, {"tag_files": tag_files}


def test_the_editor_opens_once_and_what_is_typed_goes_up(monkeypatch, tmp_path) -> None:
    opened = _editor(monkeypatch, _edition_text(label="Typed Label"))

    run = _run(monkeypatch, tmp_path, [], _bare(), args=(), input="\n" * 10)

    assert run.result.exit_code == 0, _output(run)
    assert opened == [_edition_text()], _output(run)
    assert f"{NOTHING_APART.capitalize()}: enter a label, catalogue number or edition title." in _output(run)
    assert _posts(run)[0]["remaster_record_label"] == "Typed Label"


def test_a_typed_value_the_validator_refuses_is_edited_again(monkeypatch, tmp_path) -> None:
    opened = _editor(monkeypatch, _edition_text(label="Records DK"), _edition_text(label="Typed Label"))

    run = _run(monkeypatch, tmp_path, [], _bare(), args=(), input="\n" * 10)

    assert run.result.exit_code == 0, _output(run)
    assert len(opened) == 2, _output(run)
    assert "Records DK is not a label" in _output(run)
    assert _posts(run)[0]["remaster_record_label"] == "Typed Label"


def test_an_editor_left_blank_stops_before_the_files_are_touched(monkeypatch, tmp_path) -> None:
    opened = _editor(monkeypatch)
    tagged, fakes = _tagged()

    run = _run(monkeypatch, tmp_path, [], _bare(), args=(), input="\n" * 10, **fakes)

    assert run.result.exit_code == 1, _output(run)
    assert len(opened) == 1
    assert tagged == []
    assert f"Not uploading: {NOTHING_APART}" in _output(run)
    assert _posts(run) == []


def test_yyy_stops_without_the_editor(monkeypatch, tmp_path) -> None:
    opened = _editor(monkeypatch)
    tagged, fakes = _tagged()

    run = _run(monkeypatch, tmp_path, [], _bare(), args=(), input="\n" * 10, yes_all=True, **fakes)

    assert run.result.exit_code == 1, _output(run)
    assert opened == []
    assert tagged == []
    assert f"Not uploading: {NOTHING_APART}" in _output(run)
    assert "-yyy" in _output(run)


def test_a_upc_alone_tells_the_edition_apart(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(cfg.upload.compression, "use_upc_as_catno", True)
    opened = _editor(monkeypatch)

    run = _run(monkeypatch, tmp_path, [], {**_bare(), "upc": "0199538185515"}, args=(), input="\n" * 10)

    assert run.result.exit_code == 0, _output(run)
    assert opened == []
    assert _posts(run)[0]["remaster_catalogue_number"] == "0199538185515"


def test_skip_flac_upload_is_not_stopped_at_the_review(monkeypatch, tmp_path) -> None:
    opened = _editor(monkeypatch)

    run = _run(monkeypatch, tmp_path, [FLAC_1999], _bare(), input="\n\n\n1\n" + "\n" * 8)

    assert run.result.exit_code == 0, _output(run)
    assert opened == []
    assert [post["remaster_year"] for post in _posts(run)] == ["1999", "1999"], _output(run)


def test_a_run_answered_m_before_the_review_is_not_stopped_at_it(monkeypatch, tmp_path) -> None:
    opened = _editor(monkeypatch)

    # The group (1), then only what is missing (m), as a 2020 release; the folder name and upload, the FLAC (1).
    run = _run(
        monkeypatch,
        tmp_path,
        [_torrent(11)],
        _bare(),
        args=(),
        found=True,
        construct_rls_data=_returning_async(_tags_release(2020)),
        input="1\nm\n\n\n1\n" + "\n" * 8,
    )

    assert run.result.exit_code == 0, _output(run)
    assert opened == []
    assert [(post["format"], post["remaster_year"]) for post in _posts(run)] == [("MP3", "2020")] * 2, _output(run)


@pytest.mark.parametrize(
    ("flac", "edition_answer"),
    [(BARE_FLAC, ""), (FLAC_1999, "n")],
    ids=["the-flacs-edition-has-nothing-either", "the-flacs-edition-declined"],
)
def test_an_edition_still_bare_after_the_flacs_is_skipped(monkeypatch, tmp_path, flac, edition_answer) -> None:
    # The folder name, upload, the FLAC (1), then its edition fields, when they are offered.
    run = _run(monkeypatch, tmp_path, [flac], _bare(), input=f"\n\n\n1\n{edition_answer}\n" + "\n" * 8)

    assert f"Not uploading to RED: {NOTHING_APART}" in _output(run)
    assert _posts(run) == []
