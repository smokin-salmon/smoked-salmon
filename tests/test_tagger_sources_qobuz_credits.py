"""Qobuz's credits as its API states them (#869 step 3): read, never decided, with the ones salmon guessed marked."""

from typing import Any

import anyio
import msgspec
import pytest

from salmon import cfg
from salmon.common.credits import Credit, guessed_credits
from salmon.tagger.sources.qobuz import Scraper


def album(
    *tracks: dict[str, Any],
    artist: str | None = "Alice",
    artists: list[dict[str, Any]] | None = None,
    genres: list[str] | None = None,
) -> dict[str, Any]:
    """An API album holding these tracks, its `artists[]` Alice alone unless given."""
    data: dict[str, Any] = {
        "title": "Album",
        "artist": {"name": artist},
        "artists": [{"name": artist, "roles": ["main-artist"]}] if artists is None else artists,
        "genres_list": genres or ["Pop/Rock"],
        "tracks": {"items": [{"track_number": n, **track} for n, track in enumerate(tracks, 1)]},
    }
    return data


def mains(*names: str) -> list[dict[str, Any]]:
    return [{"name": name, "roles": ["main-artist"]} for name in names]


def track(performers: str | None = None, title: str = "Song", **fields: Any) -> dict[str, Any]:
    """A track, with no performers line unless given."""
    return {"title": title, **({} if performers is None else {"performers": performers}), **fields}


