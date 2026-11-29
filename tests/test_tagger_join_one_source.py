"""#1188: a split name is joined in the decision, and only where one source claims every part. The files credit
Alice, Deezer states Bob and MusicBrainz guesses a guest "Alice & Bob": no one source claims both parts, so they stay
two mains, whatever runs after the decision (the merge's own release credits, `salmon up`'s second pass)."""

import random

import pytest
from helpers.tagger_combine import stores_stating
from test_common_credits import files_claim, store_claim
from test_tagger_combine_credits import decided, release, two_tracks

from salmon.common.credits import Claim
from salmon.tagger.combine import _join_split_names, _joins_each_source_completes, combine_metadatas, decide_alone
from salmon.tagger.metadata import _combine_scraped
from salmon.tagger.retagger import create_remixer_list
from salmon.tagger.sources.base import construct_replacement_list, fix_artists_list, generate_artists

DECIDED = [("Alice", "main"), ("Bob", "main"), ("Alice & Bob", "guest")]


@pytest.fixture(autouse=True)
def _deezer_states_musicbrainz_assumes(monkeypatch: pytest.MonkeyPatch) -> None:
    stores_stating(monkeypatch, stating=("Deezer",), assuming=("MusicBrainz",))


def test_the_merge_keeps_two_sources_parts_apart_on_the_track_and_the_release() -> None:
    combined = combine_metadatas(
        ("Deezer", release(("Bob", "main"))),
        ("MusicBrainz", release(("Alice & Bob", "guest"))),
        base=release(("Alice", "main")),
    )

    assert combined["tracks"]["1"]["1"]["artists"] == DECIDED
    assert combined["artists"] == DECIDED


def test_salmon_up_s_second_pass_keeps_two_sources_parts_apart() -> None:
    combined = _combine_scraped(
        ["Deezer", "MusicBrainz"],
        [release(("Bob", "main")), release(("Alice & Bob", "guest"))],
        release(("Alice", "main")),
        None,
    )

    assert combined["tracks"]["1"]["1"]["artists"] == DECIDED
    assert combined["artists"] == DECIDED


def test_a_name_split_in_three_joins_only_the_parts_one_source_gives() -> None:
    """The files give Ava and Max, Deezer gives Ray: the files complete "Ava Max", and no source completes "Ava Max
    Ray"."""
    claims = [files_claim("Ava"), files_claim("Max"), store_claim("Deezer", "Ray", "main", assumed=False)]

    assert decided(claims, [("Ava Max", "composer")], [("Ava Max Ray", "composer")]) == [
        ("Ava Max", "main"),
        ("Ray", "main"),
    ]


def test_a_store_stating_the_whole_the_files_split_does_not_stop_the_join() -> None:
    """The bad split the join is for (*DJ-Kicks*): the files give Ava and Max, Deezer the whole name. A stated whole
    that is the join's own is no clash."""
    claims = [files_claim("Ava"), files_claim("Max"), store_claim("Deezer", "Ava Max", "main", assumed=False)]

    assert decided(claims, [("Ava Max", "composer")]) == [("Ava Max", "main")]


def test_two_sources_making_the_same_join_both_join() -> None:
    claims = [
        files_claim("Ava"),
        files_claim("Max"),
        store_claim("Qobuz", "Ava", "main", assumed=False),
        store_claim("Qobuz", "Max", "main", assumed=False),
    ]

    assert decided(claims, [("Ava Max", "composer")]) == [("Ava Max", "main")]


def test_joins_of_two_sources_sharing_a_part_are_neither_made() -> None:
    """The files complete "Ava Max" and Deezer "Max Ray": they share Max, so neither is made and the three names stay
    apart (#1188, (c))."""
    claims = [
        files_claim("Ava"),
        files_claim("Max"),
        store_claim("Deezer", "Max", "main", assumed=False),
        store_claim("Deezer", "Ray", "main", assumed=False),
    ]

    assert decided(claims, [("Ava Max", "composer"), ("Max Ray", "composer")]) == [
        ("Ava", "main"),
        ("Max", "main"),
        ("Ray", "main"),
    ]


