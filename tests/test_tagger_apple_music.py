import anyio
import pytest
from helpers.tagger_combine import make_tracks

from salmon.common.credits import ScrapedClaim
from salmon.sources.apple_music import AppleMusicBase
from salmon.tagger.combine import combine_metadatas
from salmon.tagger.pre_data import parse_artists
from salmon.tagger.sources.apple_music import Scraper, _decide_artists
from salmon.tagger.sources.base import generate_artists


def release(tracks: dict) -> dict:
    return {
        "artists": [],
        "title": "An Album",
        "group_year": "2026",
        "year": "2026",
        "date": None,
        "edition_title": None,
        "label": None,
        "catno": None,
        "rls_type": "Album",
        "genres": [],
        "source": "WEB",
        "cover": None,
        "upc": None,
        "comment": None,
        "urls": [],
        "tracks": tracks,
    }


def soup(artist_names: list[str], title: str = "A Track", include_artists: bool = True) -> dict:
    """Build an amp-api shaped soup, with the artists one by one as Apple includes them."""
    artists = [{"type": "artists", "id": f"a{i}", "attributes": {"name": name}} for i, name in enumerate(artist_names)]
    track: dict = {
        "type": "songs",
        "attributes": {
            "name": title,
            "artistName": " & ".join(artist_names),
            "trackNumber": 1,
            "discNumber": 1,
        },
    }
    if include_artists:
        track["relationships"] = {"artists": {"data": artists}}
    return {"album": {"name": "An Album"}, "tracks": [track]}


def test_included_artists_become_distinct_credits_in_apples_order() -> None:
    tracks = anyio.run(Scraper().parse_tracks, soup(["Archie Hamilton", "US Two"]))

    assert tracks["1"][1]["artists"] == [("Archie Hamilton", "main"), ("US Two", "main")]


def test_three_artists_from_a_real_amp_api_response() -> None:
    # 6804372253 ("Mrignaini"): the display string puts the names in one order, Apple's artists in another.
    s = soup(["Sahil Singh", "RYDM", "KAUSHIK"], title="Mrignaini")
    s["tracks"][0]["attributes"]["artistName"] = "Sahil Singh, RYDM & KAUSHIK"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Sahil Singh", "main"), ("RYDM", "main"), ("KAUSHIK", "main")]


@pytest.mark.parametrize(
    "name",
    ["Simon & Garfunkel", "Earth, Wind & Fire", "Tyler, The Creator", "Kool & The Gang", "AC/DC"],
)
def test_an_artist_whose_name_holds_a_separator_stays_whole(name: str) -> None:
    tracks = anyio.run(Scraper().parse_tracks, soup([name]))

    assert tracks["1"][1]["artists"] == [(name, "main")]


def test_a_null_relationship_artist_name_is_ignored() -> None:
    s = soup(["Main"])
    s["tracks"][0]["relationships"]["artists"]["data"].append(
        {"type": "artists", "id": "a2", "attributes": {"name": None}}
    )

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main", "main")]


def test_a_display_string_without_included_artists_is_kept_whole() -> None:
    tracks = anyio.run(Scraper().parse_tracks, soup(["Archie Hamilton", "US Two"], include_artists=False))

    assert tracks["1"][1]["artists"] == [("Archie Hamilton & US Two", "main")]


def test_distinct_credits_reach_the_release_artist_list() -> None:
    # scrape_release derives the release's artists from its tracks; distinct credits must survive that step.
    tracks = anyio.run(Scraper().parse_tracks, soup(["Archie Hamilton", "US Two"]))
    artists, _tracks = generate_artists(tracks)

    assert artists == [("Archie Hamilton", "main"), ("US Two", "main")]


def test_a_whole_name_on_another_track_does_not_join_two_explicit_artists() -> None:
    # The bad-split repair would join "A" + "B" into "AB" on the first track. Apple states each artist
    # separately, so the two real artists must survive generate_artists.
    first = soup(["A", "B"], title="First")
    second = soup(["AB"], title="Second")
    second["tracks"][0]["attributes"]["trackNumber"] = 2
    tracks = anyio.run(Scraper().parse_tracks, {"tracks": first["tracks"] + second["tracks"]})

    artists, tracks = generate_artists(tracks)

    assert tracks is not None
    assert artists == [("A", "main"), ("B", "main"), ("AB", "main")]
    assert tracks["1"][1]["artists"] == [("A", "main"), ("B", "main")]
    assert tracks["1"][1]["explicit_main_artists"] is True