def parsed(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Each track as the parser hands it on, in order."""
    tracks = anyio.run(Scraper().parse_tracks, data)
    return [tracks["1"][str(n)] for n in range(1, len(tracks["1"]) + 1)]


def credits(data: dict[str, Any]) -> list[list[tuple[str, str]]]:
    return [t["artists"] for t in parsed(data)]


def guessed(data: dict[str, Any]) -> list[list[Credit]]:
    return [guessed_credits(t["claims"]) for t in parsed(data)]


# The role words


@pytest.mark.parametrize(
    ("main", "featured"),
    [
        ("MAINARTIST", "featured-artist"),
        ("mainartist", "Featured  Artist"),
        ("Main Artist", "FeaturedArtist"),
        ("Associated Performer, Main Artist\r", "Featured Artist\r"),
    ],
)
def test_a_role_word_reads_whatever_its_case_spacing_and_punctuation(main: str, featured: str) -> None:
    data = album(track(f"Bob, {main} - Carol, {featured}"), artists=mains("Alice", "Bob"))

    got = credits(data)

    assert got == [[("Bob", "main"), ("Carol", "guest")]]


def test_a_name_holding_a_comma_stays_whole_where_qobuz_gives_it_as_a_name() -> None:
    """The album's artist, an `artists[]` name of any role, and the track's performer are names Qobuz gives as such."""
    data = album(
        track("Earth, Wind & Fire, Associated Performer, Main Artist"),
        track("Earth, Wind & Fire, MainArtist - Orchestre de Paris, Choir, Orchestra, FeaturedArtist"),
        track(
            "Earth, Wind & Fire, MainArtist - Crosby, Stills & Nash, MainArtist",
            performer={"name": "Crosby, Stills & Nash"},
        ),
        artist="Earth, Wind & Fire",
        artists=[*mains("Earth, Wind & Fire"), {"name": "Orchestre de Paris, Choir", "roles": ["orchestra"]}],
    )

    got = credits(data)

    assert got == [
        [("Earth, Wind & Fire", "main")],
        [("Earth, Wind & Fire", "main"), ("Orchestre de Paris, Choir", "guest")],
        [("Earth, Wind & Fire", "main"), ("Crosby, Stills & Nash", "guest")],
    ]


@pytest.mark.parametrize("name", ["Sammy Davis, Jr.", "Harry Connick, Jr", "Johann Strauss, II", "Hank Williams, Sr."])
def test_a_name_ending_in_a_suffix_after_a_comma_stays_whole(name: str) -> None:
    data = album(track(f"Alice, MainArtist - {name}, Vocals, FeaturedArtist"))

    got = credits(data)

    assert got == [[("Alice", "main"), (name, "guest")]]


def test_as_before_a_name_holding_a_comma_qobuz_gives_nowhere_else_is_its_first_part() -> None:
    data = album(track("Alice, MainArtist - Tyler, The Creator, FeaturedArtist"))

    got = credits(data)

    assert got == [[("Alice", "main"), ("Tyler", "guest")]]


@pytest.mark.parametrize("word", ["Harpsichord", "Mezzo-soprano", "Turntables", "Guitar (acoustic)"])
def test_as_before_a_role_word_salmon_has_never_seen_is_not_part_of_the_name(word: str) -> None:
    """Qobuz's words are an open list: "Sigur Rós, Harpsichord, MainArtist" is Sigur Rós, the album's main."""
    data = album(track(f"Sigur Rós, {word}, MainArtist - Bob, {word}, FeaturedArtist"), artist="Sigur Rós")

    first = parsed(data)[0]

    assert first["artists"] == [("Sigur Rós", "main"), ("Bob", "guest")]


@pytest.mark.parametrize("word", ["Guitar", "Bass Guitar", "Vocals", "MusicPublisher", "Band Member", "StudioMusician"])
def test_as_before_an_instrument_or_other_credit_word_ends_a_name(word: str) -> None:
    data = album(track(f"Alice, MainArtist - Bob, {word}, FeaturedArtist"))

    got = credits(data)

    assert got == [[("Alice", "main"), ("Bob", "guest")]]


@pytest.mark.parametrize("listed", [[], [{"name": "Bob", "roles": ["performer"]}]], ids=["unknown", "known"])
def test_a_stray_comma_after_a_name_is_not_part_of_it(listed: list[dict[str, Any]]) -> None:
    """Whether or not the comma's run reaches a name Qobuz gives elsewhere."""
    data = album(track("Alice, MainArtist - Bob,, FeaturedArtist"), artists=[*mains("Alice"), *listed])

    got = credits(data)

    assert got == [[("Alice", "main"), ("Bob", "guest")]]


def test_as_before_a_role_word_with_no_name_before_it_credits_no_one() -> None:
    """Reiner's Vienna: some lines end on a role word alone, "- Reissue Producer"."""
    data = album(track("Alice, MainArtist - Conductor"))

    got = credits(data)

    assert got == [[("Alice", "main")]]


def test_as_before_names_with_no_letters_or_digits_stay_apart() -> None:
    data = album(track("!!!, MainArtist - ???, FeaturedArtist"), artist="!!!")

    got = credits(data)

    assert got == [[("!!!", "main"), ("???", "guest")]]


def test_a_remixer_and_a_conductor_are_stated() -> None:
    data = album(track("Alice, MainArtist - Bob, Remixer - Carol, Conductor"), genres=["Classique"])

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Bob", "remixer"), ("Carol", "conductor")]
    assert guessed_credits(first["claims"]) == []


def test_a_remixer_on_the_line_is_credited_so_its_tag_is_written() -> None:
    """The REMIXER tag holds only the remixers a store credits, not those read from a title."""
    data = album(track("Alice, MainArtist - Bob, Remixer", title="Song (Carol Remix)"))

    first = parsed(data)[0]

    assert first["credited_remixers"] == ["Bob"]


def test_as_before_a_producer_an_arranger_and_an_unmapped_word_credit_no_one() -> None:
    data = album(track("Alice, MainArtist - Bob, Producer - Carol, Arranger - Dan, Writer - Eve, Lyricist"))

    got = credits(data)

    assert got == [[("Alice", "main")]]


# A track's MainArtist


def test_a_track_s_main_artist_the_album_lists_as_main_is_a_stated_main() -> None:
    data = album(track("Alice, MainArtist - Bob, MainArtist"), artists=mains("Alice", "Bob"))

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Bob", "main")]
    assert guessed_credits(first["claims"]) == []


def test_a_track_s_main_artist_the_album_does_not_list_is_an_assumed_guest() -> None:
    data = album(track("Alice, MainArtist - Bob, MainArtist"))

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Bob", "guest")]
    assert guessed_credits(first["claims"]) == [("Bob", "guest")]


@pytest.mark.parametrize("roles", ["Remixer, MainArtist", "MainArtist, Remixer"])
def test_a_main_artist_the_line_states_as_remixer_is_only_its_remixer(roles: str) -> None:
    data = album(track(f"Alice, MainArtist - Bob, {roles}"))

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Bob", "remixer")]
    assert guessed_credits(first["claims"]) == []


def test_a_performer_the_line_states_as_remixer_is_only_its_remixer() -> None:
    data = album(track("Alice, MainArtist - Bob, Remixer", performer={"name": "Bob"}))

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Bob", "remixer")]
    assert guessed_credits(first["claims"]) == []


def test_a_remixer_who_is_the_track_s_only_main_artist_stays_its_lead() -> None:
    """A remix by its own artist, on a compilation: the album's artist stays a guess."""
    data = album(track("Bob, MainArtist, Remixer"), artist="Various Artists")

    first = parsed(data)[0]

    assert first["artists"] == [("Various Artists", "main"), ("Bob", "guest"), ("Bob", "remixer")]
    assert guessed_credits(first["claims"]) == [("Various Artists", "main"), ("Bob", "guest")]


def test_a_track_s_mains_are_the_album_s_main_artists_it_names() -> None:
    """The Graduate: Simon & Garfunkel and Dave Grusin are both main-artist, each on their own tracks."""
    data = album(
        track("Simon & Garfunkel, MainArtist, AssociatedPerformer", performer={"name": "Simon & Garfunkel"}),
        track("Dave Grusin, MainArtist, AssociatedPerformer", performer={"name": "Dave Grusin"}),
        artist="Simon & Garfunkel",
        artists=mains("Simon & Garfunkel", "Dave Grusin"),
    )

    got = credits(data)

    assert got == [[("Simon & Garfunkel", "main")], [("Dave Grusin", "main")]]


def test_a_track_naming_none_of_the_album_s_main_artists_has_them_all() -> None:
    """Distant Relatives: every track's performer is the pair's joint name, which neither main-artist matches. The
    joint name holds an album main, so it is the album's credit, not a guest."""
    joint = 'Nas & Damian "Jr. Gong" Marley'
    data = album(
        track(f"{joint}, MainArtist - K'Naan, FeaturedArtist", performer={"name": joint}),
        artist="Damian Marley",
        artists=mains("Damian Marley", "Nas"),
    )

    first = parsed(data)[0]

    assert first["artists"] == [("Damian Marley", "main"), ("Nas", "main"), ("K'Naan", "guest")]
    assert guessed_credits(first["claims"]) == []


def test_as_before_the_album_s_artist_is_main_on_a_track_that_names_no_one() -> None:
    data = album(track(), track(""))

    got = credits(data)

    assert got == [[("Alice", "main")], [("Alice", "main")]]


def test_the_album_s_artist_on_a_track_that_names_no_one_is_stated() -> None:
    data = album(track())

    assert guessed(data) == [[]]


def test_the_album_s_artists_on_a_track_that_names_only_others_are_assumed() -> None:
    """DJ-Kicks and a compilation: each track names its own artists, none of them the album's. The album's credit
    stands in for the track's main, but Qobuz didn't say so: salmon did."""
    data = album(
        track("Bob, MainArtist"),
        track("Bob, MainArtist - Carol, FeaturedArtist"),
        artist="Various Artists",
        artists=mains("Various Artists"),
    )

    got = parsed(data)

    assert [t["artists"] for t in got] == [
        [("Various Artists", "main"), ("Bob", "guest")],
        [("Various Artists", "main"), ("Bob", "guest"), ("Carol", "guest")],
    ]
    assert [guessed_credits(t["claims"]) for t in got] == [[("Various Artists", "main"), ("Bob", "guest")]] * 2


def test_another_artist_s_track_featuring_the_album_s_artist_is_led_by_its_own_main_artist() -> None:
    """A bonus track: Bob's song featuring Alice, on Alice's album. Qobuz states Alice as its guest, so Bob leads it,
    by salmon's guess, and the album's artist is not its main."""
    data = album(track("Bob, MainArtist - Alice, FeaturedArtist", performer={"name": "Bob feat. Carol"}))

    first = parsed(data)[0]

    assert first["artists"] == [("Bob", "main"), ("Carol", "guest"), ("Alice", "guest")]
    assert guessed_credits(first["claims"]) == [("Bob", "main"), ("Carol", "guest")]


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("Alice, FeaturedArtist", id="no other artist's track"),
        pytest.param("Alice, MainArtist - Bob, MainArtist - Carol, FeaturedArtist", id="naming an album main"),
    ],
)
def test_as_before_the_album_s_artist_leads_a_track_that_is_not_another_artist_s_featuring_it(line: str) -> None:
    data = album(track(line), track("Bob feat. Alice, MainArtist"), artists=mains("Alice", "Carol"))

    got = credits(data)

    assert [artists[0] for artists in got] == [("Alice", "main"), ("Alice", "main")]


