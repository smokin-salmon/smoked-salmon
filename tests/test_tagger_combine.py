import asyncio
import json
import random
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from helpers.tagger_combine import make_tracks, one_track, stating

from salmon.common.credits import Claim, claimed, set_claims
from salmon.common.numbers import natural_key
from salmon.common.strings import same_artist_key
from salmon.errors import TrackCombineError
from salmon.tagger.combine import (
    _drop_fragments,
    _extract_remixers_from_title,
    _new_track_numbers,
    _refuse_renumbering_that_loses_a_track,
    check_for_artist_fragments,
    combine_metadatas,
    combine_tracks,
)
from salmon.tagger.pre_data import parse_artists
from salmon.tagger.retagger import create_artist_str
from salmon.tagger.sources.base import append_remixers_to_track_titles, artist_spellings, generate_artists
from salmon.tagger.sources.discogs import Scraper, parse_credits
from salmon.tagger.sources.discogs import parse_artists as discogs_parse_artists


def make_metadata(title: str) -> dict:
    return {
        "artists": [("Marius Acke", "main")],
        "title": title,
        "group_year": "2026",
        "year": "2026",
        "date": None,
        "edition_title": None,
        "label": None,
        "catno": None,
        "rls_type": None,
        "genres": ["Electronic"],
        "format": "FLAC",
        "encoding": "Lossless",
        "encoding_vbr": False,
        "scene": False,
        "source": "WEB",
        "cover": None,
        "upc": None,
        "comment": None,
        "urls": [],
        "tracks": {
            "1": {
                "1": {
                    "track#": "1",
                    "disc#": "1",
                    "tracktotal": "1",
                    "disctotal": "1",
                    "artists": [("Marius Acke", "main")],
                    "title": "Good Funky BD",
                    "replay_gain": None,
                    "peak": None,
                    "isrc": None,
                    "explicit": None,
                    "format": None,
                    "streamable": None,
                    # As a store that states its credits gives them: every one its word, none credited as another name.
                    "claims": [],
                }
            }
        },
    }


def test_preferred_source_title_overrides_stale_local_album_title():
    base = make_metadata("TOW014 / Marius Acke - Dirty & Funky EP")
    preferred = make_metadata("Dirty & Funky EP")
    preferred["genres"] = ["Deep House"]
    preferred["url"] = "https://mariusacke.bandcamp.com/album/dirty-funky-ep"

    combined = combine_metadatas(
        ("Bandcamp", preferred),
        base=deepcopy(base),
        source_url=preferred["url"],
    )

    assert combined["title"] == "Dirty & Funky EP"


def test_combine_tracks_keeps_all_tracks_when_updating_track_numbers():
    ordered_tracks = [str(i) for i in range(1, 12)]
    base = make_tracks({"1": ["1", "10", "11", "2", "3", "4", "5", "6", "7", "8", "9"]}, isrc_prefix=None)
    meta = make_tracks({"1": ordered_tracks}, isrc_prefix="ISRC")

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert list(combined["1"].keys()) == ordered_tracks
    assert len(combined["1"]) == 11
    assert [combined["1"][str(i)]["isrc"] for i in range(1, 12)] == [f"ISRC 1-{i}" for i in range(1, 12)]


def test_of_spellings_tied_on_capitals_the_one_on_more_tracks_is_kept() -> None:
    # Getz/Gilberto: a store adds "Antônio" to track 1, where the files name no Jobim; the files spell him "Antonio"
    # on the other tracks. "ô" is lower case, so the two tie on capitals.
    tracks = make_tracks({"1": ["1", "2", "3"]}, isrc_prefix=None)
    tracks["1"]["1"]["artists"] = [("Antônio Carlos Jobim", "guest")]
    tracks["1"]["2"]["artists"] = [("Antonio Carlos Jobim", "main")]
    tracks["1"]["3"]["artists"] = [("Antonio Carlos Jobim", "main")]

    assert artist_spellings(tracks)["antonio carlos jobim"] == "Antonio Carlos Jobim"


def test_a_name_credited_twice_on_a_track_counts_one_track() -> None:
    tracks = make_tracks({"1": ["1", "2", "3"]}, isrc_prefix=None)
    tracks["1"]["1"]["artists"] = [("Antonio Carlos Jobim", "main"), ("Antonio Carlos Jobim", "composer")]
    tracks["1"]["2"]["artists"] = [("Antônio Carlos Jobim", "main")]
    tracks["1"]["3"]["artists"] = [("Antônio Carlos Jobim", "main")]

    assert artist_spellings(tracks)["antonio carlos jobim"] == "Antônio Carlos Jobim"


def test_a_store_pairing_some_tracks_does_not_change_a_tied_spelling() -> None:
    # The merge moves the tracks a store pairs to the end of their disc, so the first spelling seen was the unpaired
    # track's (La Bohème under #1135's Discogs reader).
    base = make_tracks({"1": ["1", "2", "3"]}, isrc_prefix=None)
    for num, name in (("1", "Nicolai Ghiaurov"), ("2", "Nicolai Ghiaurov"), ("3", "Nicolaï Ghiaurov")):
        base["1"][num]["artists"] = [(name, "main")]
    meta = make_tracks({"1": ["1", "2"]}, isrc_prefix="ISRC")
    for track in meta["1"].values():
        track["artists"] = []

    artists, _ = generate_artists(combine_tracks(base, meta, False))

    assert artists == [("Nicolai Ghiaurov", "main")]