def test_exemption_survives_repeated_generate_artists_passes() -> None:
    # The marker must remain readable if the parse-level repair is invoked again before the merge.
    first = soup(["A", "B"], title="First")
    second = soup(["AB"], title="Second")
    second["tracks"][0]["attributes"]["trackNumber"] = 2
    tracks = anyio.run(Scraper().parse_tracks, {"tracks": first["tracks"] + second["tracks"]})

    artists, tracks = generate_artists(tracks)
    for _ in range(2):
        artists, tracks = generate_artists(tracks)

    assert tracks is not None
    assert artists == [("A", "main"), ("B", "main"), ("AB", "main")]
    assert tracks["1"][1]["artists"] == [("A", "main"), ("B", "main")]


def test_title_guests_are_repaired_even_when_mains_are_explicit() -> None:
    # Only relationship-derived mains are exempt. A title's "feat. Simon & Garfunkel" is free text and
    # must rejoin when another track credits that whole name.
    first = soup(["X"], title="Song (feat. Simon & Garfunkel)")
    second = soup(["Simon & Garfunkel"], title="Other")
    second["tracks"][0]["attributes"]["trackNumber"] = 2

    tracks = anyio.run(Scraper().parse_tracks, {"tracks": first["tracks"] + second["tracks"]})
    _artists, tracks = generate_artists(tracks)

    assert tracks is not None
    assert tracks["1"][1]["artists"] == [("X", "main"), ("Simon & Garfunkel", "guest")]
    assert tracks["1"][2]["artists"] == [("Simon & Garfunkel", "main")]


def test_a_featured_artist_in_the_relationship_is_a_guest_not_a_main() -> None:
    # Apple can list a song's featured artist alongside its main artists. The title says who is a guest.
    s = soup(["A", "X"], title="Song (feat. X)")
    s["tracks"][0]["attributes"]["artistName"] = "A feat. X"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("A", "main"), ("X", "guest")]
    assert tracks["1"][1]["explicit_main_artists"] is True


def test_a_featured_artist_with_a_separator_in_the_relationship_stays_a_single_guest() -> None:
    # "Simon & Garfunkel" in the relationship and title's feat. clause must stay one guest, not be split
    # or promoted to a main credit.
    s = soup(["Main", "Simon & Garfunkel"], title="Song (feat. Simon & Garfunkel)")
    s["tracks"][0]["attributes"]["artistName"] = "Main feat. Simon & Garfunkel"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main", "main"), ("Simon & Garfunkel", "guest")]
    assert tracks["1"][1]["explicit_main_artists"] is True


def test_a_featured_artist_with_a_separator_beside_another_guest_keeps_both() -> None:
    s = soup(["Main", "Simon & Garfunkel"], title="Song (feat. Guest A & Simon & Garfunkel)")
    s["tracks"][0]["attributes"]["artistName"] = "Main"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [
        ("Main", "main"),
        ("Guest A", "guest"),
        ("Simon & Garfunkel", "guest"),
    ]


def test_a_main_artist_name_inside_a_longer_guest_name_stays_main() -> None:
    # "John" in relationships must not match inside "John Smith" in the title's feat. clause.
    s = soup(["Main", "John"], title="Song (feat. John Smith)")
    s["tracks"][0]["attributes"]["artistName"] = "Main & John"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main", "main"), ("John", "main"), ("John Smith", "guest")]
    assert tracks["1"][1]["explicit_main_artists"] is True


@pytest.mark.parametrize("joiner", ["feat.", "ft.", "featuring"])
def test_guests_named_only_in_the_display_string_become_guests(joiner: str) -> None:
    s = soup(["A One", "X Two"], title="Song")
    s["tracks"][0]["attributes"]["artistName"] = f"A One {joiner} X Two"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("A One", "main"), ("X Two", "guest")]
    assert tracks["1"][1]["explicit_main_artists"] is True


def test_unlinked_guest_in_display_string_falls_back_to_whole_string() -> None:
    s = soup(["A One"], title="Song")
    s["tracks"][0]["attributes"]["artistName"] = "A One feat. X Two"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("A One feat. X Two", "main")]
    assert "explicit_main_artists" not in tracks["1"][1]


def test_extra_display_string_guest_beside_title_guest_becomes_guest() -> None:
    s = soup(["A One", "Guest 1", "Guest 2"], title="Song (feat. Guest 1)")
    s["tracks"][0]["attributes"]["artistName"] = "A One feat. Guest 1 & Guest 2"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("A One", "main"), ("Guest 1", "guest"), ("Guest 2", "guest")]
    assert tracks["1"][1]["explicit_main_artists"] is True


