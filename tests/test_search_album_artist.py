"""The metadata search uses a matching single-name ALBUMARTIST when a release has more than three main artists."""

from functools import partial
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from salmon.tagger import metadata as metadata_mod


def _searchstrs_sent(monkeypatch, tags: dict[str, Any], rls_data: dict[str, Any], **kwargs: Any) -> list[str]:
    sent: dict[str, Any] = {}

    async def search(searchstrs: list[str], **search_kwargs: Any) -> dict[str, Any]:
        sent["searchstrs"] = searchstrs
        return {}

    async def pick(*_args: Any) -> tuple[dict[str, Any], None]:
        return {}, None

    monkeypatch.setattr(metadata_mod, "run_metasearch", search)
    monkeypatch.setattr(metadata_mod, "pick_metadata", pick)
    anyio.run(partial(metadata_mod.get_metadata, "/nowhere", tags, rls_data, **kwargs))
    return sent["searchstrs"]


ARTISTS = [
    ("Black Virus", "main"),
    ("EMBER SIDHU", "main"),
    ("Gill Machhrai", "main"),
    ("Rony Ajnali", "main"),
    ("Tanishq Kaur", "main"),
]


def test_album_artist_is_searched_with_the_album(monkeypatch) -> None:
    tags = {
        "01.flac": SimpleNamespace(
            albumartist="EMBER SIDHU",
            artist=["Black Virus", "EMBER SIDHU", "Gill Machhrai", "Rony Ajnali", "Tanishq Kaur"],
            album="Bellicose",
            date="2023",
        )
    }
    rls_data = {"artists": ARTISTS, "title": "Bellicose"}

    searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data)

    assert searchstrs == ["ember sidhu bellicose"]


def test_without_album_artist_the_track_artists_are_searched_as_before(monkeypatch) -> None:
    tags = {"01.flac": SimpleNamespace(albumartist=None, artist=["Artist A", "Artist B"], album="Album", date=None)}
    rls_data = {"artists": [("Artist A", "main"), ("Artist B", "main")], "title": "Album"}

    searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data)

    assert searchstrs == ["artist a album", "artist b album"]


@pytest.mark.parametrize("artist_count", [2, 3])
def test_two_or_three_artists_keep_one_search_per_artist_when_album_artist_matches(
    monkeypatch, artist_count: int
) -> None:
    names = ["Artist A", "Artist B", "Artist C"][:artist_count]
    tags = {"01.flac": SimpleNamespace(albumartist="Artist A", artist=names, album="Album")}
    rls_data = {"artists": [(name, "main") for name in names], "title": "Album"}

    searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data)

    assert searchstrs == [f"{name.lower()} album" for name in names]


@pytest.mark.parametrize(
    "album_artist",
    [
        "Artist A & Artist B",
        ["Artist A", "Artist B"],
        "Artist A feat. Artist B",
        "Label Name",
        "Various Artists",
    ],
)
def test_album_artist_must_be_a_single_main_artist_for_four_or_more_artists(monkeypatch, album_artist) -> None:
    tags = {"01.flac": SimpleNamespace(albumartist=album_artist, artist=["Artist A"], album="Album")}
    rls_data = {
        "artists": [("Artist A", "main"), ("Artist B", "main"), ("Artist C", "main"), ("Artist D", "main")],
        "title": "Album",
    }

    searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data)

    assert searchstrs == ["album"]


def test_joined_album_artist_does_not_match_single_main_artist_with_same_letters(monkeypatch) -> None:
    rls_data = {
        "artists": [("Ann Lee", "main"), ("Artist B", "main"), ("Artist C", "main"), ("Artist D", "main")],
        "title": "Album",
    }

    for album_artist in (["Ann", "Lee"], "Ann; Lee", "Ann & Lee", "Ann, Lee", "Ann / Lee"):
        tags = {"01.flac": SimpleNamespace(albumartist=album_artist, artist=["Ann Lee"], album="Album")}
        searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data)
        assert searchstrs == ["album"]

    for album_artist in ("Ann Lee", "Ann-Lee"):
        tags = {"01.flac": SimpleNamespace(albumartist=album_artist, artist=["Ann Lee"], album="Album")}
        searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data)
        assert searchstrs == ["ann lee album"]


def test_punctuation_only_album_artist_does_not_match_punctuation_only_main_artist(monkeypatch) -> None:
    tags = {"01.flac": SimpleNamespace(albumartist="???", artist=["!!!"], album="Album")}
    rls_data = {
        "artists": [("!!!", "main"), ("Artist B", "main"), ("Artist C", "main"), ("Artist D", "main")],
        "title": "Album",
    }

    searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data)

    assert searchstrs == ["album"]


def test_overwrite_ignores_the_album_artist_like_the_other_tag_artists(monkeypatch) -> None:
    tags = {"01.flac": SimpleNamespace(albumartist="EMBER SIDHU", artist=["EMBER SIDHU"], album="Bellicose")}
    rls_data = {"artists": ARTISTS, "title": "Bellicose"}

    searchstrs = _searchstrs_sent(monkeypatch, tags, rls_data, overwrite=True)

    assert searchstrs == ["bellicose"]