@pytest.mark.parametrize(
    ("spellings", "kept"),
    [
        (["Kool & The Gang", "Kool & The Gang", "Kool & the Gang"], "Kool & the Gang"),
        (["Nicolaï Ghiaurov", "Nicolai Ghiaurov"], "Nicolaï Ghiaurov"),
    ],
    ids=["fewer capitals on fewer tracks", "tied on capitals and tracks: the first"],
)
def test_spellings_as_before(spellings: list[str], kept: str) -> None:
    tracks = make_tracks({"1": [str(n) for n in range(1, len(spellings) + 1)]}, isrc_prefix=None)
    for track, name in zip(tracks["1"].values(), spellings, strict=True):
        track["artists"] = [(name, "main")]

    assert set(artist_spellings(tracks).values()) == {kept}


def test_combine_tracks_sorts_multi_disc_provider_tracks_and_discs():
    base = make_tracks({"2": ["1", "2", "10"], "1": ["1", "2", "10"]}, isrc_prefix=None)
    meta = make_tracks({"2": ["1", "10", "2"], "1": ["1", "10", "2"]}, isrc_prefix="ISRC")

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert list(combined["1"].keys()) == ["1", "2", "10"]
    assert list(combined["2"].keys()) == ["1", "2", "10"]
    assert combined["1"]["1"]["isrc"] == "ISRC 1-1"
    assert combined["1"]["2"]["isrc"] == "ISRC 1-2"
    assert combined["1"]["10"]["isrc"] == "ISRC 1-10"
    assert combined["2"]["1"]["isrc"] == "ISRC 2-1"
    assert combined["2"]["2"]["isrc"] == "ISRC 2-2"
    assert combined["2"]["10"]["isrc"] == "ISRC 2-10"


def test_combine_tracks_feat_credit_from_tag_and_discogs_gives_one_guest_list():
    # Discogs release 2520452, track 4-11, tag "Shawfire feat. Ultra (27) & Tullisa"
    base = one_track(parse_artists("Shawfire feat. Ultra (27) & Tullisa"), "Work It Out")
    discogs_track = {
        "artists": [
            {"name": "Shawfire", "join": "Feat."},
            {"name": "Ultra (27)", "join": "&"},
            {"name": "Tullisa", "join": ""},
        ]
    }
    meta = one_track(discogs_parse_artists([], discogs_track), "Work It Out")

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert sorted(combined["1"]["1"]["artists"]) == [("Shawfire", "main"), ("Tullisa", "guest"), ("Ultra", "guest")]


DISCOGS_1_16 = {
    "artists": [{"name": "Selena (5)", "join": "Vs."}, {"name": "X.Men", "anv": "X-Men", "join": ""}],
    "extraartists": [
        {"name": "DJ Face", "role": "Remix"},
        {"name": 'Matt "Jam" Lamont', "role": "Remix"},
    ],
}


def test_combine_tracks_does_not_duplicate_artists_spelled_with_different_punctuation():
    # Discogs release 2520452, track 1-16: Discogs names it "X.Men" (anv "X-Men")
    base = one_track([("Selena", "main"), ("X-Men", "main")], "Give It Up (Jamm & Face Remix)")
    meta = one_track(discogs_parse_artists([], DISCOGS_1_16), "Give It Up (Jamm & Face Remix)")

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert combined["1"]["1"]["artists"] == [
        ("Selena", "main"),
        ("X-Men", "main"),
        ("DJ Face", "remixer"),
        ('Matt "Jam" Lamont', "remixer"),
    ]


def test_as_before_the_merge_issue_tag_with_vs_credit_gives_no_duplicate_or_suffix():
    # The tag of track 1-16 is one string, "Selena (5) vs. X-Men", so it is one name to salmon. The merge's fragment
    # check drops Discogs' "Selena" and "X-Men" once every store is in.
    base, meta = make_metadata("Give It Up"), make_metadata("Give It Up")
    base["tracks"] = one_track(parse_artists("Selena (5) vs. X-Men"), "Give It Up (Jamm & Face Remix)")
    meta["tracks"] = one_track(discogs_parse_artists([], DISCOGS_1_16), "Give It Up (Jamm & Face Remix)")

    combined = combine_metadatas(("Discogs", meta), base=base)["tracks"]

    assert combined["1"]["1"]["artists"] == [
        ("Selena vs. X-Men", "main"),
        ("DJ Face", "remixer"),
        ('Matt "Jam" Lamont', "remixer"),
    ]


def test_fragment_check_keeps_names_that_only_share_letters():
    for artists in (["Eve", "Steve Aoki"], ["Ann", "Joanna"], ["Mos", "Kosmos"], ["Rae", "Raekwon"], ["A B", "ABBA"]):
        pairs = [(name, "main") for name in artists]

        kept = check_for_artist_fragments(list(pairs))

        assert kept == pairs, artists


def test_fragment_check_drops_a_name_that_is_whole_words_of_another():
    artists = [("Ultra", "main"), ("Ultra Nate", "main"), ("Nate", "main")]

    kept = check_for_artist_fragments(artists)

    assert kept == [("Ultra Nate", "main")]


@pytest.mark.parametrize("role", ["guest", "conductor", "remixer", "composer"])
def test_fragment_check_keeps_a_name_held_by_a_name_in_another_role(role):
    artists = [("Alice", "main"), ("Bob", "main"), ("Alice & Bob", role)]

    kept = check_for_artist_fragments(list(artists))

    assert kept == artists