def test_an_incomplete_relationship_falls_back_to_the_whole_display_string() -> None:
    # C has no Apple artist page, so Apple leaves it out of the relationship. Keep it in the whole string.
    s = soup(["A", "B"], title="Song")
    s["tracks"][0]["attributes"]["artistName"] = "A, B & C"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("A, B & C", "main")]
    assert "explicit_main_artists" not in tracks["1"][1]


def test_relationship_coverage_does_not_match_inside_another_word() -> None:
    # "B" must not match the start of "Band" and leave "and" to be stripped as a joiner.
    s = soup(["B"], title="Song")
    s["tracks"][0]["attributes"]["artistName"] = "Band"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Band", "main")]
    assert "explicit_main_artists" not in tracks["1"][1]


@pytest.mark.parametrize(
    ("rel_names", "display"),
    [
        (["Main"], "Main & And"),
        (["Main"], "And & Main"),
        (["Main", "Other"], "Main & And & Other"),
    ],
)
def test_unmatched_artist_named_like_a_joiner_falls_back_to_display_string(rel_names: list[str], display: str) -> None:
    # Joining words are only valid between matched names, so an unmatched artist named "And" is not dropped.
    s = soup(rel_names, title="Song")
    s["tracks"][0]["attributes"]["artistName"] = display

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [(display, "main")]
    assert "explicit_main_artists" not in tracks["1"][1]


@pytest.mark.parametrize(
    ("rel_names", "artist_name", "title_guests", "expected_artists", "expected_explicit", "expected_reason"),
    [
        (["A", "B"], "A & B", [], [("A", "main"), ("B", "main")], True, "relationship covers display artist"),
        (["A", "X"], "A feat. X", ["X"], [("A", "main"), ("X", "guest")], True, "relationship covers display artist"),
        (["A", "X"], "A feat. X", [], [("A", "main"), ("X", "guest")], True, "relationship covers display artist"),
        ([], "A & B", [], [("A & B", "main")], False, "no relationship artists"),
        (["A"], "A & B", [], [("A & B", "main")], False, "relationship incomplete for display artist"),
        (["X"], "X", ["X"], [("X", "main"), ("X", "guest")], False, "all relationship artists are guests"),
        (["A"], "", [], [], False, "no display artist"),
    ],
)
def test_decide_artists(
    rel_names: list[str],
    artist_name: str,
    title_guests: list[str],
    expected_artists: list[tuple[str, str]],
    expected_explicit: bool,
    expected_reason: str,
) -> None:
    artists, explicit, reason = _decide_artists(rel_names, artist_name, title_guests)

    assert artists == expected_artists
    assert explicit is expected_explicit
    assert reason == expected_reason


def test_explicit_main_artists_stay_separate_when_merged_onto_file_base() -> None:
    # Merging Apple Music onto local file metadata must keep explicit A and B separate even when another
    # track credits AB.
    first = soup(["A", "B"], title="First")
    second = soup(["AB"], title="Second")
    second["tracks"][0]["attributes"]["trackNumber"] = 2
    apple_tracks = anyio.run(Scraper().parse_tracks, {"tracks": first["tracks"] + second["tracks"]})

    base_tracks = make_tracks({"1": ["1", "2"]}, isrc_prefix=None)
    base_tracks["1"]["1"]["artists"] = []
    base_tracks["1"]["1"]["title"] = "First"
    base_tracks["1"]["2"]["artists"] = []
    base_tracks["1"]["2"]["title"] = "Second"

    merged = combine_metadatas(("Apple Music", release(apple_tracks)), base=release(base_tracks))

    assert merged["artists"] == [("A", "main"), ("B", "main"), ("AB", "main")]
    assert merged["tracks"]["1"]["1"]["artists"] == [("A", "main"), ("B", "main")]
    assert "explicit_main_artists" not in merged["tracks"]["1"]["1"]


@pytest.mark.parametrize(
    "name",
    ["Simon & Garfunkel", "Tyler, The Creator", "Kool & The Gang", "Above & Beyond"],
)
def test_file_artist_parts_rejoin_apples_separator_named_artist(name: str) -> None:
    apple_tracks = anyio.run(Scraper().parse_tracks, soup([name]))
    base_tracks = make_tracks({"1": ["1"]}, isrc_prefix=None)
    base_tracks["1"]["1"]["artists"] = parse_artists([name])
    base_tracks["1"]["1"]["title"] = "A Track"

    merged = combine_metadatas(("Apple Music", release(apple_tracks)), base=release(base_tracks))

    assert merged["tracks"]["1"]["1"]["artists"] == [(name, "main")]


