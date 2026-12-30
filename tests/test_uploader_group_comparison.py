"""Our release and the chosen group side by side, at the group question (#1307).

The rows are read from what the question already holds: a search row, or the group read in full. Only the artist, title,
original year and release type are marked as different: another edition, media or label in one group is normal.
"""

from types import SimpleNamespace
from typing import Any

import pytest
from helpers.cross_upload import FOLDER, TORRENT_ID, FakeTracker, _album, _cross_upload
from helpers.interaction_typed_sites import ask, prompt_call
from test_cross_upload import (
    _result,
    _source_has,
    dirs,  # noqa: F401 (a fixture)
    settings,  # noqa: F401 (an autouse fixture)
)

from salmon import interaction
from salmon.constants import RELEASE_TYPES
from salmon.interaction import Comparison, ComparisonRow
from salmon.uploader import dupe_checker
from salmon.uploader.group_comparison import compare_with_group

SITE: Any = SimpleNamespace(site_string="OPS", base_url="https://ops.test", release_types=RELEASE_TYPES)

LABELS = [
    "Artist",
    "Title",
    "Original year",
    "Release type",
    "Edition (year, title)",
    "Media",
    "Label",
    "Catalogue number",
    "Tracks",
]


def release(**changes: Any) -> dict[str, Any]:
    """Our release, as the upload's metadata has it."""
    return {
        "artists": [("Trout Fishing in America", "main")],
        "title": "My Name Is Chicken Joe",
        "group_year": 2009,
        "year": 2012,
        "edition_title": "Reissue",
        "rls_type": "Album",
        "source": "CD",
        "format": "FLAC",
        "encoding": "Lossless",
        "label": "The Secret Mountain",
        "catno": "2-923163-50-8",
        "tracks": {"1": {str(n): {} for n in range(1, 12)}},
        **changes,
    }


def torrent(**changes: Any) -> dict[str, Any]:
    return {
        "id": 70,
        "media": "CD",
        "format": "FLAC",
        "encoding": "Lossless",
        "remastered": True,
        "remasterYear": 2012,
        "remasterTitle": "Reissue",
        "remasterRecordLabel": "The Secret Mountain",
        "remasterCatalogueNumber": "2-923163-50-8",
        **changes,
    }


def search_row(**changes: Any) -> dict[str, Any]:
    """A browse result: no group of its own, and no file list."""
    return {
        "groupId": 7,
        "artist": "Trout Fishing in America",
        "groupName": "My Name Is Chicken Joe",
        "groupYear": 2009,
        "releaseType": "Album",
        "torrents": [torrent()],
        **changes,
    }


def full_group(
    artists: tuple[str, ...] = ("Trout Fishing in America",), torrents: list[dict] | None = None, **info: Any
) -> dict[str, Any]:
    """A group read in full, as dupe_checker._group_as_result gives it."""
    group = {
        "id": 7,
        "name": "My Name Is Chicken Joe",
        "year": 2009,
        "releaseType": RELEASE_TYPES["Album"],
        "recordLabel": "",
        "catalogueNumber": "",
        "musicInfo": {"artists": [{"name": name} for name in artists]},
        **info,
    }
    return {
        "group": group,
        "torrents": [torrent()] if torrents is None else torrents,
        "groupId": group["id"],
        "groupName": group["name"],
        "groupYear": group["year"],
        "artist": "".join(f"{name} " for name in artists),
    }


def rows_of(ours: dict[str, Any], theirs: dict[str, Any], site: Any = SITE) -> dict[str, ComparisonRow]:
    comparison = compare_with_group(ours, theirs, site)
    assert comparison is not None
    return {row.label: row for row in comparison.rows}


def marked(ours: dict[str, Any], theirs: dict[str, Any]) -> list[str]:
    return [label for label, row in rows_of(ours, theirs).items() if row.differs]


def test_the_comparison_names_the_tracker_and_links_the_group() -> None:
    comparison = compare_with_group(release(), search_row(), SITE)
    assert isinstance(comparison, Comparison)
    assert (comparison.tracker, comparison.link) == ("OPS", "https://ops.test/torrents.php?id=7")


def test_every_row_of_a_group_read_in_full_in_order() -> None:
    files = "01 A.flac{{{1}}}|||02 B.flac{{{1}}}|||._02 B.flac{{{1}}}|||rip.log{{{1}}}|||cover.jpg{{{1}}}"
    rows = rows_of(release(), full_group(torrents=[torrent(fileList=files, fileCount=5)]))
    assert list(rows) == LABELS
    assert [(row.ours, row.theirs) for row in rows.values()] == [
        ("Trout Fishing in America", "Trout Fishing in America"),
        ("My Name Is Chicken Joe", "My Name Is Chicken Joe"),
        ("2009", "2009"),
        ("Album", "Album"),
        ("2012, Reissue", "2012, Reissue"),
        ("CD", "CD"),
        ("The Secret Mountain", "The Secret Mountain"),
        ("2-923163-50-8", "2-923163-50-8"),
        ("11", "2"),
    ]
    assert not any(row.differs for row in rows.values())
    assert all(row.reason for row in rows.values())