@pytest.mark.parametrize(
    ("artists", "guesses", "kept"),
    [
        # A guess never removes a stated credit.
        (
            [("Alice", "main"), ("Alice & Bob", "main")],
            {("Alice & Bob", "main")},
            [("Alice", "main"), ("Alice & Bob", "main")],
        ),
        # As before: a stated credit removes a guess, and a guess another guess.
        ([("Alice", "main"), ("Alice & Bob", "main")], {("Alice", "main")}, [("Alice & Bob", "main")]),
        (
            [("Alice", "main"), ("Alice & Bob", "main")],
            {("Alice", "main"), ("Alice & Bob", "main")},
            [("Alice & Bob", "main")],
        ),
    ],
)
def test_fragment_check_weighs_guesses(artists, guesses, kept):
    assert check_for_artist_fragments(list(artists), guesses=guesses) == kept


_FRAGMENT_NAMES = ["Alice", "Bob", "Bobby", "Alice & Bob", "Alice Bob Carol", "Bob Carol", "Carol", "The Bob"]
_FRAGMENT_ROLES = ["main", "guest", "conductor", "remixer"]


def _words(name: str) -> list[str]:
    return name.lower().replace("&", "").split()


def _whole_words_of(name: str, other: str) -> bool:
    words, others = _words(name), _words(other)
    return words != others and any(others[at : at + len(words)] == words for at in range(len(others)))


def test_fragment_check_drops_exactly_the_names_held_in_their_role_by_a_credit_that_may_drop_them():
    """Over generated credits: a credit goes exactly when another in its role holds its name as whole words, is not
    a spelling of the same artist, and is stated or holds a guess."""
    rng = random.Random(1112)
    for _ in range(2000):
        pool = [(name, role) for name in _FRAGMENT_NAMES for role in _FRAGMENT_ROLES]
        artists = rng.sample(pool, rng.randint(2, 6))
        guesses = {credit for credit in artists if rng.random() < 0.4}

        kept = check_for_artist_fragments(list(artists), guesses=guesses)

        dropped = {
            (name, role)
            for name, role in artists
            for other, other_role in artists
            if other_role == role
            and _whole_words_of(name, other)
            and same_artist_key(name) != same_artist_key(other)
            and ((name, role) in guesses or (other, other_role) not in guesses)
        }
        assert kept == [credit for credit in artists if credit not in dropped], (artists, guesses)


def test_fragment_check_matches_words_ignoring_case_and_punctuation():
    artists = [("X.Men", "main"), ("Selena vs. X-Men", "main"), ("selena", "main")]

    kept = check_for_artist_fragments(artists)

    assert kept == [("Selena vs. X-Men", "main")]


def test_fragment_check_follows_a_chain_of_credited_names():
    # One role: a name in another is no fragment of it (#1112), so the chain would not be needed.
    artists = [("Taylor", "main"), ("Robert Taylor", "main"), ("Bob Taylor", "main")]
    variations = [
        {"name": "Robert Taylor", "role": "main", "anv": "Bob Taylor"},
        {"name": "Bob Taylor", "role": "main", "anv": "Taylor"},
    ]

    assert check_for_artist_fragments(list(artists), variations) == artists


def test_fragment_check_keeps_every_name_discogs_credits_one_artist_as():
    # Roger Taylor credited as "Taylor" in one role and "R. Taylor" in another: the second doesn't replace the first.
    # "Taylor" is in the first's role, where it would be a fragment of "Roger Taylor" (#1112).
    artists = [("Taylor", "producer"), ("Roger Taylor", "producer"), ("Roger Taylor", "remixer")]
    variations = [
        {"name": "Roger Taylor", "role": "producer", "anv": "Taylor"},
        {"name": "Roger Taylor", "role": "remixer", "anv": "R. Taylor"},
    ]

    assert check_for_artist_fragments(list(artists), variations) == artists


def test_fragment_check_keeps_single_letter_names():
    artists = [("A", "main"), ("A Tribe Called Quest", "main")]

    kept = check_for_artist_fragments(list(artists))

    assert kept == artists


def test_combine_tracks_still_requires_the_same_role_to_match():
    base = one_track([("X-Men", "main")], "Song")
    meta = one_track([("X.Men", "guest")], "Song")

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert combined["1"]["1"]["artists"] == [("X-Men", "main"), ("X.Men", "guest")]


def test_extract_remixers_does_not_span_an_earlier_paren_group():
    # Regression for #430: the old .*? was greedy across parens, pulling in the
    # preceding group and half its parentheses as part of the remixer name.
    title = "Still (I Got Summer On My Mind) (FORTELLA Remix)"

    remixers = _extract_remixers_from_title(title)

    assert remixers == [("FORTELLA", "remixer")]


def test_extract_remixers_plain_title():
    title = "Title (X Remix)"

    remixers = _extract_remixers_from_title(title)

    assert remixers == [("X", "remixer")]


def test_extract_remixers_no_remix_in_title():
    title = "Title With No Remix Marker"

    remixers = _extract_remixers_from_title(title)

    assert remixers == []


@pytest.mark.parametrize(
    "title",
    [
        "Song (Extended Disco Mix)",
        "Song (Mono Mix)",
        "Song (Single Mix)",
        'Song (12" Mix)',
        "Song (Remi Xer Mix)",
        "Song (Remi Xer Extended Mix)",
        "Song (Remi Xer Edit)",
    ],
)
def test_a_mix_or_an_edit_in_a_title_names_no_remixer(title):
    # A mix or edit is a version far more often than a person (#1061): only "Remix" names one.
    assert _extract_remixers_from_title(title) == []


@pytest.mark.parametrize(
    ("title", "remixers"),
    [
        ("Song (Remi Xer Club Remix)", [("Remi Xer", "remixer")]),
        ("Song (Remi Xer & Other Xer Remix)", [("Remi Xer", "remixer"), ("Other Xer", "remixer")]),
        ("Song (Extended Remix)", []),
        ("Song (Original Remix)", []),
        ("Song (Radio Edit)", []),
    ],
)
def test_as_before_a_remix_in_a_title(title, remixers):
    assert _extract_remixers_from_title(title) == remixers


