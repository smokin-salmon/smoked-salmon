"""What MusicBrainz states about a track's credits: the name each is credited as beside the artist's own (#1114), and
the roles its relations give (#1136). The parse of whole releases: tests/test_sources_musicbrainz.py.
"""

import itertools

import anyio
import pytest

from salmon.common.credits import Role
from salmon.tagger.sources import musicbrainz as musicbrainz_tagger
from salmon.tagger.sources.musicbrainz_credits import (
    Unlisted,
    artist_roles,
    credited_name,
    relation_role,
    release_is_classical,
    track_credits,
    track_roles,
)


def _credit(credited: str, artist: str, joinphrase: str = "") -> dict:
    return {"name": credited, "joinphrase": joinphrase, "artist": {"name": artist}}


def _relation(kind: str, name: str, attributes: tuple[str, ...] = (), credited: str = "") -> dict:
    return {
        "type": kind,
        "target-type": "artist",
        "direction": "backward",
        "attributes": list(attributes),
        "target-credit": credited,
        "artist": {"name": name},
    }


def _recording(credits: list[dict], relations: list[dict] | None = None) -> dict:
    recording: dict = {"title": "Track", "artist-credit": credits}
    if relations is not None:
        recording["relations"] = relations
    return recording


def test_a_credit_whose_name_differs_from_its_artists_is_kept_as_a_variation() -> None:
    # My Beautiful Dark Twisted Fantasy: the release credits "Kanye West", the artist is "Ye".
    _, variations = track_credits(_recording([_credit("Kanye West", "Ye")]))

    assert variations == [{"name": "Ye", "role": "main", "anv": "Kanye West"}]


def test_a_credit_named_as_its_artist_has_no_variation() -> None:
    credits = [_credit("Lady Gaga", "Lady Gaga", " feat. "), _credit("The RZA", "RZA")]

    _, variations = track_credits(_recording(credits), classical=True)

    assert variations == [{"name": "RZA", "role": "guest", "anv": "The RZA"}]


def test_a_tracks_claims_carry_its_credited_names_and_guess_nothing() -> None:
    track = {
        "number": "1",
        "title": "Dark Fantasy",
        "recording": _recording([_credit("Kanye West", "Ye"), _credit("RZA", "RZA")]),
    }

    tracks = anyio.run(musicbrainz_tagger.Scraper().parse_tracks, {"media": [{"position": 1, "tracks": [track]}]})

    assert tracks["1"]["1"]["artists"] == [("Ye", "main"), ("RZA", "main")]
    assert tracks["1"]["1"]["claims"] == [
        {"name": "Ye", "credited_as": "Kanye West", "role": "main", "assumed": False},
        {"name": "RZA", "credited_as": "RZA", "role": "main", "assumed": False},
    ]
    assert "artist_variations" not in tracks["1"]["1"]
    assert "assumed_artists" not in tracks["1"]["1"]


@pytest.mark.parametrize(
    ("genres", "artists"),
    [
        (["classical", "concerto"], [("Berliner Philharmoniker", "main"), ("Herbert von Karajan", "conductor")]),
        (["pop"], [("Berliner Philharmoniker", "main"), ("Herbert von Karajan", "main")]),
        ([], [("Berliner Philharmoniker", "main"), ("Herbert von Karajan", "main")]),
    ],
    ids=["classical", "not classical", "no genre"],
)
def test_the_parser_reads_a_conductor_relation_by_the_release_groups_genres(genres: list[str], artists: list) -> None:
    track = {
        "number": "1",
        "title": "Symphony No. 5",
        "recording": _recording(
            [
                _credit("Berliner Philharmoniker", "Berliner Philharmoniker", ", "),
                _credit("Karajan", "Herbert von Karajan"),
            ],
            [_relation("conductor", "Herbert von Karajan")],
        ),
    }
    release = {
        "release-group": {"genres": [{"name": g} for g in genres]},
        "media": [{"position": 1, "tracks": [track]}],
    }

    tracks = anyio.run(musicbrainz_tagger.Scraper().parse_tracks, release)

    assert tracks["1"]["1"]["artists"] == artists


@pytest.mark.parametrize(
    "genres",
    [["minimalism", "contemporary classical"], ["early music"], ["oratorio"], ["lied", "art song"], ["Opera"]],
)
def test_a_release_with_musicbrainzs_narrower_classical_genres_is_classical(genres: list[str]) -> None:
    assert release_is_classical({"release-group": {"genres": [{"name": genre} for genre in genres]}})