def test_a_join_whose_part_is_in_a_whole_another_source_states_is_not_made() -> None:
    """MusicBrainz states "Max Ray" as one name, made of Max and Ray, both names on the release: the files' Ava and Max
    are not joined into "Ava Max" beside it."""
    claims = [files_claim("Ava"), files_claim("Max"), store_claim("MusicBrainz", "Max Ray", "main", assumed=False)]

    assert decided(claims, [("Ava Max", "composer"), ("Ray", "composer")]) == [
        ("Ava", "main"),
        ("Max", "main"),
        ("Max Ray", "main"),
    ]


def test_a_join_overlapping_a_longer_join_another_source_makes_is_not_made() -> None:
    """The files complete "Ava Max" and Deezer, from its "Ava Max" and Ray, "Ava Max Ray": the two joins share Ava and
    Max, so neither is made."""
    claims = [
        files_claim("Ava"),
        files_claim("Max"),
        store_claim("Deezer", "Ava Max", "main", assumed=False),
        store_claim("Deezer", "Ray", "main", assumed=False),
    ]

    assert decided(claims, [("Ava Max", "composer")], [("Ava Max Ray", "composer")]) == [
        ("Ava", "main"),
        ("Max", "main"),
        ("Ava Max", "main"),
        ("Ray", "main"),
    ]


def test_two_sources_joins_ending_in_one_longer_name_are_neither_made() -> None:
    """The files complete "Ava Max" and Deezer, from Ava, Max and Ray, "Ava Max Ray": different wholes sharing Ava and
    Max, so neither is made."""
    claims = [
        files_claim("Ava"),
        files_claim("Max"),
        store_claim("Deezer", "Ava", "main", assumed=False),
        store_claim("Deezer", "Max", "main", assumed=False),
        store_claim("Deezer", "Ray", "main", assumed=False),
    ]

    assert decided(claims, [("Ava Max", "composer")], [("Ava Max Ray", "composer")]) == [
        ("Ava", "main"),
        ("Max", "main"),
        ("Ray", "main"),
    ]


def test_overlapping_joins_of_three_sources_are_none_made() -> None:
    """The files' "Ava Max", Deezer's "Ava Carol" and Qobuz's "Ava Max Ray" all share Ava: no join is made, whichever
    is longest."""
    claims = [
        files_claim("Ava"),
        files_claim("Max"),
        store_claim("Deezer", "Ava", "main", assumed=False),
        store_claim("Deezer", "Carol", "main", assumed=False),
        store_claim("Qobuz", "Ava Max", "main", assumed=False),
        store_claim("Qobuz", "Ray", "main", assumed=False),
    ]
    to_replace = construct_replacement_list(
        [(name, "composer") for name in ("Ava", "Max", "Carol", "Ray", "Ava Max", "Ava Carol", "Ava Max Ray")]
    )

    assert _join_split_names(claims, to_replace) == claims


def test_a_chain_of_overlapping_joins_makes_none() -> None:
    """Qobuz's "Ava Zzzzzzzz" shares Ava with the files' "Ava Max", which shares Max with Deezer's "Max Ray": none is
    made."""
    claims = [
        files_claim("Ava"),
        files_claim("Max"),
        store_claim("Deezer", "Max", "main", assumed=False),
        store_claim("Deezer", "Ray", "main", assumed=False),
        store_claim("Qobuz", "Ava", "main", assumed=False),
        store_claim("Qobuz", "Zzzzzzzz", "main", assumed=False),
    ]

    assert decided(claims, [(name, "composer") for name in ("Ava Max", "Max Ray", "Ava Zzzzzzzz")]) == [
        ("Ava", "main"),
        ("Max", "main"),
        ("Ray", "main"),
        ("Zzzzzzzz", "main"),
    ]


