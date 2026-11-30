"""The claims a store's scrape carries for the merge (#1134) reach no output: not the merge's result, not a scrape
shown on its own, not descgen's description. Every output comes through one of two drops of MERGE_ONLY_KEYS: the
merge's, and a lone scrape's in run_metadata."""

import copy
import json
from typing import Any

import anyio
import msgspec
import pytest
from test_artist_credit_casebook import CASES, STORES, _record, merge, parse

import salmon.commands
from salmon.commands import build_description
from salmon.tagger.combine import decide_alone
from salmon.tagger.sources import without_merge_only_keys

# A case every stating store and Discogs answer: Qobuz and Deezer state their credits, Discogs credits names (ANVs).
RECORD = _record(CASES / "getz-gilberto.toml")
SCRAPED = ("qobuz", "deezer", "discogs")


# The keys that carry a store's claims or what the merge gathers from them, written out: not MERGE_ONLY_KEYS, which a
# key left out of would leave out of the check too.
CLAIM_KEYS = {"claims", "artist_variations", "assumed_artists"}
# A claim as a scrape carries it (ScrapedClaim), wherever it might end up.
CLAIM_SHAPE = {"name", "credited_as", "role", "assumed"}


def left_behind(value: Any, at: str = "") -> list[str]:
    """Where `value` holds a claim, as a key, a claim-shaped dict or a msgspec Struct (a Claim): the merge's data, not
    an output's."""
    if isinstance(value, msgspec.Struct):
        return [at]
    if isinstance(value, dict):
        found = [f"{at}.{key}" for key in value if key in CLAIM_KEYS] + ([at] if set(value) >= CLAIM_SHAPE else [])
        return found + [where for key, item in value.items() for where in left_behind(item, f"{at}.{key}")]
    if isinstance(value, list | tuple):
        return [where for i, item in enumerate(value) for where in left_behind(item, f"{at}[{i}]")]
    return []


@pytest.mark.parametrize("store", SCRAPED)
def test_a_scrape_carries_its_claims_on_every_track_for_the_merge(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    tracks = [track for disc in parse(RECORD, store, monkeypatch)["tracks"].values() for track in disc.values()]

    assert tracks
    assert all(track["claims"] for track in tracks)


def test_as_before_the_merge_of_every_store_leaves_nothing_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    merged = merge(RECORD, monkeypatch)

    assert left_behind(merged) == []
    json.dumps(merged)


@pytest.mark.parametrize("store", SCRAPED)
def test_as_before_a_scrape_used_alone_leaves_nothing_behind(store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """As run_metadata shows it: salmon meta, salmon web's lookup."""
    alone = parse(RECORD, store, monkeypatch)
    decide_alone(alone, STORES[store])
    without_merge_only_keys(alone)

    assert left_behind(alone) == []
    json.dumps(alone)


def test_as_before_descgen_over_scrapes_carrying_claims_writes_their_credits(monkeypatch: pytest.MonkeyPatch) -> None:
    scrapes = {f"https://store.invalid/{store}": parse(RECORD, store, monkeypatch) for store in SCRAPED}
    names = {f"https://store.invalid/{store}": STORES[store] for store in SCRAPED}

    async def run_metadata(url: str, **_: Any) -> tuple[dict[str, Any], str]:
        return copy.deepcopy(scrapes[url]), names[url]

    monkeypatch.setattr(salmon.commands, "run_metadata", run_metadata)

    description = anyio.run(build_description, list(scrapes))

    assert "Stan Getz" in description
    assert "credited_as" not in description