@pytest.mark.parametrize("genres", [["baroque pop", "chamber pop"], ["rock opera"], ["hip hop"], ["symphonic metal"]])
def test_a_release_with_a_classical_sounding_genre_that_is_not_one_is_not_classical(genres: list[str]) -> None:
    assert not release_is_classical({"release-group": {"genres": [{"name": genre} for genre in genres]}})


def test_a_releases_own_genres_count_beside_its_release_groups() -> None:
    assert release_is_classical({"genres": [{"name": "classical"}], "release-group": {"genres": []}})


@pytest.mark.parametrize(
    ("relation", "role"),
    [
        (_relation("remixer", "Passion Pit"), "remixer"),
        (_relation("conductor", "Herbert von Karajan"), "conductor"),
        (_relation("chorus master", "Walter Hagen-Groll"), "unlisted"),
        (_relation("performing orchestra", "Berliner Philharmoniker"), None),
        (_relation("instrument", "Krystian Zimerman", ("piano",)), None),
        (_relation("vocal", "Luciano Pavarotti", ("tenor vocals",)), None),
        (_relation("producer", "Lady Gaga"), None),
    ],
)
def test_a_relation_gives_a_role_withdraws_the_credit_or_says_nothing(relation: dict, role: str | None) -> None:
    decided, reason = relation_role(relation, classical=True)

    assert decided == role
    assert reason


@pytest.mark.parametrize(
    ("credited", "effects", "performs", "roles", "why", "keeps_main"),
    [
        ("main", set(), False, ["main"], "credited main", False),
        (None, {"remixer"}, False, ["remixer"], "remixer relation", False),
        ("main", {"conductor"}, False, ["conductor"], "in place of", False),
        ("main", {"conductor"}, True, ["main", "conductor"], "performed too", False),
        ("main", {"unlisted"}, False, [], "did not perform", False),
        ("main", {"unlisted"}, True, ["main"], "performed too", False),
        ("main", {"conductor", "remixer"}, False, ["conductor", "remixer"], "remixer relation", False),
        ("main", {"conductor"}, False, ["main", "conductor"], "keeps a main", True),
        ("main", {"unlisted"}, False, ["main"], "keeps a main", True),
        ("guest", {"conductor"}, False, ["conductor"], "in place of", True),
    ],
)
def test_an_artists_roles_come_with_the_reason_for_them(
    credited: Role | None,
    effects: set[Role | Unlisted],
    performs: bool,
    roles: list[Role],
    why: str,
    keeps_main: bool,
) -> None:
    decided, reason = artist_roles(credited, effects, performs, keeps_main)

    assert decided == roles
    assert why in reason


@pytest.mark.parametrize(
    ("credited", "relation_credits", "name", "why"),
    [
        ("Kanye West", {"Yeezy"}, "Kanye West", "artist credit"),
        (None, {"DM", "Depeche"}, "DM", "first alphabetically"),
        (None, {"DM"}, "DM", "relation credits"),
        (None, set(), "Depeche Mode", "the artist's own"),
    ],
    ids=["credited", "several relation names", "one relation name", "none"],
)
def test_an_artists_credited_name_comes_with_the_reason_for_it(
    credited: str | None, relation_credits: set[str], name: str, why: str
) -> None:
    decided, reason = credited_name("Depeche Mode", credited, relation_credits)

    assert decided == name
    assert why in reason


def test_a_track_whose_relations_leave_a_main_keeps_them_as_they_are() -> None:
    artists, why = track_roles(
        ["Berliner Philharmoniker", "Herbert von Karajan"],
        {"Berliner Philharmoniker": "main", "Herbert von Karajan": "main"},
        {"Herbert von Karajan": {"conductor"}},
        set(),
    )

    assert artists == [("Berliner Philharmoniker", "main"), ("Herbert von Karajan", "conductor")]
    assert "as their credit and relations make them" in why


def test_a_track_whose_relations_would_leave_no_main_keeps_its_credited_mains() -> None:
    artists, why = track_roles(
        ["Leonard Bernstein"], {"Leonard Bernstein": "main"}, {"Leonard Bernstein": {"conductor"}}, set()
    )

    assert artists == [("Leonard Bernstein", "main"), ("Leonard Bernstein", "conductor")]
    assert "no main" in why


def test_a_chorus_master_credited_twice_and_alone_is_kept_once() -> None:
    credits = [_credit("A", "A", " & "), _credit("A", "A")]

    artists, _ = track_credits(_recording(credits, [_relation("chorus master", "A")]), classical=True)

    assert artists == [("A", "main")]