def test_a_search_row_holds_no_file_list_so_only_our_tracks_show() -> None:
    row = search_row(torrents=[torrent(fileCount=14)])
    assert (rows_of(release(), row)["Tracks"].ours, rows_of(release(), row)["Tracks"].theirs) == ("11", "–")


def test_with_no_tracks_on_either_side_the_row_is_left_out() -> None:
    assert list(rows_of(release(tracks={}), search_row())) == LABELS[:-1]


def test_a_cross_upload_counts_its_tracks_from_the_source_torrent() -> None:
    ours = release(track_count=12)
    del ours["tracks"]
    assert rows_of(ours, search_row())["Tracks"].ours == "12"


@pytest.mark.parametrize("shape", [search_row, full_group])
def test_the_right_group_is_not_marked(shape: Any) -> None:
    assert marked(release(), shape()) == []


def test_another_release_by_the_same_artist_is_marked_in_a_search_row() -> None:
    row = search_row(groupName="Chicken Joe Forgets Something Important", groupYear=2011, releaseType="EP")
    assert marked(release(), row) == ["Title", "Original year", "Release type"]
    assert rows_of(release(), row)["Title"].theirs == "Chicken Joe Forgets Something Important"


def test_another_release_by_the_same_artist_is_marked_in_a_group_read_in_full() -> None:
    group = full_group(
        name="Chicken Joe Forgets Something Important", year=2011, releaseType=RELEASE_TYPES["Compilation"]
    )
    assert marked(release(), group) == ["Title", "Original year", "Release type"]
    assert rows_of(release(), group)["Release type"].theirs == "Compilation"


@pytest.mark.parametrize("shape", [search_row, full_group])
def test_another_artist_is_marked(shape: Any) -> None:
    theirs = search_row(artist="Somebody Else") if shape is search_row else full_group(artists=("Somebody Else",))
    assert marked(release(), theirs) == ["Artist"]


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        ("Déjà Vu", "Deja Vu"),
        ("MY NAME IS CHICKEN JOE", "My Name is Chicken Joe"),
        ("Album - EP", "Album"),
        ("Album", "Album - EP"),
        ("Rock &amp; Roll", "Rock & Roll"),
        ("( )", "( )"),
    ],
)
def test_a_title_written_another_way_is_not_marked(ours: str, theirs: str) -> None:
    assert marked(release(title=ours), search_row(groupName=theirs)) == []


def test_a_title_of_signs_alone_that_differs_is_marked() -> None:
    assert marked(release(title="( )"), search_row(groupName="!!!")) == ["Title"]


def test_a_credit_is_read_unescaped_and_without_accents() -> None:
    ours = release(artists=[("Sigur Rós", "main"), ("Jóhann", "main")])
    assert marked(ours, search_row(artist="Sigur Ros &amp; Johann")) == []
    assert rows_of(ours, search_row(artist="Sigur Ros &amp; Johann"))["Artist"].theirs == "Sigur Ros & Johann"


def test_the_artists_of_a_group_read_in_full_match_in_any_order() -> None:
    ours = release(artists=[("Ann", "main"), ("Bob", "main")])
    assert marked(ours, full_group(artists=("Bob", "Ann"))) == []


@pytest.mark.parametrize(("ours", "theirs"), [(["The Trio"], "Trio"), (["Ann and Bob"], "Ann &amp; Bob")])
def test_an_artist_written_with_the_or_and_is_not_marked(ours: list[str], theirs: str) -> None:
    assert marked(release(artists=[(name, "main") for name in ours]), search_row(artist=theirs)) == []


@pytest.mark.parametrize(("count", "differs"), [(2, ["Artist"]), (3, []), (5, [])])
def test_various_artists_is_our_credit_from_three_artists_on(count: int, differs: list[str]) -> None:
    # A search row names three artists or more "Various Artists", whatever various_artist_threshold says of tags.
    ours = release(artists=[(name, "main") for name in "ABCDE"[:count]])
    assert marked(ours, search_row(artist="Various Artists")) == differs


def test_two_artists_of_a_search_row_match_in_any_order() -> None:
    ours = release(artists=[("Ann", "main"), ("Bob", "main")])
    assert marked(ours, search_row(artist="Bob &amp; Ann")) == []
    assert marked(ours, search_row(artist="Bob & Cid")) == ["Artist"]