def test_explicit_main_artists_survive_fragment_removal_in_merge() -> None:
    apple_tracks = anyio.run(Scraper().parse_tracks, soup(["John", "John Smith"]))
    base_tracks = make_tracks({"1": ["1"]}, isrc_prefix=None)
    base_tracks["1"]["1"]["artists"] = []
    base_tracks["1"]["1"]["title"] = "A Track"

    merged = combine_metadatas(("Apple Music", release(apple_tracks)), base=release(base_tracks))

    assert merged["tracks"]["1"]["1"]["artists"] == [("John", "main"), ("John Smith", "main")]


def test_explicit_main_artists_survive_fragment_removal_under_earlier_source_spelling() -> None:
    apple_tracks = anyio.run(Scraper().parse_tracks, soup(["Beyoncé", "Beyoncé Knowles"]))
    qobuz_tracks = make_tracks({"1": ["1"]}, isrc_prefix=None)
    qobuz_tracks["1"]["1"]["artists"] = [("Beyonce", "main"), ("Beyonce Knowles", "main")]
    qobuz_tracks["1"]["1"]["title"] = "A Track"

    merged = combine_metadatas(("Qobuz", release(qobuz_tracks)), ("Apple Music", release(apple_tracks)))

    assert len(merged["tracks"]["1"]["1"]["artists"]) == 2


def test_file_fragment_is_dropped_against_apples_explicit_main_artist() -> None:
    apple_tracks = anyio.run(Scraper().parse_tracks, soup(["Ultra Nate"]))
    base_tracks = make_tracks({"1": ["1"]}, isrc_prefix=None)
    base_tracks["1"]["1"]["artists"] = [("Ultra", "main")]
    base_tracks["1"]["1"]["claims"] = [ScrapedClaim(name="Ultra", credited_as="Ultra", role="main", assumed=True)]
    base_tracks["1"]["1"]["title"] = "A Track"

    merged = combine_metadatas(("Apple Music", release(apple_tracks)), base=release(base_tracks))

    assert merged["tracks"]["1"]["1"]["artists"] == [("Ultra Nate", "main")]


def test_apple_explicit_main_blocks_entire_split_join_not_just_its_own_part() -> None:
    first = soup(["A"], title="First")
    second = soup(["A & B"], title="Second")
    second["tracks"][0]["attributes"]["trackNumber"] = 2
    apple_tracks = anyio.run(Scraper().parse_tracks, {"tracks": first["tracks"] + second["tracks"]})

    base_tracks = make_tracks({"1": ["1", "2"]}, isrc_prefix=None)
    base_tracks["1"]["1"]["artists"] = [("A", "main"), ("B", "main")]
    base_tracks["1"]["1"]["title"] = "First"
    base_tracks["1"]["2"]["artists"] = [("A & B", "main")]
    base_tracks["1"]["2"]["title"] = "Second"

    merged = combine_metadatas(("Apple Music", release(apple_tracks)), base=release(base_tracks))

    assert merged["tracks"]["1"]["1"]["artists"] == [("A", "main"), ("B", "main")]


def test_with_between_relationship_guests_is_not_an_artist() -> None:
    s = soup(["Main", "Guest A", "Guest B"], title="Song (feat. Guest A with Guest B)")
    s["tracks"][0]["attributes"]["artistName"] = "Main"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main", "main"), ("Guest A", "guest"), ("Guest B", "guest")]


@pytest.mark.parametrize("include_artists", [True, False])
def test_a_free_text_guest_name_containing_with_stays_whole(include_artists: bool) -> None:
    s = soup(["Main Artist"], title="Song (feat. Sleeping with Sirens)", include_artists=include_artists)

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main Artist", "main"), ("Sleeping with Sirens", "guest")]


def test_featured_guests_from_the_title_are_still_split() -> None:
    tracks = anyio.run(Scraper().parse_tracks, soup(["Main Artist"], title="Song (feat. One & Two)"))

    assert tracks["1"][1]["artists"] == [("Main Artist", "main"), ("One", "guest"), ("Two", "guest")]