def test_a_conductor_relation_makes_a_credited_main_the_conductor() -> None:
    recording = _recording(
        [
            _credit("Berliner Philharmoniker", "Berliner Philharmoniker", ", "),
            _credit("Herbert von Karajan", "Herbert von Karajan"),
        ],
        [_relation("conductor", "Herbert von Karajan")],
    )

    artists, variations = track_credits(recording, classical=True)

    assert artists == [("Berliner Philharmoniker", "main"), ("Herbert von Karajan", "conductor")]
    assert variations == []


@pytest.mark.parametrize("kind", ["conductor", "chorus master"])
def test_a_conductor_or_chorus_master_relation_says_nothing_off_a_classical_release(kind: str) -> None:
    decided, reason = relation_role(_relation(kind, "David Campbell"), classical=False)

    assert decided is None
    assert "classical release only" in reason


def test_a_remixer_relation_counts_on_any_release() -> None:
    assert relation_role(_relation("remixer", "PNAU"), classical=False)[0] == "remixer"


def test_off_a_classical_release_a_conductor_relation_neither_adds_nor_moves_a_credit() -> None:
    recording = _recording(
        [_credit("Elton John", "Elton John", " & "), _credit("Stevie Wonder", "Stevie Wonder")],
        [
            _relation("conductor", "David Campbell"),
            _relation("conductor", "Stevie Wonder"),
            _relation("chorus master", "Elton John"),
            _relation("remixer", "PNAU"),
        ],
    )

    artists, _ = track_credits(recording)

    assert artists == [("Elton John", "main"), ("Stevie Wonder", "main"), ("PNAU", "remixer")]


def test_a_chorus_master_is_not_an_artist_of_the_track() -> None:
    recording = _recording(
        [
            _credit("Walter Hagen-Groll", "Walter Hagen-Groll", ", "),
            _credit("Chor der Deutschen Oper Berlin", "Chor der Deutschen Oper Berlin"),
        ],
        [_relation("chorus master", "Walter Hagen-Groll")],
    )

    artists, _ = track_credits(recording, classical=True)

    assert artists == [("Chor der Deutschen Oper Berlin", "main")]


def test_a_relations_credited_name_is_the_variation_of_the_role_it_gives() -> None:
    # Rachmaninov's piano concertos, DG: the conductor is the artist "小澤征爾", credited "Seiji Ozawa".
    recording = _recording(
        [_credit("Krystian Zimerman", "Krystian Zimerman", ", "), _credit("Seiji Ozawa", "小澤征爾")],
        [_relation("conductor", "小澤征爾", credited="Seiji Ozawa")],
    )

    artists, variations = track_credits(recording, classical=True)

    assert artists == [("Krystian Zimerman", "main"), ("小澤征爾", "conductor")]
    assert variations == [{"name": "小澤征爾", "role": "conductor", "anv": "Seiji Ozawa"}]


def test_a_remixer_the_credit_lacks_is_added_with_the_name_the_relation_credits_them() -> None:
    recording = _recording(
        [_credit("Lady Gaga", "Lady Gaga")],
        [
            _relation("producer", "Lady Gaga"),
            _relation("remixer", "Richard “Humpty” Vission", credited="Richard Vission"),
        ],
    )

    artists, variations = track_credits(recording, classical=True)

    assert artists == [("Lady Gaga", "main"), ("Richard “Humpty” Vission", "remixer")]
    assert variations == [{"name": "Richard “Humpty” Vission", "role": "remixer", "anv": "Richard Vission"}]


def test_a_credited_main_who_also_remixes_keeps_main_for_the_merge_to_decide() -> None:
    # Depeche Mode remixing their own song: ADR 0007 decision 3 drops a main who is also a remixer, unless it is the
    # track's only main, so the parser states both.
    recording = _recording(
        [_credit("Depeche Mode", "Depeche Mode")],
        [_relation("remixer", "Depeche Mode")],
    )

    artists, _ = track_credits(recording, classical=True)

    assert artists == [("Depeche Mode", "main"), ("Depeche Mode", "remixer")]


def test_the_credits_do_not_depend_on_the_order_of_the_relations() -> None:
    credits = [_credit("Walter Hagen-Groll", "Walter Hagen-Groll", ", "), _credit("Chor", "Chor")]
    relations = [
        _relation("conductor", "Walter Hagen-Groll"),
        _relation("chorus master", "Walter Hagen-Groll"),
        _relation("remixer", "Chor"),
        _relation("instrument", "Chor", ("piano",)),
    ]

    results = {
        repr(track_credits(_recording(credits, list(order)), classical=True))
        for order in itertools.permutations(relations)
    }

    assert len(results) == 1


