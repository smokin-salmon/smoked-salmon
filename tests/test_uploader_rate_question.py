"""The question about a held 24-bit FLAC whose sample rate salmon can't tell (#1300): when it is asked, and once."""

from typing import Any

import anyio
import asyncclick as click
import pytest
from helpers.uploader_24bit import HI_RES, flac24

from salmon import interaction
from salmon.trackers.base import TagRules
from salmon.trackers.red import RedApi
from salmon.uploader.rate_places import UploadFormat, read_place
from salmon.uploader.rate_question import confirm_read_in_full, settle_rates

OURS = {"source": "WEB", **HI_RES, "year": 2020, "edition_title": None, "sample_rate": 192000}
FLAC_192 = UploadFormat("FLAC", "24bit Lossless", 192000)
FLAC_96 = UploadFormat("FLAC", "24bit Lossless", 96000)
FLAC_16 = UploadFormat("FLAC", "Lossless", 48000)
UNKNOWN = flac24(13)
AT_96, AT_192 = flac24(11, "[24-96]"), flac24(12, "[24-192]")
OUR_FILES = {"01 - another rip.flac": 123456789}  # The files flac24 lists


class Site:
    site_string = site_code = "RED"
    base_url = "https://tracker.test"
    TAG_RULES = RedApi.TAG_RULES


class NotSplit(Site):
    TAG_RULES = TagRules()


def _settle(
    monkeypatch,
    *held: dict[str, Any],
    formats: tuple[UploadFormat, ...] = (FLAC_192,),
    answers: tuple[str, ...] = (),
    yes_all: bool = False,
    site: type[Site] = Site,
    group: dict[str, Any] | None = None,
    given_files: dict[str, int] | None = None,
    **kwargs: Any,
) -> tuple[dict[str, Any], list[str]]:
    """The group once settled, and the questions asked; one more than `answers` fails the test."""
    asked: list[str] = []

    async def prompt(text: str, **_kwargs: Any) -> str:
        asked.append(click.unstyle(text))
        assert len(asked) <= len(answers), f"asked: {text}"
        return answers[len(asked) - 1]

    monkeypatch.setattr(interaction, "prompt", prompt)
    group = group or {"group": {"id": 7, "year": 2020}, "torrents": list(held)}

    ours = {**OURS, "given_files": given_files}

    async def settle() -> dict[str, Any]:
        with interaction.assuming_defaults(yes_all):
            return await settle_rates(site(), group, ours, formats, **kwargs)  # pyright: ignore[reportArgumentType]

    return anyio.run(settle), asked


def _places(group: dict[str, Any]) -> list[str | None]:
    return [read_place(torrent).place for torrent in group["torrents"]]


@pytest.mark.parametrize(("answer", "place"), [("1", "lower"), ("2", "upper"), ("u", None), (" U ", None), ("", None)])
def test_an_unknown_rate_is_asked_and_the_answer_is_the_torrents_place(monkeypatch, answer, place) -> None:
    group, asked = _settle(monkeypatch, UNKNOWN, answers=(answer,))

    assert len(asked) == 1
    assert _places(group) == [place]


def test_the_question_names_the_torrent_its_link_folder_size_and_why(monkeypatch, capsys) -> None:
    _settle(monkeypatch, {**UNKNOWN, "filePath": "Artist &amp; Co - Album"}, answers=("u",))

    said = capsys.readouterr().out
    assert "salmon can't tell the sample rate of a 24-bit FLAC in this edition on RED" in said
    assert "2020 / Label / CAT1 / WEB / FLAC / 24bit Lossless (1.86 GiB)" in said
    assert "https://tracker.test/torrents.php?torrentid=13" in said
    assert "Folder: Artist & Co - Album" in said
    assert "neither its description nor its folder name gives its sample rate" in said


def test_an_answer_it_does_not_take_is_asked_again(monkeypatch) -> None:
    group, asked = _settle(monkeypatch, UNKNOWN, answers=("3", "96", "1"))

    assert len(asked) == 3
    assert _places(group) == ["lower"]


def test_a_torrent_is_asked_about_once_whatever_the_answer(monkeypatch) -> None:
    for answer in ("1", "2", "u"):
        group, asked = _settle(monkeypatch, UNKNOWN, formats=(FLAC_192, FLAC_96), answers=(answer,))
        assert len(asked) == 1
        # Nor when the run comes back to the group: after the review, then at the tracker's turn.
        again, asked = _settle(monkeypatch, group=group, formats=(FLAC_192, FLAC_96))
        assert asked == []
        assert _places(again) == _places(group)