def test_an_album_main_is_credited_under_the_album_s_spelling() -> None:
    """Getz/Gilberto: the album's "João Gilberto" is "Joao Gilberto" in the performers; Sigur Rós has a trailing
    space and no accent there."""
    data = album(
        track("Stan Getz, MainArtist - Joao Gilberto, MainArtist"),
        track("Sigur Ros , MainArtist"),
        artist="Stan Getz",
        artists=mains("Stan Getz", "João Gilberto", "Sigur Rós"),
    )

    got = credits(data)

    assert got == [[("Stan Getz", "main"), ("João Gilberto", "main")], [("Sigur Rós", "main")]]


def test_an_album_featured_artist_is_credited_under_the_album_s_spelling() -> None:
    data = album(
        track("Alice, MainArtist - Joao Gilberto, FeaturedArtist"),
        artists=[*mains("Alice"), {"name": "João Gilberto", "roles": ["featured-artist"]}],
    )

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("João Gilberto", "guest")]
    assert guessed_credits(first["claims"]) == []


def test_the_album_s_artist_takes_its_spelling_in_the_artists_list() -> None:
    data = album(track("Joao Gilberto, MainArtist"), artist="Joao Gilberto", artists=mains("João Gilberto"))

    got = credits(data)

    assert got == [[("João Gilberto", "main")]]