@pytest.mark.parametrize(
    ("title", "remixers"),
    [
        # The Prodigy, Invaders Must Die (Deezer's title).
        ("Take Me to the Hospital (Losers Middlesex A&E Remix)", [("Losers Middlesex A&E", "remixer")]),
        ("Song (Remi Xer &Other Xer Remix)", [("Remi Xer &Other Xer", "remixer")]),
        ("Song (Remi Xer+ Other Xer Remix)", [("Remi Xer+ Other Xer", "remixer")]),
        ("Song (Florence+The Machine Remix)", [("Florence+The Machine", "remixer")]),
    ],
)
def test_an_ampersand_or_plus_inside_a_name_does_not_split_it(title, remixers):
    # A name holds "&" or "+" with no space on one side or both; between two remixers they are spaced.
    assert _extract_remixers_from_title(title) == remixers


@pytest.mark.parametrize(
    ("title", "remixers"),
    [
        ("Song (Remi Xer / Other Xer Remix)", [("Remi Xer", "remixer"), ("Other Xer", "remixer")]),
        # Fugees, "Ready or Not": a slash separates, spaced or not.
        ("Ready or Not (Clark Kent/Django Remix)", [("Clark Kent", "remixer"), ("Django", "remixer")]),
        ("Song (Remi Xer + Other Xer Remix)", [("Remi Xer", "remixer"), ("Other Xer", "remixer")]),
        ("Song (Remi Xer, Other Xer Remix)", [("Remi Xer", "remixer"), ("Other Xer", "remixer")]),
        (
            "Song (Remi Xer,Other Xer;Third Xer Remix)",
            [("Remi Xer", "remixer"), ("Other Xer", "remixer"), ("Third Xer", "remixer")],
        ),
        # The known limit, kept as it is: a duo's spaced "&" reads as two remixers, as only a stated credit can tell
        # a duo from two.
        ("Invaders Must Die (Chase & Status Remix)", [("Chase", "remixer"), ("Status", "remixer")]),
    ],
)
def test_as_before_spaced_separators_and_commas_split_remixers(title, remixers):
    assert _extract_remixers_from_title(title) == remixers


def test_a_mix_name_in_a_stores_title_adds_no_remixer_to_the_track():
    base = one_track([("Lead", "main")], "Song")
    meta = one_track([("Lead", "main")], "Song (Extended Disco Mix)")

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert combined["1"]["1"]["artists"] == [("Lead", "main")]


# Discogs release 2520452, trimmed to the credits the merge reads
DISCOGS_3_3 = {
    "artists": [{"name": "K-Ci & JoJo", "anv": "K-Ci And JoJo", "join": ""}],
    "extraartists": [{"name": "Club Asylum", "anv": "", "role": "Remix"}],
}
DISCOGS_3_12 = {
    "artists": [{"name": "Shanks & Bigfoot", "anv": "Shanks And Bigfoot", "join": ""}],
    "extraartists": [{"name": "Metro (3)", "anv": "", "role": "Remix"}],
}
DISCOGS_4_6 = {
    "artists": [
        {"name": "Gomi", "anv": "DJ Gomi", "join": "Feat."},
        {"name": 'Louie "Balo" Guzman', "anv": "Loui Balo", "join": "&"},
        {"name": "Yasmeen", "anv": "", "join": ""},
    ],
    "extraartists": [{"name": "Trouble Men", "anv": "", "role": "Remix"}],
}


def discogs_track(discogs: dict, title: str) -> dict:
    claims = parse_credits([], discogs)
    meta = one_track([(claim["name"], claim["role"]) for claim in claims], title)
    meta["1"]["1"]["claims"] = claims
    return meta


def merge(tag_artists: list[tuple[str, str]], discogs: dict) -> list[tuple[str, str]]:
    base = one_track(tag_artists, "Title")
    meta = discogs_track(discogs, "Title")
    return combine_tracks(deepcopy(base), deepcopy(meta), True)["1"]["1"]["artists"]


def test_combine_tracks_keeps_the_tag_spelling_matching_the_anv_k_ci_and_jojo():
    # Fails on master: proposes "K-Ci and JoJo & K-Ci & JoJo"
    artists = merge(parse_artists("K-Ci and JoJo"), DISCOGS_3_3)

    assert [a for a in artists if a[1] == "main"] == [("K-Ci and JoJo", "main")]
    assert create_artist_str(artists) == "K-Ci and JoJo"
    assert ("Club Asylum", "remixer") in artists


def test_combine_tracks_keeps_the_tag_spelling_matching_the_anv_shanks_and_bigfoot():
    # Fails on master: proposes "Shanks and Bigfoot & Shanks & Bigfoot"
    artists = merge(parse_artists("Shanks and Bigfoot"), DISCOGS_3_12)

    assert [a for a in artists if a[1] == "main"] == [("Shanks and Bigfoot", "main")]
    assert create_artist_str(artists) == "Shanks and Bigfoot"


def test_combine_tracks_matches_feat_credit_tags_on_the_anv():
    # Fails on master: proposes "DJ Gomi (feat. Loui Balo, Yasmeen, Louie "Balo" Guzman)"
    artists = merge(parse_artists("DJ Gomi feat. Loui Balo & Yasmeen"), DISCOGS_4_6)

    assert create_artist_str([a for a in artists if a[1] != "remixer"]) == "DJ Gomi (feat. Loui Balo & Yasmeen)"