@pytest.mark.parametrize(("theirs", "differs"), [(1975, []), (2017, ["Original year"])])
def test_before_the_review_only_a_group_later_than_our_files_is_another_year(theirs: int, differs: list[str]) -> None:
    # Before the review our original year is the tags' year, which a reissue's files give as their own; the release
    # type is only known after it.
    ours = release(group_year="2015", year="2015", rls_type=None, edition_title=None)
    assert marked(ours, search_row(groupYear=theirs, torrents=[])) == differs


def test_two_artists_match_in_any_order_when_one_name_holds_an_ampersand() -> None:
    ours = release(artists=[("Simon & Garfunkel", "main"), ("Bob Dylan", "main")])
    assert marked(ours, search_row(artist="Bob Dylan &amp; Simon &amp; Garfunkel")) == []


@pytest.mark.parametrize(
    ("ours", "theirs", "differs"),
    [
        (["!!!"], "!!!", []),
        (["!!!"], "†††", ["Artist"]),
        (["!!!", "???"], "??? &amp; !!!", []),
        (["!!!", "???"], "††† &amp; ***", ["Artist"]),
    ],
)
def test_artists_of_signs_alone_are_told_apart(ours: list[str], theirs: str, differs: list[str]) -> None:
    assert marked(release(artists=[(name, "main") for name in ours]), search_row(artist=theirs)) == differs


CLASSICAL = "Joseph Haydn performed by Example Quartet under Example Conductor"


@pytest.mark.parametrize(
    "artists",
    [
        [("Joseph Haydn", "composer"), ("Example Quartet", "main")],
        # No composer of ours: the performers part is what can be checked.
        [("Example Quartet", "main")],
    ],
)
def test_a_classical_credit_is_not_marked(artists: list[tuple[str, str]]) -> None:
    ours = release(artists=artists, title="String Quartets")
    assert marked(ours, search_row(artist=CLASSICAL, groupName="String Quartets")) == []


def test_a_classical_title_under_its_composer_is_not_marked() -> None:
    ours = release(artists=[("Joseph Haydn", "composer"), ("Example Quartet", "main")], title="String Quartets")
    assert marked(ours, search_row(artist=CLASSICAL, groupName="Haydn: String Quartets")) == []


def test_a_classical_credit_of_other_performers_is_marked() -> None:
    ours = release(artists=[("Joseph Haydn", "composer"), ("Another Quartet", "main")], title="String Quartets")
    assert marked(ours, search_row(artist=CLASSICAL, groupName="String Quartets")) == ["Artist"]


@pytest.mark.parametrize("missing", [None, "", 0, "0"])
def test_a_year_or_type_missing_on_one_side_is_never_a_difference(missing: Any) -> None:
    row = rows_of(release(), search_row(groupYear=missing, releaseType="Unknown" if missing else missing))
    assert (row["Original year"].theirs, row["Original year"].differs, row["Release type"].differs) == (
        "–",
        False,
        False,
    )


def test_without_our_original_year_ours_is_shown_and_not_marked() -> None:
    row = rows_of(release(group_year=None, year=2015), search_row())["Original year"]
    assert (row.ours, row.theirs, row.differs) == ("2015", "2009", False)


def test_a_row_missing_on_both_sides_is_left_out() -> None:
    ours = release(label=None, catno=None, rls_type=None, tracks={})
    theirs = search_row(releaseType=None, torrents=[torrent(remasterRecordLabel="", remasterCatalogueNumber="")])
    assert list(rows_of(ours, theirs)) == [
        "Artist",
        "Title",
        "Original year",
        "Edition (year, title)",
        "Media",
    ]


def test_with_no_edition_like_ours_their_side_says_so_and_marks_nothing() -> None:
    theirs = search_row(torrents=[torrent(media="Vinyl", remasterYear=1999, remasterRecordLabel="Another")])
    rows = rows_of(release(), theirs)
    assert rows["Edition (year, title)"].theirs == "None like yours"
    assert [rows[label].theirs for label in ("Media", "Label", "Catalogue number")] == ["–", "–", "–"]
    assert marked(release(), theirs) == []


@pytest.mark.parametrize("shape", [search_row, full_group])
def test_our_edition_in_another_format_is_still_our_edition(shape: Any) -> None:
    # The usual reason to upload into a group: its edition is there, in formats other than ours.
    held = [torrent(encoding="24bit Lossless"), torrent(format="MP3", encoding="320")]
    theirs = shape(torrents=held)
    rows = rows_of(release(), theirs)
    assert [rows[label].theirs for label in ("Edition (year, title)", "Media", "Label")] == [
        "2012, Reissue",
        "CD",
        "The Secret Mountain",
    ]


