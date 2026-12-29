"""An upload into a group goes into the edition the group holds when it names our release in other words.

The runs here go against the local fake tracker of helpers.uploader_dry_run and a fake image host, never a real one.
"""

from types import SimpleNamespace
from typing import Any

import anyio
import asyncclick as click
import pytest
from helpers.checks_do_not_upload import write_lists
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see test_a_flac_and_its_conversions_go_into_the_held_edition)
)
from test_uploader_reviewed_edition import GroupTracker, _group_fetches_before_the_upload, _torrent, _up

from salmon import cfg
from salmon.errors import RequestFailedError
from salmon.uploader.held_edition import edition_in_group, edition_of_source, held_editions, in_edition_of
from salmon.uploader.upload import generate_catno

# R3HAB "Running On Empty" as Qobuz gives it: the label bare, and the UPC as an EAN-13.
OURS: dict[str, Any] = {"year": 2025, "edition_title": None, "label": "SNK", "catno": None, "upc": "0199538185515"}
# As RED and OPS hold it.
HELD_TEXT = {"year": "2025", "edition_title": "", "label": "©SNK", "catno": "199538185515"}


def _held(year: int = 2025, title: str = "", label: str = "©SNK", catno: str = "199538185515", **extra: Any) -> dict:
    return {
        "id": 1,
        "media": "WEB",
        "format": "FLAC",
        "encoding": "Lossless",
        "remastered": True,
        "remasterYear": year,
        "remasterTitle": title,
        "remasterRecordLabel": label,
        "remasterCatalogueNumber": catno,
        **extra,
    }


ORIGINAL = {
    "id": 2,
    "media": "CD",
    "format": "FLAC",
    "encoding": "Lossless",
    "remastered": False,
    "remasterYear": 0,
    "remasterTitle": "",
    "remasterRecordLabel": "",
    "remasterCatalogueNumber": "",
}


@pytest.fixture(autouse=True)
def _upc_as_catno(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.compression, "use_upc_as_catno", True)


@pytest.mark.parametrize(
    ("torrents", "ours", "expected"),
    [
        ([_held()], {}, [HELD_TEXT]),
        (
            [_held(2026, "feat. John Martin", "Spinnin&#39; Records", "0827568002822")],
            {"year": 2026, "label": "Spinnin' Records", "upc": "0827568002822"},
            [
                {
                    "year": "2026",
                    "edition_title": "feat. John Martin",
                    "label": "Spinnin' Records",
                    "catno": "0827568002822",
                }
            ],
        ),
        ([_held(2026, "Extended Mixes", catno="LBL001")], {"year": 2026, "catno": "LBL001", "upc": ""}, []),
        ([_held(year=2024)], {}, []),
        ([_held(catno="199538185516")], {}, []),
        ([_held(catno="0042")], {"catno": "42", "upc": ""}, []),
        ([_held(catno="0000000000017")], {"catno": "17", "upc": ""}, []),
        ([_held(label="Armada")], {}, []),
        ([_held(title="Deluxe")], {"edition_title": "Remixes"}, []),
        ([_held(title="Deluxe", catno="")], {"upc": ""}, []),
        ([_held()], {"upc": ""}, []),
        ([ORIGINAL], {"year": 0, "label": "", "upc": ""}, []),
        ([_held(), _held(id=3, format="MP3", encoding="320")], {}, [HELD_TEXT]),
        (["not a torrent", None, _held()], {}, [HELD_TEXT]),
    ],
    ids=[
        "copyright sign and UPC-A for EAN-13",
        "a title only the site has, tied by the catno, unescaped",
        "a title only the site has, tied by a label's catno",
        "another year",
        "another catno",
        "a label's catno with other leading zeros",
        "a label's catno and a barcode of the same digits",
        "another label",
        "another title",
        "a title only the site has, nothing tying them",
        "a catno only the site has",
        "an original release",
        "one edition held twice",
        "malformed torrents skipped",
    ],
)
def test_held_editions_name_our_release_only_when_its_fields_agree(torrents, ours, expected) -> None:
    assert held_editions({"torrents": torrents}, {**OURS, **ours}) == expected


@pytest.mark.parametrize("group", [[], {"torrents": {"0": _held()}}, {"torrents": None}, {}])
def test_a_group_of_another_shape_holds_no_edition(group: Any) -> None:
    assert held_editions(group, OURS) == []


def _site(group: dict[str, Any] | Exception | None = None) -> Any:
    calls: list[Any] = []

    async def torrentgroup(group_id: Any) -> dict[str, Any]:
        calls.append(group_id)
        if isinstance(group, Exception):
            raise group
        assert group is not None, "no fetch expected"
        return group

    return SimpleNamespace(site_string="RED", torrentgroup=torrentgroup, calls=calls)