def test_combine_tracks_proposes_the_main_discogs_name_not_the_anv_when_no_tag_matches():
    # Passes on master too: the ANV is only ever used to match, never proposed
    artists = merge(parse_artists("Somebody Else"), DISCOGS_3_3)

    assert ("K-Ci & JoJo", "main") in artists
    assert ("K-Ci And JoJo", "main") not in artists


def test_combine_tracks_without_tag_artists_proposes_the_main_discogs_name():
    artists = merge([], DISCOGS_3_3)

    assert ("K-Ci & JoJo", "main") in artists
    assert ("K-Ci And JoJo", "main") not in artists


def test_combine_tracks_empty_anv_never_matches_an_empty_tag_name():
    discogs = {"artists": [{"name": "Yasmeen", "anv": "", "join": ""}]}

    artists = merge([("", "main")], discogs)

    assert ("Yasmeen", "main") in artists


def test_combine_tracks_anv_match_still_requires_the_same_role():
    artists = merge([("K-Ci And JoJo", "guest")], DISCOGS_3_3)

    assert ("K-Ci & JoJo", "main") in artists


def test_combine_metadatas_leaves_the_anv_out_of_the_final_metadata():
    base = make_metadata("Album")
    base["tracks"] = {
        "1": {"1": {**make_metadata("Album")["tracks"]["1"]["1"], "artists": parse_artists("K-Ci and JoJo")}}
    }
    discogs = make_metadata("Album")
    set_claims(discogs["tracks"]["1"]["1"], parse_credits([], DISCOGS_3_3))

    combined = combine_metadatas(("Discogs", discogs), base=deepcopy(base))

    assert "claims" not in combined["tracks"]["1"]["1"]
    assert "artist_variations" not in combined["tracks"]["1"]["1"]
    assert ("K-Ci and JoJo", "main") in combined["artists"]
    assert ("K-Ci & JoJo", "main") not in combined["artists"]


def test_combine_metadatas_from_discogs_alone_leaves_the_anv_out_too():
    discogs = make_metadata("Album")
    set_claims(discogs["tracks"]["1"]["1"], parse_credits([], DISCOGS_3_3))

    combined = combine_metadatas(("Discogs", discogs))

    assert "claims" not in combined["tracks"]["1"]["1"]


def credited(artists: list[tuple[str, str]], title: str = "Good Funky BD") -> dict:
    meta = make_metadata("Album")
    meta["tracks"]["1"]["1"]["artists"] = artists
    meta["tracks"]["1"]["1"]["title"] = title
    return meta


def test_a_guest_named_inside_a_main_s_joint_name_stays_a_guest():
    # #1107: Deezer's parse of the contributor "Alice & Bob" and the title's "feat. Bob & Carol".
    title = "Song (feat. Bob & Carol)"
    deezer = credited([("Bob", "guest"), ("Carol", "guest"), ("Alice & Bob", "main")], title)

    combined = combine_metadatas(("Deezer", deezer), base=credited([], title))

    assert ("Bob", "guest") in combined["tracks"]["1"]["1"]["artists"]


def test_a_joint_name_in_another_role_leaves_the_mains_it_names():
    files = credited([("Alice", "main"), ("Bob", "main")])
    qobuz = stating(credited([("Alice", "main"), ("Bob", "main"), ("Alice & Bob", "conductor")]))

    combined = combine_metadatas(("Qobuz", qobuz), base=files)

    # The mains survive the fragment check; the split-name repair (#1109) then joins them under the name the release
    # gives them. Compared across roles, the conductor removed both and left the track with no main.
    assert combined["tracks"]["1"]["1"]["artists"] == [("Alice & Bob", "main"), ("Alice & Bob", "conductor")]


def test_a_store_s_guess_leaves_a_stated_credit_it_names():
    # Lady Gaga's The Remix, as MusicBrainz's remixer once came with the remix's name: Tidal, which states no credits,
    # has the remixer with the remix's name, Qobuz states the remixer alone.
    files = credited([("Alice", "main")])
    qobuz = stating(credited([("Alice", "main"), ("Bob", "remixer")]))
    tidal = credited([("Alice", "main"), ('Bob "Club Edit"', "remixer")])

    combined = combine_metadatas(("Qobuz", qobuz), ("Tidal", tidal), base=files)

    assert ("Bob", "remixer") in combined["tracks"]["1"]["1"]["artists"]


def test_a_credit_a_store_states_in_another_spelling_is_no_guess():
    # The track keeps the base's "Beyonce"; Qobuz states her as "Beyoncé", which the merge reads as the same credit.
    tidal = credited([("Beyonce", "main"), ("Beyonce & Jay-Z", "main")])
    qobuz = stating(credited([("Beyoncé", "main")]))

    # No files (descgen, salmon web): the first store, Tidal, which states no credits, is the base.
    combined = combine_metadatas(("Tidal", tidal), ("Qobuz", qobuz))

    assert ("Beyonce", "main") in combined["tracks"]["1"]["1"]["artists"]


def test_a_credit_stated_under_the_name_discogs_credits_it_as_is_no_guess():
    # Discogs credits Roger Taylor as "Taylor" on the track; Qobuz states Roger Taylor, so the track's "Taylor" is
    # stated, and the guessed "Taylor Band" does not drop it.
    track = {
        "artists": [("Taylor", "main"), ("Roger Taylor", "main"), ("Taylor Band", "main")],
        "claims": [claimed("Roger Taylor", "main", credited_as="Taylor")],
    }
    claims = {
        id(track): [
            Claim("Tidal", "Taylor", "Taylor", "main", assumed=True),
            Claim("Qobuz", "Roger Taylor", "Roger Taylor", "main", assumed=False),
            Claim("Tidal", "Taylor Band", "Taylor Band", "main", assumed=True),
        ]
    }

    _drop_fragments({"1": {"1": track}}, claims)

    assert ("Taylor", "main") in track["artists"]