def test_the_album_s_artist_is_its_first_main_and_a_main_takes_its_first_listed_spelling() -> None:
    data = album(track(), artist="Bob", artists=mains("Alice", "Bob", "Böb"))

    got = credits(data)

    assert got == [[("Bob", "main"), ("Alice", "main")]]


def test_as_before_an_album_main_the_album_also_lists_as_featured_is_not_its_own_guest() -> None:
    data = album(track(), artists=[{"name": "Alice", "roles": ["main-artist", "featured-artist"]}])

    got = credits(data)

    assert got == [[("Alice", "main")]]


def test_one_artist_in_two_spellings_is_credited_once_on_a_track() -> None:
    """Chung: the track's performer "Kyung-Wha Chung" is the performers line's "Kyung Wha Chung"."""
    data = album(track("Kyung Wha Chung, Violin, MainArtist", performer={"name": "Kyung-Wha Chung"}))

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Kyung-Wha Chung", "guest")]
    assert guessed_credits(first["claims"]) == [("Alice", "main"), ("Kyung-Wha Chung", "guest")]


def test_a_main_artist_named_with_a_featured_credit_gives_the_main_and_assumed_guests() -> None:
    """Santana's MainArtist "Santana featuring Eagle-Eye Cherry", and a performer shaped as Doris's are (its
    performers line has the same name as "Performer", a word salmon doesn't map)."""
    doris = "Earl Sweatshirt feat. Vince Staples & Casey Veggies"
    data = album(
        track("Santana featuring Eagle-Eye Cherry, MainArtist"),
        track(f"{doris}, Performer", performer={"name": doris}),
        artist="Santana",
        artists=mains("Santana", "Earl Sweatshirt"),
    )

    got = parsed(data)

    assert [t["artists"] for t in got] == [
        [("Santana", "main"), ("Eagle-Eye Cherry", "guest")],
        [("Earl Sweatshirt", "main"), ("Vince Staples", "guest"), ("Casey Veggies", "guest")],
    ]
    assert [guessed_credits(t["claims"]) for t in got] == [
        [("Eagle-Eye Cherry", "guest")],
        [("Vince Staples", "guest"), ("Casey Veggies", "guest")],
    ]