def _answer(monkeypatch, answer: bool | None) -> list[tuple[str, Any]]:
    """Answer click.confirm with `answer` (None: fail if asked). Returns the questions asked, with their default."""
    asked: list[tuple[str, Any]] = []

    def confirm(text: str, default: Any = False, **_kwargs: Any) -> bool:
        assert answer is not None, f"asked {text!r}"
        asked.append((click.unstyle(text), default))
        return answer

    monkeypatch.setattr(click, "confirm", confirm)
    monkeypatch.setattr(cfg.upload, "yes_all", False)
    return asked


def _join(site: Any, metadata: dict[str, Any], group: dict[str, Any] | None, group_id: int | None = 555) -> dict:
    return anyio.run(edition_in_group, site, group_id, metadata, group)


def test_the_held_wording_is_used_when_the_user_agrees(monkeypatch, capsys) -> None:
    asked = _answer(monkeypatch, True)
    metadata = dict(OURS)

    joined = _join(_site(), metadata, {"torrents": [_held()]})

    assert asked == [("Use RED's edition fields?", True)]
    output = capsys.readouterr().out
    assert "RED files this release as: 2025 / ©SNK / 199538185515" in output
    assert "Ours reads: 2025 / SNK / 0199538185515" in output
    assert joined == {**OURS, "edition_title": "", "label": "©SNK", "catno": "199538185515"}
    assert metadata == OURS


def test_a_declined_wording_leaves_ours(monkeypatch) -> None:
    _answer(monkeypatch, False)

    joined = _join(_site(), OURS, {"torrents": [_held()]})

    assert joined is OURS


def test_yyy_uses_the_held_wording_without_asking(monkeypatch, capsys) -> None:
    _answer(monkeypatch, None)
    monkeypatch.setattr(cfg.upload, "yes_all", True)

    joined = _join(_site(), OURS, {"torrents": [_held()]})

    assert joined["label"] == "©SNK"
    assert joined["catno"] == "199538185515"
    output = capsys.readouterr().out
    assert "Using RED's edition fields (-yyy)." in output


def test_an_edition_worded_as_ours_asks_nothing(monkeypatch, capsys) -> None:
    _answer(monkeypatch, None)

    held = _held(label="SNK", catno="0199538185515")

    joined = _join(_site(), OURS, {"torrents": [held]})

    assert joined is OURS
    output = capsys.readouterr().out
    assert output == ""


def test_several_held_editions_naming_ours_leave_ours_and_say_so(monkeypatch, capsys) -> None:
    _answer(monkeypatch, None)
    torrents = [_held(), _held(id=3, label="SNK", catno="00199538185515")]

    joined = _join(_site(), OURS, {"torrents": torrents})

    assert joined is OURS
    output = capsys.readouterr().out
    assert "2 editions on RED look like this release: sending ours (2025 / SNK / 0199538185515)." in output


def test_the_group_is_fetched_when_not_given(monkeypatch) -> None:
    _answer(monkeypatch, True)
    site = _site({"torrents": [_held()]})

    joined = _join(site, OURS, None)

    assert site.calls == [555]
    assert joined["label"] == "©SNK"


def test_a_group_that_could_not_be_read_is_not_read_again(monkeypatch, capsys) -> None:
    _answer(monkeypatch, None)
    site = _site()

    joined = _join(site, OURS, {})

    assert joined is OURS
    assert site.calls == []
    output = capsys.readouterr().out
    assert output == ""


def test_a_new_group_fetches_nothing(monkeypatch) -> None:
    _answer(monkeypatch, None)
    site = _site()

    joined = _join(site, OURS, None, group_id=None)

    assert joined is OURS
    assert site.calls == []


def test_a_failed_fetch_sends_ours_and_says_so(monkeypatch, capsys) -> None:
    _answer(monkeypatch, None)

    joined = _join(_site(RequestFailedError("down")), OURS, None)

    assert joined is OURS
    output = capsys.readouterr().out
    assert (
        "Could not read the editions of group 555 on RED (down): sending ours (2025 / SNK / 0199538185515). "
        "Check the upload is not filed as a second edition."
    ) in output


def test_transcodes_keep_our_edition_beside_a_flac_of_another_year(monkeypatch, capsys) -> None:
    _answer(monkeypatch, None)

    metadata = anyio.run(edition_of_source, _site(), _held(year=0, catno="CAT-2"), OURS, {})

    assert metadata is OURS
    output = capsys.readouterr().out
    assert output == ""


def test_transcodes_of_a_flac_without_a_catno_go_up_without_one(monkeypatch) -> None:
    _answer(monkeypatch, True)
    source = _held(catno="")

    metadata = anyio.run(edition_of_source, _site(), source, OURS, {})

    assert generate_catno(metadata) == ""
    assert in_edition_of(source, metadata)


# Our release with no year, and the FLAC the user picked (#1318, point 4).
NO_YEAR: dict[str, Any] = {**OURS, "year": None}
GROUP_OF_1999: dict[str, Any] = {"group": {"id": 555, "year": 1999}}


def _of_source(source: dict[str, Any], metadata: dict[str, Any], group: dict[str, Any] = GROUP_OF_1999) -> dict:
    return anyio.run(edition_of_source, _site(), source, metadata, group)