def test_another_label_in_our_edition_is_shown_and_not_marked() -> None:
    theirs = search_row(torrents=[torrent(remasterRecordLabel="Another &amp; Co", remasterCatalogueNumber="X-1")])
    rows = rows_of(release(), theirs)
    assert (rows["Label"].theirs, rows["Catalogue number"].theirs) == ("Another & Co", "X-1")
    assert not rows["Label"].differs and not rows["Catalogue number"].differs


def test_two_torrents_of_our_edition_name_each_value_once() -> None:
    theirs = search_row(
        torrents=[
            torrent(id=1),
            torrent(id=2, remasterCatalogueNumber="2 923163 50 8"),
            torrent(id=3, remasterRecordLabel="Another", remasterCatalogueNumber="X-1"),
        ]
    )
    rows = rows_of(release(), theirs)
    assert rows["Label"].theirs == "The Secret Mountain; Another"
    assert rows["Catalogue number"].theirs == "2-923163-50-8; X-1"


def test_an_original_release_takes_the_groups_year_label_and_catalogue_number() -> None:
    original = torrent(
        remastered=False, remasterYear=0, remasterTitle="", remasterRecordLabel="", remasterCatalogueNumber=""
    )
    group = full_group(torrents=[original], recordLabel="First Label", catalogueNumber="FL-1")
    rows = rows_of(release(year=2009, edition_title=None), group)
    assert [rows[label].theirs for label in ("Edition (year, title)", "Label", "Catalogue number")] == [
        "2009",
        "First Label",
        "FL-1",
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"artist": None, "groupName": None, "groupYear": None, "releaseType": ["x"]},
        {"torrents": [None]},
        {"torrents": "rubbish"},
        {"torrents": [torrent(remasterTitle=5, fileList=7)]},
    ],
)
def test_an_unreadable_row_leaves_the_others(changes: dict[str, Any]) -> None:
    rows = rows_of(release(), search_row(**changes))
    assert rows["Artist"].ours == "Trout Fishing in America"
    assert not any(row.differs for row in rows.values())


def test_an_unreadable_group_read_in_full_and_a_tracker_without_release_types() -> None:
    site: Any = SimpleNamespace(site_string="RED", base_url="https://red.test")
    group = full_group()
    group["group"]["musicInfo"] = None
    rows = rows_of(release(), group, site)
    assert rows["Release type"].theirs == "–"
    assert rows["Title"].theirs == "My Name Is Chicken Joe"


def test_the_release_type_name_the_tracker_sends_is_read() -> None:
    assert rows_of(release(), full_group(releaseType=999, releaseTypeName="Album"))["Release type"].theirs == "Album"


def test_without_a_release_there_is_nothing_to_compare() -> None:
    assert compare_with_group(None, search_row(), SITE) is None


def test_the_terminal_asks_as_before_and_a_difference_leaves_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    wrong = search_row(groupName="Chicken Joe Forgets Something Important", groupYear=2011, torrents=[])

    async def site() -> bool:
        return await dupe_checker._confirm_group_id(SITE, 7, [wrong], release=release())

    result, terminal, described = ask(monkeypatch, site, ["y"])

    assert result is True
    assert terminal.calls == [
        prompt_call(
            "\nAre you sure you would you like to upload this torrent to this group? [Y]es, [n]ew group, [a]bort, "
            "[d]elete music folder",
            "Y",
        )
    ]
    options = described.options[0]
    assert options is not None and options.comparison is not None
    assert [row.label for row in options.comparison.rows if row.differs] == ["Title", "Original year"]


def test_a_cross_uploads_question_compares_the_source_torrents_release(monkeypatch, dirs) -> None:  # noqa: F811
    album = _album(dirs.downloads / FOLDER)
    asked: list[Comparison] = []
    terminal_prompt = interaction.TerminalInteraction.prompt

    async def keep(self: interaction.TerminalInteraction, text: str, **kwargs: Any) -> Any:
        if (options := kwargs.get("options")) is not None and options.comparison is not None:
            asked.append(options.comparison)
        return await terminal_prompt(self, text, **kwargs)

    monkeypatch.setattr(interaction.TerminalInteraction, "prompt", keep)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album)(source, target)
        target.results = [_result([])]

    # Pick the group, then abort at "upload to this group?".
    run = _cross_upload(monkeypatch, dirs, [str(TORRENT_ID), "-yyy"], input="1\na\n", prepare=prepare)

    (comparison,) = asked
    rows = {row.label: row for row in comparison.rows}
    assert (rows["Release type"].ours, rows["Tracks"].ours) == ("Album", "2")
    assert [row.label for row in comparison.rows if row.differs] == []
    assert run.target.posts() == []