def test_a_guest_read_from_the_title_is_assumed() -> None:
    data = album(track("Alice, MainArtist - Bob, FeaturedArtist", title="Song (feat. Bob & Carol)"))

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Bob", "guest"), ("Carol", "guest")]
    assert guessed_credits(first["claims"]) == [("Carol", "guest")]


def test_as_before_a_title_s_guests_come_last_and_once() -> None:
    data = album(track("A, FeaturedArtist - C, FeaturedArtist", "Song (feat. A & B)"), artist="Bob")

    got = credits(data)

    assert got == [[("Bob", "main"), ("A", "guest"), ("C", "guest"), ("B", "guest")]]


def test_as_before_an_album_featured_artist_is_a_guest_on_every_track() -> None:
    data = album(track(), track(), artists=[*mains("Alice"), {"name": "Bob", "roles": ["featured-artist"]}])

    got = credits(data)

    assert got == [[("Alice", "main"), ("Bob", "guest")], [("Alice", "main"), ("Bob", "guest")]]


def test_an_album_featured_artist_is_stated_where_the_track_s_line_names_them_and_guessed_elsewhere() -> None:
    """Qobuz says the album features Bob, not that every track does: a track whose line names Bob, in any words, says
    he is on it ("Bob, Vocals"); on a track whose line doesn't name him, Bob is salmon's guess."""
    data = album(
        track("Alice, MainArtist - Bob, FeaturedArtist"),
        track("Alice, MainArtist - Bob, Vocals, Composer"),
        track("Alice, MainArtist - Bob, Vocals"),
        track("Alice, MainArtist"),
        artists=[*mains("Alice"), {"name": "Bob", "roles": ["featured-artist"]}],
    )

    got = parsed(data)

    assert [t["artists"] for t in got] == [[("Alice", "main"), ("Bob", "guest")]] * 4
    assert [guessed_credits(t["claims"]) for t in got] == [[], [], [], [("Bob", "guest")]]


# Composers, on a classical release


@pytest.mark.parametrize("genres", [["Classique"], ["Classique→Opéra"], ["Classical"], ["Klassische Musik"]])
def test_a_classical_release_credits_each_track_s_composer(genres: list[str]) -> None:
    data = album(
        track("Alice, MainArtist - Bela Bartok, Composer", composer={"name": "Béla Bartók"}),
        track("Alice, MainArtist - Bela Bartok, ComposerLyricist"),
        genres=genres,
    )

    got = credits(data)

    assert got == [[("Alice", "main"), ("Béla Bartók", "composer")], [("Alice", "main"), ("Bela Bartok", "composer")]]


def test_a_classical_release_credits_its_composers_whatever_no_genres_from_qobuz_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cfg.metadata, "qobuz", msgspec.structs.replace(cfg.metadata.qobuz, no_genres_from_qobuz=True))
    data = album(track("Alice, MainArtist", composer={"name": "Béla Bartók"}), genres=["Classique"])

    got = credits(data)

    assert got == [[("Alice", "main"), ("Béla Bartók", "composer")]]