def test_four_sources_overlapping_joins_and_stated_wholes_make_no_join() -> None:
    claims = [
        store_claim("Qobuz", "Ray", "main", assumed=False),
        store_claim("Qobuz", "Zedzedzed", "main", assumed=False),
        files_claim("Ava"),
        files_claim("Max"),
        store_claim("Deezer", "Ava Max", "main", assumed=False),
        store_claim("Deezer", "Ray", "main", assumed=False),
        store_claim("MusicBrainz", "Ava", "main", assumed=False),
        store_claim("MusicBrainz", "Max Ray", "main", assumed=False),
    ]
    names = ("Ava Max", "Max Ray", "Ava Max Ray", "Ray Zedzedzed")

    assert decided(claims, [(name, "composer") for name in names]) == [
        ("Ray", "main"),
        ("Zedzedzed", "main"),
        ("Ava", "main"),
        ("Max", "main"),
        ("Ava Max", "main"),
        ("Max Ray", "main"),
    ]


def test_a_join_whose_part_is_in_a_whole_its_own_source_also_states_is_not_made() -> None:
    """(z): Deezer and Tidal both join Ray and Zed into "Ray Zed", but Deezer also states "Max Ray", which holds Ray:
    Ray is in two wholes on the track, so neither join is made, Deezer's own included."""
    claims = [
        store_claim("Deezer", "Ray", "main", assumed=False),
        store_claim("Deezer", "Zed", "main", assumed=False),
        store_claim("Deezer", "Max Ray", "main", assumed=False),
        store_claim("Tidal", "Ray", "main", assumed=False),
        store_claim("Tidal", "Zed", "main", assumed=False),
    ]

    assert decided(claims, [("Ray Zed", "composer"), ("Max", "composer")]) == [
        ("Ray", "main"),
        ("Zed", "main"),
        ("Max Ray", "main"),
    ]