def test_each_relation_credits_its_own_role_whatever_their_order() -> None:
    credits = [_credit("A", "A")]
    relations = [
        _relation("conductor", "B", credited="Maestro B"),
        _relation("remixer", "B", credited="DJ B"),
        _relation("remixer", "C", credited="C2"),
        _relation("remixer", "C", credited="C1"),
    ]

    results = [
        track_credits(_recording(credits, list(order)), classical=True)[1]
        for order in itertools.permutations(relations)
    ]

    assert {repr(sorted(variations, key=repr)) for variations in results} == {repr(sorted(results[0], key=repr))}
    assert results[0] == [
        {"name": "B", "role": "conductor", "anv": "Maestro B"},
        {"name": "B", "role": "remixer", "anv": "DJ B"},
        {"name": "C", "role": "remixer", "anv": "C1"},
    ]


def test_an_artist_credited_twice_takes_role_and_name_from_the_first_credit() -> None:
    # Keeping both credits, each with its own name and role, waits for claims tied to the artist's MBID (#1114).
    credits = [_credit("Original A", "A", " feat. "), _credit("Guest A", "A")]

    artists, variations = track_credits(_recording(credits), classical=True)

    assert artists == [("A", "main")]
    assert variations == [{"name": "A", "role": "main", "anv": "Original A"}]


def test_an_artist_credited_on_the_recording_keeps_that_name_in_every_role() -> None:
    credits = [_credit("Depeche Mode", "Depeche Mode (band)")]

    _, variations = track_credits(_recording(credits, [_relation("remixer", "Depeche Mode (band)", credited="DM")]))

    assert variations == [
        {"name": "Depeche Mode (band)", "role": "main", "anv": "Depeche Mode"},
        {"name": "Depeche Mode (band)", "role": "remixer", "anv": "Depeche Mode"},
    ]


def test_a_conductor_who_is_also_the_chorus_master_is_the_conductor() -> None:
    credits = [_credit("Walter Hagen-Groll", "Walter Hagen-Groll"), _credit("Chor", "Chor")]
    relations = [_relation("conductor", "Walter Hagen-Groll"), _relation("chorus master", "Walter Hagen-Groll")]

    artists, _ = track_credits(_recording(credits, relations), classical=True)

    assert artists == [("Walter Hagen-Groll", "conductor"), ("Chor", "main")]


def test_a_conductor_who_also_plays_keeps_their_credit_as_a_performer() -> None:
    # Barenboim at the piano, conducting the English Chamber Orchestra.
    credits = [_credit("Daniel Barenboim", "Daniel Barenboim", ", "), _credit("English Chamber Orchestra", "ECO")]
    relations = [_relation("instrument", "Daniel Barenboim", ("piano",)), _relation("conductor", "Daniel Barenboim")]

    artists, _ = track_credits(_recording(credits, relations), classical=True)

    assert artists == [("Daniel Barenboim", "main"), ("Daniel Barenboim", "conductor"), ("ECO", "main")]


@pytest.mark.parametrize("kind", ["instrument", "vocal", "performing orchestra", "performer"])
def test_each_performer_relation_keeps_a_conductors_credit(kind: str) -> None:
    # B keeps the track a main, so A's main is down to the performer relation alone, not track_roles' fallback.
    credits = [_credit("A", "A", " & "), _credit("B", "B")]

    artists, _ = track_credits(_recording(credits, [_relation(kind, "A"), _relation("conductor", "A")]), classical=True)

    assert artists == [("A", "main"), ("A", "conductor"), ("B", "main")]


def test_a_name_and_role_are_on_a_track_once() -> None:
    credits = [_credit("A", "A", " & "), _credit("A", "A")]

    artists, _ = track_credits(_recording(credits, [_relation("conductor", "A")]), classical=True)

    assert artists == [("A", "main"), ("A", "conductor")]


def test_a_track_whose_only_credit_is_a_chorus_master_keeps_it() -> None:
    credits = [_credit("Walter Hagen-Groll", "Walter Hagen-Groll")]

    artists, _ = track_credits(_recording(credits, [_relation("chorus master", "Walter Hagen-Groll")]), classical=True)

    assert artists == [("Walter Hagen-Groll", "main")]