@pytest.mark.parametrize(
    ("performers", "composers"),
    [
        ("Alice, MainArtist - Carol, Composer, Conductor - Bob, Lyricist", ["Carol"]),
        ("Alice, MainArtist - Carol, Composer - Dave, ComposerLyricist - Bob, Lyricist", ["Carol", "Dave"]),
        # Any other role: a performer the line doesn't call Composer.
        ("Alice, MainArtist - Bob, MainArtist, Piano - Carol, Composer", ["Carol"]),
    ],
)
def test_a_composer_field_naming_someone_the_line_gives_another_role_yields_to_the_line_s_composers(
    performers: str, composers: list[str]
) -> None:
    """West Side Story: the field names Sondheim on 27 tracks, the line Bernstein Composer and Sondheim Lyricist."""
    data = album(track(performers, composer={"name": "Bob"}), genres=["Classique"])

    got = credits(data)[0]

    assert [name for name, role in got if role == "composer"] == composers


@pytest.mark.parametrize(
    ("performers", "composer"),
    [
        # The field spells the line's composer otherwise (Reiner Vienna's "Johann Strauss II"): the field's spelling.
        ("Alice, MainArtist - Johann Strauss, Jr., Composer", "Johann Strauss II"),
        # The field names a composer the line also gives as lyricist.
        ("Alice, MainArtist - Bob, Composer, Lyricist", "Bob"),
        # The line gives the field's name another role and names no composer.
        ("Alice, MainArtist - Bob, Lyricist", "Bob"),
        ("Bob, MainArtist", "Bob"),
    ],
)
def test_as_before_a_composer_field_is_credited_unless_the_line_names_another_composer_and_gives_it_another_role(
    performers: str, composer: str
) -> None:
    """The field's spelling of a composer is kept wherever the line doesn't say the field's name is someone else's."""
    data = album(track(performers, composer={"name": composer}), genres=["Classique"])

    got = credits(data)[0]

    assert [name for name, role in got if role == "composer"] == [composer]


@pytest.mark.parametrize("genres", [["Pop/Rock"], ["Jazz"], ["Électronique→Dance"], ["Bandes originales de films"]])
def test_as_before_a_release_that_is_not_classical_credits_no_composer_or_conductor(genres: list[str]) -> None:
    """Composers and conductors are read on a classical release alone (EXTRA_ROLES), as RED credits them."""
    data = album(
        track("Alice, MainArtist - Bob, Composer, ComposerLyricist - Carol, Conductor", composer={"name": "Bob"}),
        genres=genres,
    )

    got = credits(data)

    assert got == [[("Alice", "main")]]


# Guards


def test_a_track_whose_performers_line_is_null_takes_the_album_s_artist() -> None:
    data = album({"title": "Song", "performers": None, "performer": None})

    got = credits(data)

    assert got == [[("Alice", "main")]]


def test_a_release_with_no_artists_list_takes_its_artist_as_main() -> None:
    data = album(track("Alice, MainArtist - Bob, MainArtist"))
    del data["artists"]

    first = parsed(data)[0]

    assert first["artists"] == [("Alice", "main"), ("Bob", "guest")]
    assert guessed_credits(first["claims"]) == [("Bob", "guest")]


def test_a_release_s_artists_list_holding_other_than_artists_reads_the_artists_it_holds() -> None:
    data = album(track())
    data["artists"] = [None, "Bob", {"roles": ["main-artist"]}, {"name": "Carol", "roles": None}, *mains("Alice")]

    got = credits(data)

    assert got == [[("Alice", "main")]]


def test_an_entry_with_no_name_before_its_role_word_credits_no_one() -> None:
    data = album(track("Alice, MainArtist - , FeaturedArtist"))

    got = credits(data)

    assert got == [[("Alice", "main")]]


def test_a_release_with_no_artist_credits_no_empty_name() -> None:
    data = album(track("Bob, MainArtist"), track(), artist="", artists=[])

    got = credits(data)

    assert got == [[("Bob", "guest")], []]
