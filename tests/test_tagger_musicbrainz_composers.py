"""A composer's name on a classical MusicBrainz release: the Latin-alphabet name RED's composer tag asks for (#1136),
chosen from the artist's aliases. The credits themselves: tests/test_tagger_musicbrainz_credits.py.
"""

import json
from collections.abc import Iterator
from typing import Any

import anyio
import pytest
from helpers.musicbrainz import FakeMusicBrainz, serving_musicbrainz

from salmon.sources import musicbrainz
from salmon.tagger.sources.musicbrainz import ALIASES, Scraper
from salmon.tagger.sources.musicbrainz_credits import composer_name, composer_names, track_credits, unaliased_composers


def _alias(name: str, locale: str | None, primary: bool = False) -> dict:
    return {"name": name, "sort-name": name, "type": "Artist name", "locale": locale, "primary": primary}


# The artist https://musicbrainz.org/artist/9ddd7abc-9e1b-471d-8031-583bc6bc8be9 and four of its 94 aliases.
TCHAIKOVSKY = {"id": "9ddd7abc", "name": "Пётр Ильич Чайковский"}
TCHAIKOVSKY_ALIASES = [
    _alias("Peter I. Tschaikowsky", "en"),
    _alias("Peter Tchaikovsky", "en"),
    _alias("Tchaikovsky", "en"),
    _alias("Pyotr Ilyich Tchaikovsky", "en", primary=True),
    _alias("Piotr Czajkowski", "pl", primary=True),
    _alias("彼得·伊里奇·柴可夫斯基", "zh", primary=True),
]
# https://musicbrainz.org/artist/fd14da1b-3c2d-4cc8-9ca6-fc8c62ce6988: his own name is Latin, in Hungarian order.
BARTOK = {"id": "fd14da1b", "name": "Bartók Béla"}
BARTOK_ALIASES = [_alias("Bartók Béla", "hu", primary=True), _alias("Béla Bartók", "en", primary=True)]


def test_a_composers_name_is_their_english_primary_alias() -> None:
    assert composer_name(TCHAIKOVSKY, TCHAIKOVSKY_ALIASES) == ("Pyotr Ilyich Tchaikovsky", "the primary English alias")


def test_a_latin_own_name_is_not_kept_over_the_english_primary_alias() -> None:
    assert composer_name(BARTOK, BARTOK_ALIASES)[0] == "Béla Bartók"


def test_with_no_primary_english_alias_the_longest_english_one_is_the_name() -> None:
    aliases = [
        _alias("Tchaikovsky", "en"),
        _alias("Peter Ilyich Tchaikovsky", "en"),
        _alias("Peter Tchaikovsky", "en_GB"),
    ]

    assert composer_name(TCHAIKOVSKY, aliases) == ("Peter Ilyich Tchaikovsky", "the longest English alias")


@pytest.mark.parametrize(
    "retired",
    [{"ended": True}, {"ended": True, "end": "1996"}, {"end-date": "1996"}],
    ids=["lookup-undated", "lookup-dated", "search-dated"],
)
def test_a_retired_english_alias_is_passed_over_for_a_current_one(retired: dict) -> None:
    aliases = [{**_alias("Peter Ilyich Tchaikovsky", "en"), **retired}, _alias("Peter Tchaikovsky", "en")]

    assert composer_name(TCHAIKOVSKY, aliases)[0] == "Peter Tchaikovsky"


def test_with_no_english_alias_a_latin_own_name_is_kept() -> None:
    assert composer_name({"id": "x", "name": "Béla Bartók"}, [_alias("バルトーク・ベーラ", "ja", primary=True)]) == (
        "Béla Bartók",
        "the artist's own name, in Latin letters",
    )


def test_an_english_alias_in_another_alphabet_is_not_a_name() -> None:
    cyrillic = _alias("Пётр Чайковский", "en", primary=True)

    assert composer_name(TCHAIKOVSKY, [cyrillic, _alias("Peter Tchaikovsky", "en")])[0] == "Peter Tchaikovsky"
    assert composer_name(TCHAIKOVSKY, [cyrillic])[0] is None