@pytest.mark.parametrize(
    ("held", "formats", "questions"),
    [
        ((AT_192, UNKNOWN), (FLAC_192,), 0),  # Held by a known one: the other changes nothing
        ((AT_96, UNKNOWN), (FLAC_192,), 1),
        ((AT_96, UNKNOWN), (FLAC_96,), 0),
        ((AT_192, UNKNOWN), (FLAC_192, FLAC_96), 1),  # The 24/96 we would make of it
        ((AT_96, AT_192), (FLAC_192, FLAC_96), 0),
        ((UNKNOWN,), (FLAC_16, UploadFormat("MP3", "320")), 0),
        ((UNKNOWN,), (UploadFormat("FLAC", "24bit Lossless", 352800),), 0),
        ((flac24(14, remasterYear=2011),), (FLAC_192,), 0),  # Another edition's
    ],
)
def test_it_is_asked_only_when_the_answer_decides_something(monkeypatch, held, formats, questions) -> None:
    _group, asked = _settle(monkeypatch, *held, formats=formats, answers=("u",) * questions)

    assert len(asked) == questions


def test_two_unknown_flacs_are_asked_about_until_one_settles_it(monkeypatch) -> None:
    other = flac24(14)

    _group, asked = _settle(monkeypatch, UNKNOWN, other, answers=("2",))
    assert len(asked) == 1
    group, asked = _settle(monkeypatch, UNKNOWN, other, answers=("1", "2"))
    assert len(asked) == 2
    assert _places(group) == ["lower", "upper"]


def test_yyy_asks_nothing_and_leaves_it_unknown(monkeypatch) -> None:
    group, asked = _settle(monkeypatch, UNKNOWN, yes_all=True)

    assert asked == []
    assert _places(group) == [None]


def test_a_tracker_without_the_two_places_asks_nothing(monkeypatch) -> None:
    group, asked = _settle(monkeypatch, UNKNOWN, site=NotSplit)

    assert asked == []
    assert group["torrents"] == [UNKNOWN]


@pytest.mark.parametrize("held", [UNKNOWN, {**AT_96, "id": 13}], ids=["no rate named", "another rate named"])
@pytest.mark.parametrize("yes_all", [False, True])
def test_a_torrent_with_our_very_files_has_our_rate(monkeypatch, held, yes_all) -> None:
    group, asked = _settle(monkeypatch, held, formats=(FLAC_192, FLAC_96), given_files=OUR_FILES, yes_all=yes_all)

    assert asked == []
    assert _places(group) == ["upper"]


def test_our_own_torrent_is_not_asked_about(monkeypatch) -> None:
    _group, asked = _settle(monkeypatch, UNKNOWN, formats=(FLAC_96,), source={"id": "13"})

    assert asked == []


@pytest.mark.parametrize(
    ("beside", "same_edition", "questions"),
    [
        # Our 24/192 is filed under CAT1, and so will its 24/96 be: what CAT2 holds settles nothing there.
        ((UNKNOWN, {**AT_96, "remasterCatalogueNumber": "CAT2"}), True, 1),
        (({**UNKNOWN, "remasterCatalogueNumber": "CAT2"},), True, 0),
        ((UNKNOWN, AT_96), True, 0),
        # Filed under another edition than the source: every match counts.
        ((UNKNOWN, {**AT_96, "remasterCatalogueNumber": "CAT2"}), False, 0),
    ],
)
def test_only_the_edition_the_conversion_goes_into_is_asked_about(monkeypatch, beside, same_edition, questions) -> None:
    _group, asked = _settle(
        monkeypatch,
        flac24(20),
        *beside,
        formats=(FLAC_96,),
        answers=("u",) * questions,
        source={"id": 20},
        same_edition=same_edition,
    )

    assert len(asked) == questions


def test_no_answer_is_drawn_as_the_torrent_itself(monkeypatch) -> None:
    # The web makes a card one button that answers at once: the torrent's details on "1" read as a card to look at.
    offered: list[interaction.Options] = []

    async def prompt(_text: str, *, options: interaction.Options, **_kwargs: Any) -> str:
        offered.append(options)
        return "u"

    with pytest.MonkeyPatch.context() as patch:
        _settle(patch, UNKNOWN, answers=("u",))
        patch.setattr(interaction, "prompt", prompt)
        group = {"group": {"id": 7, "year": 2020}, "torrents": [UNKNOWN]}
        anyio.run(lambda: settle_rates(Site(), group, OURS, (FLAC_192,)))  # pyright: ignore[reportArgumentType]

    assert [option.key for option in offered[0].items] == ["1", "2", "u"]
    assert not any(option.card for option in offered[0].items)


def test_the_group_given_is_left_as_it_was(monkeypatch) -> None:
    given = {"group": {"id": 7, "year": 2020}, "torrents": [UNKNOWN]}

    _settle(monkeypatch, group=given, answers=("2",))

    assert given["torrents"] == [UNKNOWN]
    assert read_place(UNKNOWN).place is None


@pytest.mark.parametrize(
    ("group", "ours"),
    [
        ({}, OURS),  # It could not be read
        ({"torrents": {"0": UNKNOWN}}, OURS),
        ({"torrents": [None, "", AT_96]}, OURS),
        ({"torrents": {"0": UNKNOWN}}, {**OURS, "encoding": "Lossless"}),
    ],
)
def test_a_group_of_another_shape_stops_nothing(group, ours) -> None:
    goes_on = anyio.run(confirm_read_in_full, Site(), 7, group, ours)  # pyright: ignore[reportArgumentType]
    assert goes_on