def test_a_release_with_no_year_takes_the_picked_flacs_edition_and_its_year(monkeypatch, capsys) -> None:
    asked = _answer(monkeypatch, True)
    metadata = dict(NO_YEAR)

    filed = _of_source(_held(1999, "Deluxe", "Other", "CAT-9"), metadata)

    assert asked == [("Use RED's edition fields?", True)]
    assert "RED files this release as: 1999 / Deluxe / Other / CAT-9" in capsys.readouterr().out
    assert filed == {**OURS, "year": 1999, "edition_title": "Deluxe", "label": "Other", "catno": "CAT-9"}
    # For this tracker only.
    assert metadata == NO_YEAR


def test_a_release_with_no_year_takes_the_year_of_a_flac_worded_as_ours(monkeypatch) -> None:
    asked = _answer(monkeypatch, True)

    filed = _of_source(_held(1999, label="SNK", catno="0199538185515"), NO_YEAR)

    assert len(asked) == 1
    assert filed["year"] == 1999


def test_a_declined_flac_edition_leaves_the_release_without_a_year(monkeypatch) -> None:
    asked = _answer(monkeypatch, False)

    filed = _of_source(_held(1999), NO_YEAR)

    assert len(asked) == 1
    assert filed is NO_YEAR


@pytest.mark.parametrize("answer", [True, False], ids=["yes", "no"])
def test_a_flac_of_an_original_release_gives_the_year_of_its_group_only(monkeypatch, capsys, answer: bool) -> None:
    asked = _answer(monkeypatch, answer)

    filed = _of_source(ORIGINAL, NO_YEAR)

    assert len(asked) == 1
    assert "RED files this release as: 1999 (original release)" in capsys.readouterr().out
    assert filed == ({**NO_YEAR, "year": 1999} if answer else NO_YEAR)


@pytest.mark.parametrize("group_year", [0, None, ""])
def test_a_flac_of_an_original_release_with_no_year_asks_nothing(monkeypatch, group_year: Any) -> None:
    _answer(monkeypatch, None)

    filed = _of_source(ORIGINAL, NO_YEAR, {"group": {"year": group_year}})

    assert filed is NO_YEAR


@pytest.mark.parametrize("year", [0, None, "", "0"])
def test_a_flac_of_an_unknown_edition_year_gives_its_other_fields_and_no_year(monkeypatch, year: Any) -> None:
    _answer(monkeypatch, True)

    filed = _of_source({**_held(label="Other", catno="CAT-9"), "remasterYear": year}, NO_YEAR)

    assert filed == {**NO_YEAR, "edition_title": "", "label": "Other", "catno": "CAT-9"}


def test_a_known_year_of_ours_is_not_replaced_by_the_flacs_group(monkeypatch) -> None:
    _answer(monkeypatch, None)

    assert _of_source(ORIGINAL, OURS) is OURS
    assert _of_source(_held(1999), OURS) is OURS


@pytest.mark.usefixtures("image_uploads")
def test_a_flac_and_its_conversions_go_into_the_held_edition(monkeypatch, tmp_path) -> None:
    held = {**_torrent(13, media="CD"), "remasterRecordLabel": "©Label", "remasterCatalogueNumber": "CAT-1"}

    # Pick the group the search found, then upload into it (-yyy takes the held wording).
    run = _up(monkeypatch, tmp_path, GroupTracker([held], found=True), input="1\n\n")

    assert run.result.exit_code == 0, run.result.output
    assert "RED files this release as: 2020 / ©Label / CAT-1" in run.result.output
    posts = [dict(sent.fields) for sent in run.tracker.sent if sent.query.get("action") == "upload"]
    assert [(post["format"], post["remaster_record_label"], post["remaster_catalogue_number"]) for post in posts] == [
        ("FLAC", "©Label", "CAT-1"),
        ("MP3", "©Label", "CAT-1"),
        ("MP3", "©Label", "CAT-1"),
    ]
    # The group the review re-check fetched: its editions are not fetched again.
    assert _group_fetches_before_the_upload(run) == 1


@pytest.mark.usefixtures("image_uploads")
def test_an_edition_worded_as_the_list_forbids_skips_the_tracker(monkeypatch, tmp_path) -> None:
    write_lists(monkeypatch, tmp_path / "lists", RED="[[entry]]\nlabel = 'La Bel'\nnote = 'Bootleg label.'\n")
    held = {**_torrent(13, media="CD"), "remasterRecordLabel": "La Bel", "remasterCatalogueNumber": "CAT-1"}

    run = _up(monkeypatch, tmp_path, GroupTracker([held], found=True), input="1\n\n")

    assert "RED files this release as: 2020 / La Bel / CAT-1" in run.result.output
    assert "Not uploading to RED: the label La Bel is on RED's Do-Not-Upload list: Bootleg label." in run.result.output
    assert [sent for sent in run.tracker.sent if sent.query.get("action") == "upload"] == []