def _performance(*composers: dict) -> dict:
    return {
        "type": "performance",
        "target-type": "work",
        "work": {
            "id": "w",
            "title": "Work",
            "relations": [{"type": "composer", "attributes": [], "target-credit": "", "artist": c} for c in composers],
        },
    }


def _release(*recordings: dict, credit_artists: tuple[dict, ...] = ()) -> dict:
    tracks = [
        {
            "number": str(number),
            "title": "T",
            "artist-credit": [{"name": a["name"], "artist": a} for a in credit_artists],
            "recording": {"title": "T", "artist-credit": [], "relations": recording.get("relations", [])},
        }
        for number, recording in enumerate(recordings, 1)
    ]
    return {"media": [{"position": 1, "tracks": tracks}]}


def test_the_composers_still_without_aliases_are_those_the_release_gives_none_for() -> None:
    # Aliases come on an artist's credits only: Bartók's is in the track's credit, Tchaikovsky's work relation has none.
    bartok = {**BARTOK, "aliases": BARTOK_ALIASES}
    release = _release(
        {"relations": [_performance(BARTOK, TCHAIKOVSKY)]},
        {"relations": [_performance(TCHAIKOVSKY)]},
        credit_artists=(bartok,),
    )

    assert unaliased_composers(release) == ["9ddd7abc"]


def test_each_composer_has_a_name_from_the_aliases_the_release_or_the_lookup_gave() -> None:
    bartok = {**BARTOK, "aliases": BARTOK_ALIASES}
    release = _release({"relations": [_performance(BARTOK, TCHAIKOVSKY)]}, credit_artists=(bartok,))

    names = composer_names(release, {"9ddd7abc": TCHAIKOVSKY_ALIASES})

    assert names == {"fd14da1b": "Béla Bartók", "9ddd7abc": "Pyotr Ilyich Tchaikovsky"}


def test_a_composer_the_lookup_did_not_answer_for_is_named_as_their_own_name_allows() -> None:
    release = _release({"relations": [_performance(TCHAIKOVSKY, {"id": "latin", "name": "Béla Bartók"})]})

    assert composer_names(release, {}) == {"9ddd7abc": None, "latin": "Béla Bartók"}


def test_a_composer_with_no_name_is_left_out_of_the_credits() -> None:
    recording = {
        "title": "T",
        "artist-credit": [{"name": "Orchestra", "joinphrase": "", "artist": {"name": "Orchestra"}}],
        "relations": [_performance(TCHAIKOVSKY, BARTOK)],
    }

    artists, _ = track_credits(recording, classical=True, named={"9ddd7abc": None, "fd14da1b": "Béla Bartók"})

    assert artists == [("Orchestra", "main"), ("Béla Bartók", "composer")]


@pytest.mark.parametrize("aliases", [[], [_alias("Чайковский", "ru", primary=True)], [_alias("Tchaikovsky", "fr")]])
def test_a_composer_with_no_english_alias_and_a_name_in_another_alphabet_has_no_name(aliases: list[dict]) -> None:
    name, reason = composer_name(TCHAIKOVSKY, aliases)

    assert name is None
    assert reason


def test_artists_who_share_a_name_are_each_named_as_themselves() -> None:
    player, first, second = ({"id": i, "name": "Александр"} for i in ("player", "first", "second"))
    recording = {
        "title": "T",
        "artist-credit": [{"name": "Александр", "joinphrase": "", "artist": player}],
        "relations": [_performance(first, second)],
    }

    artists, _ = track_credits(recording, classical=True, named={"first": "Alexander", "second": "Alexandre"})

    assert artists == [("Александр", "main"), ("Alexander", "composer"), ("Alexandre", "composer")]


def _credit(name: str, artist_id: str, credited: str | None = None) -> dict:
    return {"name": credited or name, "joinphrase": "", "artist": {"id": artist_id, "name": name}}


def test_a_composer_does_not_take_the_credited_name_of_an_artist_with_their_english_name() -> None:
    recording = {
        "title": "T",
        "artist-credit": [_credit("Alexander", "player", "Alex B")],
        "relations": [_performance({"id": "writer", "name": "Александр"})],
    }

    artists, variations = track_credits(recording, classical=True, named={"writer": "Alexander"})

    assert artists == [("Alexander", "main"), ("Alexander", "composer")]
    assert variations == [{"name": "Alexander", "role": "main", "anv": "Alex B"}]


