"""#1134's fuzz: generated releases merged end to end and decided alone, every final credit traced to a claim."""

import random
from copy import deepcopy
from typing import Any

import pytest
from helpers.tagger_combine import make_tracks

from salmon import cfg
from salmon.common.credits import Claim, Role, claimed
from salmon.common.strings import same_artist_key
from salmon.tagger import combine
from salmon.tagger.combine import combine_metadatas, decide_alone
from salmon.tagger.sources import MERGE_ONLY_KEYS

# Parts and the whole they make, beside names no join touches; each with the names a store may credit it as.
NAMES = {"Ann": ["Ann.", "A. Ann"], "Bob": ["Bobby"], "Ann & Bob": ["Ann and Bob"], "Cy": ["The Cy"], "Dee": []}
ROLES: list[Role] = ["main", "main", "guest", "remixer", "producer"]
STATING = ("Qobuz", "Deezer", "Discogs")


def _release(tracks: dict) -> dict[str, Any]:
    return {
        "artists": [],
        "title": "Album",
        "group_year": "2026",
        "year": "2026",
        "date": None,
        "edition_title": None,
        "label": None,
        "catno": None,
        "rls_type": None,
        "genres": [],
        "format": "FLAC",
        "encoding": "Lossless",
        "encoding_vbr": False,
        "scene": False,
        "source": "WEB",
        "cover": None,
        "upc": None,
        "comment": None,
        "urls": [],
        "tracks": tracks,
    }


def _credits(rng: random.Random, count: int) -> list[tuple[str, Role]]:
    credits: list[tuple[str, Role]] = [
        (rng.choice(list(NAMES)), rng.choice(ROLES)) for _ in range(rng.randint(1, count))
    ]
    # A split whole: its parts on this track, as a store's parse or the files may give them.
    if rng.random() < 0.2:
        role = rng.choice(ROLES)
        credits = [c for c in credits if c[0] != "Ann & Bob"] + [("Ann", role), ("Bob", role)]
    return list(dict.fromkeys(credits))


def _generated(rng: random.Random, numbers: list[str]) -> tuple[dict, list[tuple[str, dict]]]:
    """The files and each store's scrape: stating stores' tracks with claims (some guessed, Discogs' with credited
    names), a non-stating store's without."""
    files = make_tracks({"1": numbers}, isrc_prefix=None)
    for track in files["1"].values():
        track["artists"] = _credits(rng, 3)
        del track["claims"]
    stores = []
    for store in rng.sample([*STATING, "Tidal"], rng.randint(1, 4)):
        tracks = make_tracks({"1": numbers}, isrc_prefix=None)
        for track in tracks["1"].values():
            # A store's own spelling of a name now and then, one the merge reads as the files' ("The Cy", "CY").
            spelled = {name: rng.choice([f"The {name}", name.upper()]) for name in NAMES if rng.random() < 0.2}
            credits = _credits(rng, 4)
            track["artists"] = list(dict.fromkeys((spelled.get(name, name), role) for name, role in credits))
            if store == "Tidal":
                del track["claims"]
                continue
            track["claims"] = [
                claimed(
                    spelled.get(name, name),
                    role,
                    assumed=rng.random() < 0.3,
                    credited_as=rng.choice(NAMES[name])
                    if store == "Discogs" and NAMES[name] and rng.random() < 0.4
                    else None,
                )
                for name, role in dict.fromkeys(credits)
            ]
        stores.append((store, _release(tracks)))
    return _release(files), stores


def _classes(claims: list[Claim], corrections: dict[str, str]) -> dict[str, str]:
    """Each spelling's key on a track to its artist's: joined through every claim's credited name, and each correction
    (`corrections`: a name as configured, to the name it is written as)."""
    parent: dict[str, str] = {}

    def find(key: str) -> str:
        while parent.get(key, key) != key:
            key = parent[key]
        return key

    # A correction applies to an artist's spelling, so to every name the merge reads as the corrected one.
    pairs = [(claim.name, claim.credited_as) for claim in claims] + list(corrections.items())
    keys = set()
    for one, other in pairs:
        first, second = same_artist_key(one), same_artist_key(other)
        keys.update([first, second])
        if find(first) != find(second):
            parent[find(second)] = find(first)
    return {key: find(key) for key in keys}


def _traced(credit: tuple[str, str], claims: list[Claim], corrections: dict[str, str]) -> bool:
    """Whether a final credit has a claim in its role under a spelling the merge reads as its artist's, or is a whole
    each of whose parts (" & ") one source claims (#1188)."""
    classes = _classes(claims, corrections)

    def key(spelling: str) -> str:
        return classes.get(same_artist_key(spelling), same_artist_key(spelling))

    by_source: dict[str, set[tuple[str, Role | None]]] = {}
    for claim in claims:
        by_source.setdefault(claim.source, set()).add((key(claim.name), claim.role))
    name, role = credit
    parts = name.split(" & ") if " & " in name else [name]
    return any((key(name), role) in claimed for claimed in by_source.values()) or any(
        all((key(part), role) in claimed for part in parts) for claimed in by_source.values()
    )


def _check(tracks: dict, recorded: dict, corrections: dict[str, str], seed: int, merged: bool = True) -> None:
    for disc, disc_tracks in tracks.items():
        for num, track in disc_tracks.items():
            for credit in track["artists"]:
                assert _traced(credit, recorded[disc, num], corrections), (seed, credit, recorded[disc, num])
            keys = [(same_artist_key(name), role) for name, role in track["artists"]]
            assert len(keys) == len(set(keys)), (seed, track["artists"])
            # decide_alone leaves the merge-only keys for run_metadata to drop; the merge drops its own.
            assert not merged or not set(MERGE_ONLY_KEYS) & set(track), (seed, set(MERGE_ONLY_KEYS) & set(track))


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict:
    """The claims each decision weighs, by (disc, number), as _decide_credits reads them."""
    seen: dict = {}
    decide = combine._decide_credits

    def recording(tracks, claims, base_source, corrected=False):
        seen.clear()
        for disc, disc_tracks in tracks.items():
            for num, track in disc_tracks.items():
                seen[disc, num] = list(claims.get(id(track)) or combine._claims_of(track, base_source))
        return decide(tracks, claims, base_source, corrected)

    monkeypatch.setattr(combine, "_decide_credits", recording)
    return seen


def test_every_credit_a_generated_merge_writes_comes_from_a_claim(
    monkeypatch: pytest.MonkeyPatch, recorded: dict
) -> None:
    rng = random.Random(1134)
    for seed in range(600):
        corrections = {"Bob": "Robert"} if rng.random() < 0.3 else {}
        monkeypatch.setattr(cfg.metadata.corrections, "artists", corrections)
        files, stores = _generated(rng, [str(n) for n in range(1, rng.randint(1, 3) + 1)])

        merged = combine_metadatas(*deepcopy(stores), base=files)

        _check(merged["tracks"], recorded, corrections, seed)


def test_every_credit_a_generated_scrape_decided_alone_writes_comes_from_a_claim(recorded: dict) -> None:
    rng = random.Random(1135)
    for seed in range(600):
        _, stores = _generated(rng, ["1", "2"])
        stating = [(store, scrape) for store, scrape in stores if store in STATING]
        if not stating:
            continue
        store, scrape = stating[0]

        decide_alone(scrape, store)

        _check(scrape["tracks"], recorded, {}, seed, merged=False)