def test_a_scrape_used_alone_keeps_apart_what_its_own_stated_whole_stops_joining(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(z), for a source alone: Deezer states "Max Ray", so its Ray and Zed are not joined into "Ray Zed", on the track
    or on the release, and nothing after the decision joins them again. Deezer's parse does join them: a source used
    alone can join less."""
    stores_stating(monkeypatch, stating=("Deezer",), assuming=())
    first = [("Ray", "main"), ("Zed", "main"), ("Max Ray", "main")]
    second = [("Ray Zed", "composer"), ("Max", "composer")]
    alone = two_tracks(list(first), list(second))

    decide_alone(alone, "Deezer")

    assert alone["tracks"]["1"]["1"]["artists"] == first
    assert alone["artists"] == [*first, *second]
    parsed = generate_artists(two_tracks(list(first), list(second))["tracks"])[1]
    assert parsed["1"]["1"]["artists"] == [("Ray Zed", "main"), ("Max Ray", "main")]


def test_one_source_alone_joins_a_whole_it_states_into_a_longer_name_as_its_parse_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(p): Deezer gives "Ava Max" and Ray, and another track credits Ava and Max, so "Ava Max" is a whole of two names
    on the release. The join into "Ava Max Ray" takes that stated whole in as a part, so it does not stop the join, and
    the scrape used alone credits what Deezer's own parse joins."""
    stores_stating(monkeypatch, stating=(), assuming=("Deezer",))
    first = [("Ava Max", "main"), ("Ray", "main")]
    second = [("Ava", "composer"), ("Max", "composer"), ("Ava Max Ray", "composer")]
    alone = two_tracks(list(first), list(second))

    decide_alone(alone, "Deezer")

    parsed = generate_artists(two_tracks(list(first), list(second))["tracks"])[1]
    assert alone["tracks"]["1"]["1"]["artists"] == parsed["1"]["1"]["artists"] == [("Ava Max Ray", "main")]


def test_a_whole_two_sources_join_by_different_routes_is_decided_once_for_both() -> None:
    """(s): Deezer joins Ava and its stated "Max Ray" into "Ava Max Ray", the files their Ava, Max and Ray by way of
    "Ava Max". "Max Ray" is a part of Deezer's join of that whole, so it stops neither: one name, both sources'."""
    claims = [
        store_claim("Deezer", "Ava", "main", assumed=False),
        store_claim("Deezer", "Max Ray", "main", assumed=False),
        files_claim("Ava"),
        files_claim("Max"),
        files_claim("Ray"),
    ]

    assert decided(claims, [("Ava Max", "composer"), ("Ava Max Ray", "composer")]) == [("Ava Max Ray", "main")]


@pytest.mark.parametrize(
    ("deezer_remixers", "expected"),
    [(["Garfunkel"], ["Simon", "Garfunkel"]), (["Simon", "Garfunkel"], ["Simon and Garfunkel"])],
    ids=["one part from each source: two remixers", "both parts from one source: one remixer"],
)
def test_a_split_remixer_is_one_remixer_only_when_one_source_gives_both_parts(
    deezer_remixers: list[str], expected: list[str]
) -> None:
    files = two_tracks([("Bob", "main"), ("Simon", "remixer")], [("Simon and Garfunkel", "composer")])
    files["tracks"]["1"]["1"]["credited_remixers"] = ["Simon"]
    deezer = two_tracks([("Bob", "main"), *((name, "remixer") for name in deezer_remixers)], [])
    deezer["tracks"]["1"]["1"]["credited_remixers"] = deezer_remixers

    track = combine_metadatas(("Deezer", deezer), base=files)["tracks"]["1"]["1"]

    assert create_remixer_list(track) == expected


_ATOMS = ("Ava", "Max", "Ray", "Zed")
_NESTED = ("Ava Max", "Max Ray", "Ray Zed", "Ava Max Ray", "Max Ray Zed")


def _generated_kept_claims(count: int):
    """Each source claiming a random few of four names and the wholes they make, nested ones included, as remixers."""
    rng = random.Random(11883)
    for _ in range(count):
        sources = rng.sample(("files", "Deezer", "Qobuz", "MusicBrainz", "Tidal"), rng.randint(2, 5))
        yield [
            Claim(source, name, name, "remixer", assumed=False)
            for source in sources
            for name in (*_ATOMS, *_NESTED)
            if rng.random() < (0.5 if name in _ATOMS else 0.15)
        ]


def _each_source_s_joins(claims: list[Claim], to_replace) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """(source, whole, parts) for each whole a source's own repair joins (fix_artists_list over its claims)."""
    joins = []
    for source in dict.fromkeys(claim.source for claim in claims):
        theirs = {}
        fix_artists_list([(claim.name, claim.role) for claim in claims if claim.source == source], to_replace, theirs)
        joins += [(source, whole, [key for key, of in theirs.items() if of == whole]) for whole in set(theirs.values())]
    return joins


def test_a_join_is_made_only_where_none_of_its_names_is_in_another_whole() -> None:
    """#1188, (c), (z), (p) and (s): a whole is joined, every part any source's join of it takes in going into it,
    exactly when none of the names it is made of is in another whole in that role, joined or stated as one name by any
    source, the joining ones included. A stated whole that is the whole itself, or a part of any source's join of it,
    is no other whole."""
    to_replace = construct_replacement_list([(name, "composer") for name in (*_ATOMS, *_NESTED)])
    for claims in _generated_kept_claims(2000):
        joined = _joins_each_source_completes(claims, to_replace)
        wholes: dict[str, set[str]] = {}
        for _, whole, parts in _each_source_s_joins(claims, to_replace):
            wholes.setdefault(whole, set()).update(name for name, _ in parts)
        stated = {claim.name for claim in claims if " " in claim.name}
        for whole, parts in wholes.items():
            others = set(wholes) | (stated - parts)
            clear = not any(other != whole and set(other.split()) & set(whole.split()) for other in others)
            made = all(joined.get((part, "remixer")) == whole for part in parts)
            assert made == clear, (whole, ", ".join(f"{claim.source} {claim.name}" for claim in claims))