@pytest.mark.parametrize("other", ["Alexander", "Алехандр"], ids=["their-own-name", "a-composers-english-name"])
def test_two_performers_are_not_renamed_into_one(other: str) -> None:
    writer, second = {"id": "writer", "name": "Александр"}, {"id": "other", "name": other}
    recording = {
        "title": "T",
        "artist-credit": [_credit(other, "other"), _credit("Александр", "writer")],
        "relations": [_performance(writer, second) if other != "Alexander" else _performance(writer)],
    }

    artists, _ = track_credits(recording, classical=True, named={"writer": "Alexander", "other": "Alexander"})

    assert artists == [(other, "main"), ("Александр", "main"), ("Alexander", "composer")]


@pytest.mark.parametrize(
    "junk", [None, "Tchaikovsky", {"locale": "en"}, {"name": None, "locale": "en"}, {"name": "T", "locale": 1}]
)
def test_an_alias_that_is_not_what_musicbrainz_sends_is_passed_over(junk: Any) -> None:
    assert composer_name(TCHAIKOVSKY, [junk, _alias("Peter Tchaikovsky", "en")])[0] == "Peter Tchaikovsky"


def test_aliases_that_are_no_list_name_nobody(server: FakeMusicBrainz, monkeypatch: pytest.MonkeyPatch) -> None:
    server.body = json.dumps({"artists": [{"id": TCHAIKOVSKY["id"], "aliases": 1}]})

    release = _fetched(monkeypatch, _classical(TCHAIKOVSKY))

    assert composer_names(release, release[ALIASES]) == {TCHAIKOVSKY["id"]: None}


@pytest.mark.parametrize("nobody", ["[traditional]", "[unknown]", "[anonymous]"])
def test_a_special_purpose_artist_is_not_a_composer(nobody: str) -> None:
    release = _classical({"id": "special", "name": nobody})
    recording = release["media"][0]["tracks"][0]["recording"]

    assert unaliased_composers(release) == []
    assert track_credits(recording, classical=True)[0] == []


def _parsed(release: dict[str, Any]) -> list[list[tuple[str, str]]]:
    tracks = anyio.run(Scraper().parse_tracks, release)
    return [track["artists"] for track in tracks["1"].values()]


def test_a_composer_who_performs_has_one_name_on_every_track_of_the_release() -> None:
    writer = {"id": "writer", "name": "坂本龍一", "aliases": [_alias("Ryuichi Sakamoto", "en", primary=True)]}
    credit = [_credit("坂本龍一", "writer")]
    release = {**_classical(writer), **_release({"relations": [_performance(writer)]}, {})}
    for track in release["media"][0]["tracks"]:
        track["recording"]["artist-credit"] = credit

    first, second = _parsed(release)

    assert first == [("Ryuichi Sakamoto", "main"), ("Ryuichi Sakamoto", "composer")]
    assert second == [("Ryuichi Sakamoto", "main")]


@pytest.mark.parametrize(
    ("name", "looked_up", "warning"),
    [
        ("Bartók Béla", {}, "could not be looked up: credited as Bartók Béla"),
        ("Bartók Béla", {"writer": []}, None),
        ("Чайковский", {}, "the lookup may have failed"),
        ("Чайковский", {"writer": []}, "in no Latin-alphabet form"),
    ],
    ids=["unanswered-latin", "answered-latin", "unanswered-other", "answered-other"],
)
def test_a_composer_whose_alias_lookup_went_unanswered_is_said(
    capsys: pytest.CaptureFixture[str], name: str, looked_up: dict, warning: str | None
) -> None:
    _parsed({**_classical({"id": "writer", "name": name}), ALIASES: looked_up})

    said = capsys.readouterr().out
    assert warning in said if warning else said == ""


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeMusicBrainz]:
    with serving_musicbrainz(monkeypatch) as fake:
        yield fake