def test_as_before_the_files_credit_removes_a_store_s_guess_it_names():
    files = credited([("Ultra Nate", "main")])
    musicbrainz = credited([("Nate", "main")])

    combined = combine_metadatas(("MusicBrainz", musicbrainz), base=files)

    assert combined["tracks"]["1"]["1"]["artists"] == [("Ultra Nate", "main")]


def guessing_bob() -> dict:
    meta = make_metadata("Album")
    meta["tracks"]["1"]["1"]["artists"] = [("Marius Acke", "main"), ("Bob", "guest")]
    return stating(meta, ("Bob", "guest"))


def test_as_before_combine_metadatas_leaves_a_store_s_guesses_out_of_the_final_metadata():
    base = make_metadata("Album")
    qobuz = guessing_bob()

    combined = combine_metadatas(("Qobuz", qobuz), base=deepcopy(base))

    assert "claims" not in combined["tracks"]["1"]["1"]
    json.dumps(combined)


def remix_title(title: str, remixers: tuple[str, ...] = ("X",)) -> str:
    data = {"1": {"1": {"title": title, "artists": [("Lead", "main"), *((r, "remixer") for r in remixers)]}}}

    return append_remixers_to_track_titles(data)["1"]["1"]["title"]


@pytest.mark.parametrize(
    "title",
    [
        "Nobody Else (London Connection Edit)",
        "Walking Zero (Tuff & Jam Unda-Vybe Vocal)",
        "Too Close (London Connection 2 Step Dub)",
        "R U Sleeping (Blunt Edit)",
        "What Would We Do? (Clay and Deller's Industry Standard Edit)",
        "Song [Club Dub]",
        "Song (Feather Edit)",
        "Song (Edit) ",
    ],
)
def test_remixer_is_not_appended_to_a_title_that_ends_in_a_version(title):
    assert remix_title(title) == title


def test_remixers_are_separated_as_the_artists_are():
    # Remixers were always joined with " & ", so "Song (A & B & C Remix)".
    assert remix_title("Song", ("A", "B", "C")) == "Song (A, B, C Remix)"


@pytest.mark.parametrize("title", ["Remix Song", "Mixtape"])
def test_as_before_remixer_is_not_appended_to_a_title_that_names_a_mix(title):
    assert remix_title(title) == title


def test_as_before_many_remixers_are_appended_as_remixed():
    assert remix_title("Song", tuple("ABCDEFGHIJ")) == "Song (Remixed)"


def test_remixed_is_not_appended_to_a_title_that_ends_in_a_version():
    assert remix_title("Song (Dub)", ("A", "B", "C", "D")) == "Song (Dub)"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Song", "Song (X Remix)"),
        ("Song (feat. Y)", "Song (feat. Y) (X Remix)"),
        ("Song [Feat Y]", "Song [Feat Y] (X Remix)"),
        ("Song (ft. Y)", "Song (ft. Y) (X Remix)"),
        ("Song (Featuring Y)", "Song (Featuring Y) (X Remix)"),
        ("Song (Edit) Part 2", "Song (Edit) Part 2 (X Remix)"),
        ("Song (X Remix)", "Song (X Remix)"),
        ("Song (X Mix)", "Song (X Mix)"),
    ],
)
def test_remixer_is_still_appended_unless_the_title_names_its_version(title, expected):
    assert remix_title(title) == expected


@pytest.mark.parametrize("group_year", [None, "2018"])
def test_dateless_source_preserves_tag_years(group_year):
    base = make_metadata("Release")
    base.update(year="2020", group_year=group_year)
    source = make_metadata("Release")
    source.update(year=None, group_year=None, date=None)

    combined = combine_metadatas(("MusicBrainz", source), base=base)

    assert combined["year"] == "2020"
    assert combined["group_year"] == (group_year or "2020")


def test_dated_source_can_still_supply_release_year():
    base = make_metadata("Release")
    base.update(year="2020", group_year=None)
    source = make_metadata("Release")
    source.update(year="2021", group_year="2019", date="2021-02-03")

    combined = combine_metadatas(("MusicBrainz", source), base=base)

    assert combined["year"] == "2021"
    assert combined["group_year"] == "2019"
    assert combined["date"] == "2021-02-03"


def local_files(*nums: str, numbered: bool = True, disc: str = "1") -> dict:
    """Local tracks as `create_track_list` gives them, without totals."""
    tracks = {}
    for n in nums:
        local = one_track([("A", "main")], f"Local {n}")["1"]["1"]
        tracks[n] = local | {"track#": n, "disc#": disc, "tracktotal": None, "disctotal": None, "numbered": numbered}
    return {disc: tracks}


def source_track(num: str, disc: str, tracktotal: int, disctotal: int) -> dict:
    track = one_track([("A", "main")], f"Source {num}")["1"]["1"]
    return track | {"track#": num, "disc#": disc, "tracktotal": str(tracktotal), "disctotal": str(disctotal)}


# Discogs release 74364 (#765): heading, S, heading, 5, one record, parse as disc 1 tracks S and 5 (#984).
DISCOGS_74364 = {
    "artists": [{"name": "Adam F"}],
    "tracklist": [
        {"type_": "heading", "position": "", "title": "Other Side"},
        {"type_": "track", "position": "S", "title": "Burning Deep"},
        {"type_": "heading", "position": "", "title": "This Side"},
        {"type_": "track", "position": "5", "title": "Lighter Style"},
    ],
}