def test_fetch_data_asks_for_each_tracks_artists(monkeypatch) -> None:
    seen: dict[str, dict] = {}

    async def fake_token(cls):
        return "token"

    async def fake_get_json(_self, url, params=None, headers=None):
        key = "tracks" if url.endswith("/tracks") else "album"
        seen[key] = dict(params or {})
        track = {
            "type": "songs",
            "attributes": {"name": "Track 1", "trackNumber": 1},
            "relationships": {
                "artists": {"data": [{"type": "artists", "id": "a1", "attributes": {"name": "An Artist"}}]}
            },
        }
        if key == "album":
            return {
                "data": [
                    {
                        "attributes": {"name": "An Album"},
                        "relationships": {"tracks": {"data": [track], "next": "/v1/catalog/us/albums/1/tracks"}},
                    }
                ]
            }
        return {"data": [track]}

    monkeypatch.setattr(AppleMusicBase, "_get_token", fake_token)
    monkeypatch.setattr(AppleMusicBase, "get_json", fake_get_json)

    result = anyio.run(AppleMusicBase().fetch_data, "https://music.apple.com/us/album/-/6804372253")

    assert seen["album"]["include"] == "tracks,artists"
    assert seen["album"]["include[songs]"] == "artists"
    assert seen["tracks"]["include"] == "artists"
    # The artists stay on the track resource, where parse_tracks reads them.
    assert result["tracks"][0]["relationships"]["artists"]["data"][0]["attributes"]["name"] == "An Artist"


def test_a_relationship_name_inside_an_unspaced_compound_guest_does_not_split_it() -> None:
    # "DC" is a main artist; "AC/DC" in the title's feat. clause is one free-text guest, not "AC" and "DC".
    s = soup(["Main", "DC"], title="Song (feat. AC/DC)")
    s["tracks"][0]["attributes"]["artistName"] = "Main & DC"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main", "main"), ("DC", "main"), ("AC/DC", "guest")]


def test_a_relationship_name_with_a_slash_is_still_one_guest() -> None:
    s = soup(["Main", "AC/DC"], title="Song (feat. AC/DC)")
    s["tracks"][0]["attributes"]["artistName"] = "Main"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main", "main"), ("AC/DC", "guest")]


def test_a_leading_and_in_a_free_text_guest_name_is_kept() -> None:
    s = soup(["Main", "Known Guest"], title="Song (feat. And One & Known Guest)")
    s["tracks"][0]["attributes"]["artistName"] = "Main"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert tracks["1"][1]["artists"] == [("Main", "main"), ("And One", "guest"), ("Known Guest", "guest")]


@pytest.mark.parametrize("slash", ["/", "\\"])
@pytest.mark.parametrize(
    ("rel_names", "title_guest", "guests"),
    [
        (["Main", "Alice", "Bob"], "Alice{s}Bob", ["Alice", "Bob"]),
        (["Main", "AC"], "AC{s}DC", ["AC{s}DC"]),
        (["Main", "DC"], "AC{s}DC", ["AC{s}DC"]),
        # A name inside a longer word across the slash is not a whole name.
        (["Main", "DC", "C"], "AC{s}DC", ["AC{s}DC"]),
        (["Main", "AC", "D"], "AC{s}DC", ["AC{s}DC"]),
        (["Main", "花子", "郎"], "太郎{s}花子", ["太郎{s}花子"]),
        # The "and" of "Band" and the "feat" of "Feathers" are no separators.
        (["Main", "Alice", "B"], "Alice{s}Band", ["Alice{s}Band"]),
        (["Main", "Bob", "Hers"], "The Feathers{s}Bob", ["The Feathers{s}Bob"]),
        # Whole names on both sides are still split, also as one word of a longer name.
        (["Main", "Alice", "Bob"], "Carol & ALICE{s}bob, Dave", ["Carol", "Alice", "Bob", "Dave"]),
        (["Main", "$uicideboy", "Ke$ha"], "$uicideboy{s}Ke$ha", ["$uicideboy", "Ke$ha"]),
        (["Main", "花子", "太郎"], "太郎{s}花子", ["太郎", "花子"]),
        (["Main", "Bob", "Smith"], "John Smith{s}Bob", ["John Smith", "Bob"]),
        (["Main", "Bob", "Z"], "Jay-Z{s}Bob", ["Jay-Z", "Bob"]),
        (["Main", "Alice", "Bob"], "Alice{s}Bob (UK)", ["Alice", "Bob (UK)"]),
    ],
)
def test_an_unspaced_slash_joins_a_guest_unless_both_sides_are_relationship_names(
    slash: str, rel_names: list[str], title_guest: str, guests: list[str]
) -> None:
    s = soup(rel_names, title=f"Song (feat. {title_guest.format(s=slash)})")
    s["tracks"][0]["attributes"]["artistName"] = "Main"

    tracks = anyio.run(Scraper().parse_tracks, s)

    assert [a for a in tracks["1"][1]["artists"] if a[1] == "guest"] == [(g.format(s=slash), "guest") for g in guests]