def _fetched(monkeypatch: pytest.MonkeyPatch, release: dict[str, Any]) -> dict[str, Any]:
    """What the tagger's fetch_data returns for this release, MusicBrainz's release answer stubbed and its artist
    search left to the fake server."""

    async def _answer(self: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return release

    monkeypatch.setattr(musicbrainz.MusicBrainzBase, "fetch_data", _answer)
    return anyio.run(Scraper().fetch_data, "https://musicbrainz.org/release/x")


def _classical(*composers: dict, genre: str = "classical") -> dict[str, Any]:
    return {**_release({"relations": [_performance(*composers)]}), "release-group": {"genres": [{"name": genre}]}}


def test_the_aliases_of_a_classical_releases_composers_are_looked_up_in_one_search(
    server: FakeMusicBrainz, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.body = json.dumps({"artists": [{"id": TCHAIKOVSKY["id"], "aliases": TCHAIKOVSKY_ALIASES}]})

    release = _fetched(monkeypatch, _classical(TCHAIKOVSKY))

    assert release[ALIASES] == {TCHAIKOVSKY["id"]: TCHAIKOVSKY_ALIASES}
    [(path, query, _headers)] = server.requests
    assert (path, query["query"]) == ("/ws/2/artist", f"arid:({TCHAIKOVSKY['id']})")


def test_a_release_that_is_not_classical_has_no_alias_search(
    server: FakeMusicBrainz, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _fetched(monkeypatch, _classical(TCHAIKOVSKY, genre="hip hop"))

    assert release[ALIASES] == {}
    assert server.requests == []


def test_composers_whose_aliases_the_release_gives_have_no_alias_search(
    server: FakeMusicBrainz, monkeypatch: pytest.MonkeyPatch
) -> None:
    bartok = {**BARTOK, "aliases": BARTOK_ALIASES}
    release = {**_classical(BARTOK), **_release({"relations": [_performance(BARTOK)]}, credit_artists=(bartok,))}
    release["release-group"] = {"genres": [{"name": "classical"}]}

    fetched = _fetched(monkeypatch, release)

    assert fetched[ALIASES] == {}
    assert server.requests == []


def test_a_failed_alias_search_leaves_the_release_whole(
    server: FakeMusicBrainz, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.status = [404]

    release = _fetched(monkeypatch, _classical(TCHAIKOVSKY))

    assert release[ALIASES] == {}
    assert release["media"]


def test_a_composer_is_credited_under_their_latin_name_from_the_looked_up_aliases(
    capsys: pytest.CaptureFixture[str],
) -> None:
    release = _classical(TCHAIKOVSKY, BARTOK)
    release[ALIASES] = {TCHAIKOVSKY["id"]: TCHAIKOVSKY_ALIASES, BARTOK["id"]: BARTOK_ALIASES}

    tracks = anyio.run(Scraper().parse_tracks, release)

    assert tracks["1"]["1"]["artists"] == [("Pyotr Ilyich Tchaikovsky", "composer"), ("Béla Bartók", "composer")]
    said = capsys.readouterr().out
    assert said == ""


def test_a_composer_with_no_latin_name_is_left_out_and_the_uploader_told(capsys: pytest.CaptureFixture[str]) -> None:
    release = _classical(TCHAIKOVSKY)
    release[ALIASES] = {TCHAIKOVSKY["id"]: [_alias("Чайковский", "ru", primary=True)]}

    tracks = anyio.run(Scraper().parse_tracks, release)

    assert tracks["1"]["1"]["artists"] == []
    out = capsys.readouterr().out
    assert "Пётр Ильич Чайковский" in out
    assert "no Latin-alphabet" in out


def test_a_composer_whose_aliases_were_not_found_is_not_said_to_have_no_latin_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # The search failed, or was capped, or MusicBrainz's index lagged: a retry may find them.
    release = _classical(TCHAIKOVSKY)
    release[ALIASES] = {}

    anyio.run(Scraper().parse_tracks, release)

    out = capsys.readouterr().out
    assert "Пётр Ильич Чайковский" in out
    assert "no Latin-alphabet" not in out
    assert "aliases" in out


@pytest.mark.parametrize(
    "genres",
    [["minimalism", "contemporary classical"], ["early music"], ["oratorio"], ["lied", "art song"]],
)
def test_a_release_with_only_musicbrainzs_narrower_classical_genres_is_classical(genres: list[str]) -> None:
    release = _classical(TCHAIKOVSKY)
    release["release-group"] = {"genres": [{"name": genre} for genre in genres]}
    release[ALIASES] = {TCHAIKOVSKY["id"]: TCHAIKOVSKY_ALIASES}

    tracks = anyio.run(Scraper().parse_tracks, release)

    assert ("Pyotr Ilyich Tchaikovsky", "composer") in tracks["1"]["1"]["artists"]


@pytest.mark.parametrize("genres", [["baroque pop", "chamber pop"], ["rock opera"], ["hip hop"], ["symphonic metal"]])
def test_a_release_with_a_classical_sounding_genre_that_is_not_one_is_not_classical(genres: list[str]) -> None:
    release = _classical(TCHAIKOVSKY)
    release["release-group"] = {"genres": [{"name": genre} for genre in genres]}

    tracks = anyio.run(Scraper().parse_tracks, release)

    assert tracks["1"]["1"]["artists"] == []


def test_a_composer_who_also_performs_has_one_name_for_all_they_do() -> None:
    # Bartók at the piano: his artist name is "Bartók Béla", the recording credits him "Béla Bartók".
    credit = {"name": "Béla Bartók", "joinphrase": "", "artist": {**BARTOK, "aliases": BARTOK_ALIASES}}
    recording = {
        "title": "T",
        "artist-credit": [credit],
        "relations": [
            {
                "type": "instrument",
                "target-type": "artist",
                "attributes": ["piano"],
                "target-credit": "",
                "artist": BARTOK,
            },
            _performance(BARTOK),
        ],
    }

    artists, variations = track_credits(recording, classical=True, named={"fd14da1b": "Béla Bartók"})

    assert artists == [("Béla Bartók", "main"), ("Béla Bartók", "composer")]
    assert variations == []


def test_a_renamed_composer_keeps_the_name_their_relation_credits() -> None:
    orchestra = {"name": "Orchestra", "joinphrase": "", "artist": {"id": "o", "name": "Orchestra"}}
    conductor = {"type": "conductor", "target-type": "artist", "attributes": [], "target-credit": "B. Bartók"}
    recording = {
        "title": "T",
        "artist-credit": [orchestra],
        "relations": [{**conductor, "artist": BARTOK}, _performance(BARTOK)],
    }

    _, variations = track_credits(recording, classical=True, named={"fd14da1b": "Béla Bartók"})

    assert variations == [{"name": "Béla Bartók", "role": "conductor", "anv": "B. Bartók"}]


def test_a_composer_with_no_looked_up_name_is_named_from_the_aliases_on_their_own_artist() -> None:
    rachmaninov = {
        "id": "r",
        "name": "Сергей Васильевич Рахманинов",
        "aliases": [_alias("Sergei Rachmaninoff", "en", True)],
    }
    recording = {"title": "T", "artist-credit": [], "relations": [_performance(rachmaninov, TCHAIKOVSKY)]}

    artists, _ = track_credits(recording, classical=True)

    assert artists == [("Sergei Rachmaninoff", "composer")]


@pytest.mark.parametrize("aliases", [[("Czech", "en_GB"), ("English", "en")], [("English", "en"), ("Czech", "en_GB")]])
def test_the_primary_alias_for_exactly_en_wins_whatever_the_order(aliases: list[tuple[str, str]]) -> None:
    assert composer_name(TCHAIKOVSKY, [_alias(name, locale, primary=True) for name, locale in aliases])[0] == "English"


def test_the_longest_english_alias_is_an_artist_name_that_has_not_ended() -> None:
    aliases = [
        _alias("Sergei Prokofiev", "en"),
        {**_alias("Sergei Sergeyevich Prokofiev", "en"), "type": "Legal name"},
        {**_alias("S. S. Prokofiev (old)", "en"), "ended": True},
    ]

    assert composer_name({"id": "p", "name": "Сергей Прокофьев"}, aliases)[0] == "Sergei Prokofiev"


def test_a_modifier_letter_does_not_make_a_latin_name_not_latin() -> None:
    assert composer_name({"id": "s", "name": "Saʿid"}, [])[0] == "Saʿid"