def test_discogs_vinyl_sides_keep_the_files_numbers_and_give_no_totals():
    meta = asyncio.run(Scraper().parse_tracks(DISCOGS_74364))
    assert {disc: list(numbers) for disc, numbers in meta.items()} == {"1": ["S", "5"]}

    combined = combine_tracks(local_files("01", "02"), meta, True)

    assert [t["track#"] for t in combined["1"].values()] == ["01", "02"]
    assert all(t["tracktotal"] is None and t["disctotal"] is None for t in combined["1"].values())


def test_discogs_vinyl_sides_pair_the_files_in_the_release_s_order():
    # "S" comes before "5" on the record, so untitled files, paired by position, take the titles in that order.
    meta = asyncio.run(Scraper().parse_tracks(DISCOGS_74364))
    base = local_files("01", "02")
    for local in base["1"].values():
        local["title"] = ""

    combined = combine_tracks(base, meta, True)

    assert {n: t["title"] for n, t in combined["1"].items()} == {"01": "Burning Deep", "02": "Lighter Style"}


def test_as_before_a_discogs_vinyl_side_paired_by_title_merges_into_that_file():
    # File 01 is titled as the record's second track, so it pairs with "5" by title, and the untitled 02 takes "S".
    meta = asyncio.run(Scraper().parse_tracks(DISCOGS_74364))
    base = local_files("01", "02")
    base["1"]["01"]["title"] = "Lighter Style"
    base["1"]["02"]["title"] = ""

    combined = combine_tracks(base, meta, True)

    assert {n: t["title"] for n, t in combined["1"].items()} == {"01": "Lighter Style", "02": "Burning Deep"}


def test_discogs_vinyl_side_without_a_file_is_named_in_the_release_s_order():
    # One untitled file pairs with "S", the record's first track, so "5" is the one that has no file.
    meta = asyncio.run(Scraper().parse_tracks(DISCOGS_74364))
    base = local_files("01")
    base["1"]["01"]["title"] = ""

    with pytest.raises(TrackCombineError, match="Disc 1 track 5 does not exist"):
        combine_tracks(base, meta, True)


def test_as_before_a_one_cd_discogs_release_numbering_movements_by_dots_merges_its_files():
    # "1.1" to "2.2": two works' movements on one CD, so four tracks of one disc, not two discs (#984).
    tracklist = [{"type_": "track", "position": p, "title": f"Movement {p}"} for p in ("1.1", "1.2", "2.1", "2.2")]
    soup = {"artists": [{"name": "Orchestra"}], "formats": [{"name": "CD", "qty": "1"}], "tracklist": tracklist}
    meta = asyncio.run(Scraper().parse_tracks(soup))

    combined = combine_tracks(local_files("1", "2", "3", "4"), meta, True)

    assert [t["track#"] for t in combined["1"].values()] == ["1", "2", "3", "4"]


def test_as_before_a_discogs_disc_shown_by_a_repeat_starts_at_its_heading():
    # Heading, A, B, heading, AA, B: the repeated "B" shows the second heading started a disc, so "AA" is on it too.
    tracklist = [{"type_": "heading", "position": "", "title": "1"}]
    tracklist += [{"type_": "track", "position": p, "title": t} for p, t in (("A", "One"), ("B", "Two"))]
    tracklist += [{"type_": "heading", "position": "", "title": "2"}]
    tracklist += [{"type_": "track", "position": p, "title": t} for p, t in (("AA", "Three"), ("B", "Four"))]
    meta = asyncio.run(Scraper().parse_tracks({"artists": [{"name": "A"}], "tracklist": tracklist}))
    base = {**local_files("1", "2", disc="1"), **local_files("1", "2", disc="2")}
    for disc in base.values():
        for local in disc.values():
            local["title"] = ""  # Untitled files take the source's titles, in the order they pair.

    combined = combine_tracks(base, meta, True)

    assert {disc: [t["title"] for t in tracks.values()] for disc, tracks in combined.items()} == {
        "1": ["One", "Two"],
        "2": ["Three", "Four"],
    }


def test_as_before_a_two_cd_discogs_release_numbered_on_across_its_heading_keeps_the_second_disc_s_numbers():
    # "1" to "3", "CD 2", "4" to "6", on two CDs: disc 2's files keep their own numbers and pair in order.
    tracklist = [{"type_": "track", "position": str(n), "title": f"T{n}"} for n in (1, 2, 3)]
    tracklist += [{"type_": "heading", "position": "", "title": "CD 2"}]
    tracklist += [{"type_": "track", "position": str(n), "title": f"T{n}"} for n in (4, 5, 6)]
    soup = {"artists": [{"name": "A"}], "tracklist": tracklist, "formats": [{"name": "CD", "qty": "2"}]}
    meta = asyncio.run(Scraper().parse_tracks(soup))
    base = {**local_files("1", "2", "3", disc="1"), **local_files("1", "2", "3", disc="2")}
    for disc in base.values():
        for local in disc.values():
            local["title"] = ""

    combined = combine_tracks(base, meta, True)

    assert {disc: {n: t["title"] for n, t in tracks.items()} for disc, tracks in combined.items()} == {
        "1": {"1": "T1", "2": "T2", "3": "T3"},
        "2": {"1": "T4", "2": "T5", "3": "T6"},
    }


def test_single_disc_source_numbered_1_5_keeps_the_files_numbers():
    meta = {"1": {"1": source_track("1", "1", 2, 1), "5": source_track("5", "1", 2, 1)}}

    combined = combine_tracks(local_files("1", "2"), meta, True)

    assert sorted(combined["1"]) == ["1", "2"]
    assert all(t["tracktotal"] is None for t in combined["1"].values())