def _work_relation(*artist_relations: tuple[str, str]) -> dict:
    # A recording's performance relation to a work, as the trimmed fixtures keep it: the work's artist relations carry
    # no target-type.
    return {
        "type": "performance",
        "target-type": "work",
        "direction": "forward",
        "work": {
            "id": "work-id",
            "title": "Piano Concerto no. 1",
            "relations": [
                {"type": kind, "direction": "backward", "attributes": [], "target-credit": "", "artist": {"name": name}}
                for kind, name in artist_relations
            ],
        },
    }


def test_a_works_composer_is_a_composer_credit_on_a_classical_release() -> None:
    # Rachmaninov's piano concertos, DG: the recording credits the soloist, the orchestra and the conductor, and the
    # work names its composer.
    recording = _recording(
        [_credit("Krystian Zimerman", "Krystian Zimerman")],
        [_work_relation(("composer", "Сергей Васильевич Рахманинов"), ("revised by", "Сергей Васильевич Рахманинов"))],
    )

    artists, _ = track_credits(recording, classical=True)

    assert artists == [("Krystian Zimerman", "main"), ("Сергей Васильевич Рахманинов", "composer")]


def test_a_works_composer_is_no_credit_on_any_other_release() -> None:
    # A songwriter: Kanye West's songs have works too.
    recording = _recording([_credit("Kanye West", "Ye")], [_work_relation(("composer", "Kanye Omari West"))])

    artists, _ = track_credits(recording)

    assert artists == [("Ye", "main")]


def test_a_work_with_no_composer_relation_gives_no_composer() -> None:
    recording = _recording(
        [_credit("Krystian Zimerman", "Krystian Zimerman")],
        [_work_relation(("lyricist", "Someone"), ("librettist", "Someone Else"), ("arranger", "An Arranger"))],
    )

    artists, _ = track_credits(recording, classical=True)

    assert artists == [("Krystian Zimerman", "main")]


def test_a_recording_with_no_work_gives_no_composer() -> None:
    recording = _recording(
        [_credit("Krystian Zimerman", "Krystian Zimerman")],
        [_relation("instrument", "Krystian Zimerman", ("piano",))],
    )

    artists, _ = track_credits(recording, classical=True)

    assert artists == [("Krystian Zimerman", "main")]


def test_each_composer_of_a_medley_is_credited_once() -> None:
    recording = _recording(
        [_credit("Orchestra", "Orchestra")],
        [_work_relation(("composer", "A")), _work_relation(("composer", "A")), _work_relation(("composer", "B"))],
    )

    artists, _ = track_credits(recording, classical=True)

    assert artists == [("Orchestra", "main"), ("A", "composer"), ("B", "composer")]


@pytest.mark.parametrize(
    ("release_genres", "group_genres", "composers"),
    [
        ([], ["classical", "opera"], True),  # La bohème: the release has none, its release group says classical
        (["classical"], [], True),
        ([], ["hip hop", "pop rap"], False),  # My Beautiful Dark Twisted Fantasy
        ([], [], False),  # Weekend Classics: classical, and no genre on MusicBrainz at all
    ],
)
def test_a_release_is_classical_by_its_own_or_its_groups_genres(
    release_genres: list[str], group_genres: list[str], composers: bool
) -> None:
    track = {
        "number": "1",
        "title": "Piano Concerto",
        "recording": _recording(
            [_credit("Krystian Zimerman", "Krystian Zimerman")], [_work_relation(("composer", "A"))]
        ),
    }
    release = {
        "media": [{"position": 1, "tracks": [track]}],
        "genres": [{"name": name, "count": 1} for name in release_genres],
        "release-group": {"genres": [{"name": name, "count": 1} for name in group_genres]},
    }

    tracks = anyio.run(musicbrainz_tagger.Scraper().parse_tracks, release)

    assert (("A", "composer") in tracks["1"]["1"]["artists"]) is composers


def test_a_credit_with_no_credited_name_has_no_variation() -> None:
    credits = [{"joinphrase": "", "artist": {"name": "Lady Gaga"}}]

    artists, variations = track_credits(_recording(credits), classical=True)

    assert artists == [("Lady Gaga", "main")]
    assert variations == []


def test_a_recording_with_no_relations_keeps_its_credit() -> None:
    artists, variations = track_credits(_recording([_credit("Kanye West", "Ye")]))

    assert artists == [("Ye", "main")]
    assert variations == [{"name": "Ye", "role": "main", "anv": "Kanye West"}]