def test_one_bad_disc_makes_the_whole_source_unusable():
    base = {**local_files("1", "2", disc="1"), **local_files("3", "4", disc="2")}
    meta = {
        "1": {"1": source_track("1", "1", 2, 2), "2": source_track("2", "1", 2, 2)},
        "2": {"1": source_track("1", "2", 2, 2), "3": source_track("3", "2", 2, 2)},
    }

    combined = combine_tracks(base, meta, True)

    assert sorted(combined["1"]) == ["1", "2"]
    assert sorted(combined["2"]) == ["3", "4"]
    assert all(t["tracktotal"] is None for disc in combined.values() for t in disc.values())


def test_a_source_numbered_1_to_n_is_taken_as_before():
    # Regression guard: passes on master too, the usable path is unchanged.
    meta = {"1": {"1": source_track("1", "1", 2, 1), "2": source_track("2", "1", 2, 1)}}

    combined = combine_tracks(local_files("2", "3"), meta, True)

    assert sorted(combined["1"]) == ["1", "2"]
    assert all(t["tracktotal"] == "2" and t["disctotal"] == "1" for t in combined["1"].values())


def test_unnumbered_files_get_1_to_n_in_the_sources_order_when_the_source_is_unusable():
    meta = {
        "1": {
            "A1": source_track("A1", "1", 3, 1),
            "A2": source_track("A2", "1", 3, 1),
            "B1": source_track("B1", "1", 3, 1),
        }
    }

    combined = combine_tracks(local_files("7", "8", "9", numbered=False), meta, True)

    assert list(combined["1"]) == ["1", "2", "3"]
    assert all(t["tracktotal"] is None for t in combined["1"].values())


def test_refusing_a_lost_track_accepts_the_unusable_reported_shape():
    # An unpaired local track numbered 5 must not collide with the source's own "5" (disc 1).
    base = local_files("01", "02", "5")
    ordered = [base["1"]["01"], base["1"]["02"]]
    mtracks = [source_track("S", "1", 1, 2), source_track("5", "1", 1, 2)]

    _refuse_renumbering_that_loses_a_track(list(base["1"].values()), mtracks, ordered, False, True)  # raises nothing


def test_refusing_a_lost_track_treats_01_and_1_as_one_slot():
    # An unpaired file tagged "01" and an unnumbered file renumbered to 1 on the same disc would both be track 1.
    kept = local_files("01")["1"]["01"]
    moved = local_files("7", numbered=False)["1"]["7"]
    mtracks = [source_track("S", "1", 1, 1)]

    with pytest.raises(TrackCombineError, match="would hold two local tracks"):
        _refuse_renumbering_that_loses_a_track([kept, moved], mtracks, [moved], False, True)


def test_refusing_a_lost_track_treats_disc_01_and_1_as_one_disc():
    kept = local_files("1", disc="01")["01"]["1"]
    moved = local_files("7", numbered=False, disc="1")["1"]["7"]
    mtracks = [source_track("S", "1", 1, 1)]

    with pytest.raises(TrackCombineError, match="would hold two local tracks"):
        _refuse_renumbering_that_loses_a_track([kept, moved], mtracks, [moved], False, True)


def test_refusing_a_lost_track_treats_12_in_any_script_as_one_slot():
    # Both are track 12 to a tag's reader and to a rename, so the album would hold two track 12s.
    kept = local_files("12")["1"]["12"]
    other = local_files("１２")["1"]["１２"]
    mtracks = [source_track("S", "1", 1, 1)]

    with pytest.raises(TrackCombineError, match="would hold two local tracks"):
        _refuse_renumbering_that_loses_a_track([kept, other], mtracks, [other], False, True)


def test_unnumbered_files_on_disc_1_in_any_script_take_their_places_on_one_disc():
    # A tag's reader reads both discs as disc 1, so the two files must not both become track 1.
    first = local_files("7", numbered=False)["1"]["7"]
    second = local_files("8", numbered=False, disc="１")["１"]["8"]
    mtracks = [source_track("S", "1", 2, 1), source_track("T", "1", 2, 1)]

    assert _new_track_numbers(mtracks, [first, second], False, True) == ["1", "2"]


def test_a_superscript_digit_sorts_without_raising():
    # isdigit() is true for a superscript "2", which int() refuses; a disc is keyed by its tag as written (#910).
    assert sorted(["10", "1²", "2"], key=natural_key) == ["1²", "2", "10"]


def test_a_source_group_year_int_refuses_is_passed_over():
    base = make_metadata("Release")
    base.update(group_year="2020")
    source = make_metadata("Release")
    source.update(group_year="1²")

    combined = combine_metadatas(("MusicBrainz", source), base=base)

    assert combined["group_year"] == "2020"


def test_a_dated_source_group_year_int_refuses_is_passed_over():
    base = make_metadata("Release")
    base.update(group_year="2020", date="")
    source = make_metadata("Release")
    source.update(group_year="1²", date="2020-05-01")

    combined = combine_metadatas(("MusicBrainz", source), base=base)

    assert combined["group_year"] == "2020"


@pytest.mark.parametrize(
    ("group_year", "kept"), [("2019", "2019"), ("２０１９", "２０１９"), ("2021", "2020"), ("abc", "2020")]
)
def test_a_source_group_year_reads_as_a_number_as_before(group_year, kept):
    base = make_metadata("Release")
    base.update(group_year="2020")
    source = make_metadata("Release")
    source.update(group_year=group_year)

    combined = combine_metadatas(("MusicBrainz", source), base=base)

    assert combined["group_year"] == kept
