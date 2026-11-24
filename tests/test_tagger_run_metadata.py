"""What a scrape shown on its own holds: run_metadata, which `salmon meta` and salmon web's metadata lookup go
through, decides its credits as a merge of one source does and leaves out what the scrapers keep only for the merge
(Discogs ANVs, a stating store's guesses). descgen's scrapes keep them, for its merge.

Discogs is a fake on 127.0.0.1: the scraper's API address is pointed at it.
"""

import json
import stat
import sys
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from asyncclick.testing import CliRunner, Result
from helpers.tagger_run_metadata import (
    GUESSED,
    RELEASE,
    RELEASE_URL,
    STATED,
    FakeDiscogs,
    pointed_at,
    stating_credits,
)

import salmon.tagger
from salmon.common.credits import guessed_credits
from salmon.errors import ScrapeError
from salmon.tagger.sources import discogs, run_metadata


def in_fake_discogs(
    monkeypatch: pytest.MonkeyPatch, run: Callable[[], Coroutine[Any, Any, Any]]
) -> tuple[Any, FakeDiscogs]:
    store = FakeDiscogs()

    async def main() -> Any:
        async with store.serving():
            pointed_at(monkeypatch, store)
            return await run()

    return anyio.run(main), store


async def scraped() -> dict[str, Any]:
    return await discogs.Scraper().scrape_release(RELEASE_URL)


def test_a_scrape_shown_on_its_own_is_decided_and_holds_nothing_only_the_merge_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decided as a merge of one source: one credit per name, the store's stated main and not the guest it guessed, on
    the track and the release."""
    stating_credits(monkeypatch)

    metadata, store = in_fake_discogs(monkeypatch, lambda: run_metadata(RELEASE_URL))

    assert store.requests == ["/releases/2520452"]
    track = metadata["tracks"]["3"]["3"]
    assert track["artists"] == [("K-Ci & JoJo", "main"), ("Club Asylum", "remixer")]
    assert metadata["artists"] == [("K-Ci & JoJo", "main"), ("Club Asylum", "remixer")]
    assert "claims" not in track
    assert "artist_variations" not in track
    # All of it is plain data: nothing in a scrape may stop it being shown as JSON.
    json.dumps(metadata)


def test_the_source_name_comes_with_the_same_scrape(monkeypatch: pytest.MonkeyPatch) -> None:
    (metadata, source), _ = in_fake_discogs(monkeypatch, lambda: run_metadata(RELEASE_URL, return_source_name=True))

    assert source == "Discogs"
    assert "claims" not in metadata["tracks"]["3"]["3"]


def test_a_scraper_still_keeps_the_names_it_credits_for_the_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    metadata, _ = in_fake_discogs(monkeypatch, scraped)

    assert [claim["credited_as"] for claim in metadata["tracks"]["3"]["3"]["claims"]] == [
        "K-Ci And JoJo",
        "Club Asylum",
    ]
    # Plain data too, so a path that does show a scrape cannot fail on it.
    json.dumps(metadata)


def test_salmon_meta_prints_no_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> Result:
        return await CliRunner().invoke(salmon.tagger.meta, [RELEASE_URL])

    result, _ = in_fake_discogs(monkeypatch, run)

    assert result.exit_code == 0, result.output
    assert "K-Ci & JoJo" in result.output
    assert "claims" not in result.output
    assert "K-Ci And JoJo" not in result.output


def test_a_scrape_for_the_merge_keeps_what_the_merge_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undecided too: the merge decides, over every source."""
    stating_credits(monkeypatch)

    (metadata, source), _ = in_fake_discogs(
        monkeypatch, lambda: run_metadata(RELEASE_URL, return_source_name=True, for_merge=True)
    )

    track = metadata["tracks"]["3"]["3"]
    assert source == "Discogs"
    assert track["artists"] == STATED
    assert guessed_credits(track["claims"]) == GUESSED
    assert [claim["credited_as"] for claim in track["claims"]] == ["K-Ci & JoJo", "K-Ci And JoJo", "Club Asylum"]
    json.dumps(metadata)


def test_a_store_that_states_its_credits_hands_them_on_as_it_read_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """No per-track rewriting in the scrape: the merge decides. The release's credits are generate_artists', as any
    store's (here main and guest are one credit per name on the track, so K-Ci & JoJo is listed once)."""
    stating_credits(monkeypatch)

    metadata, _ = in_fake_discogs(monkeypatch, scraped)

    assert metadata["tracks"]["3"]["3"]["artists"] == STATED
    assert guessed_credits(metadata["tracks"]["3"]["3"]["claims"]) == GUESSED
    assert metadata["artists"] == [("K-Ci & JoJo", "guest"), ("Club Asylum", "remixer")]


def test_a_stating_scrape_types_its_release_from_its_artists_spelled_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A compilation by two artists is an Anthology: "Bjork" and "Björk" are one of them, not a third."""
    stating_credits(monkeypatch)
    spelled_twice = [("Bjork", "main"), ("Björk", "main"), ("Carol", "main")]
    parse_tracks = discogs.Scraper.parse_tracks

    async def parsed(self: discogs.Scraper, soup: dict) -> dict:
        tracks = await parse_tracks(self, soup)
        tracks["3"]["3"]["artists"] = list(spelled_twice)
        return tracks

    monkeypatch.setattr(discogs.Scraper, "parse_tracks", parsed)

    metadata, _ = in_fake_discogs(monkeypatch, scraped)

    assert metadata["tracks"]["3"]["3"]["artists"] == spelled_twice
    assert metadata["rls_type"] == "Anthology"


def test_as_before_a_store_that_states_nothing_has_one_credit_per_name_in_its_scrape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stating_credits(monkeypatch, states=False)

    metadata, _ = in_fake_discogs(monkeypatch, scraped)

    assert metadata["tracks"]["3"]["3"]["artists"] == [("K-Ci & JoJo", "guest"), ("Club Asylum", "remixer")]


def _title_of_3_3(monkeypatch: pytest.MonkeyPatch, states: bool) -> str:
    stating_credits(monkeypatch, states=states)

    metadata, _ = in_fake_discogs(monkeypatch, scraped)
    return metadata["tracks"]["3"]["3"]["title"]


def test_a_store_that_states_its_credits_keeps_its_titles_as_it_gives_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its remixes are in its titles already (Qobuz's version): its remixer credit adds no guessed " (X Remix)"."""
    title = _title_of_3_3(monkeypatch, states=True)

    assert title == "Tell Me It's Real"


def test_as_before_a_store_that_states_nothing_has_its_remixer_added_to_a_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    title = _title_of_3_3(monkeypatch, states=False)

    assert title == "Tell Me It's Real (Club Asylum Remix)"


class TwelveTrackAlbum(FakeDiscogs):
    """A release of 12 tracks Discogs calls an album, with the title its page gives."""

    def __init__(self, title: str) -> None:
        super().__init__()
        self.title = title

    async def _answer(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.path)
        tracklist = [{"position": str(n), "type_": "track", "title": f"Track {n}"} for n in range(1, 13)]
        formats = [{"name": "File", "descriptions": ["Album"]}]
        artists = [{"name": "Artist", "anv": "", "join": ""}]
        return web.json_response(
            {**RELEASE, "title": self.title, "artists": artists, "formats": formats, "tracklist": tracklist}
        )


def _title_and_type(monkeypatch: pytest.MonkeyPatch, title: str) -> tuple[str, str]:
    store = TwelveTrackAlbum(title)

    async def main() -> dict[str, Any]:
        async with store.serving():
            pointed_at(monkeypatch, store)
            return await scraped()

    metadata = anyio.run(main)
    return metadata["title"], metadata["rls_type"]


def test_a_store_title_ending_in_single_in_brackets_is_a_single_of_the_title_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scraped = _title_and_type(monkeypatch, "Album (Single)")

    assert scraped == ("Album", "Single")


def test_as_before_a_store_title_ending_in_a_dash_and_single_is_a_single(monkeypatch: pytest.MonkeyPatch) -> None:
    scraped = _title_and_type(monkeypatch, "Album - Single")

    assert scraped == ("Album", "Single")


def test_salmon_meta_saves_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    output_path = tmp_path / "metadata.json"

    async def run() -> Result:
        return await CliRunner().invoke(
            salmon.tagger.meta,
            [RELEASE_URL, "--output", str(output_path)],
        )

    result, _ = in_fake_discogs(monkeypatch, run)

    assert result.exit_code == 0, result.output
    assert output_path.exists()

    metadata = json.loads(output_path.read_text(encoding="utf-8"))

    assert metadata["title"] == "Dance Anthems"
    track = metadata["tracks"]["3"]["3"]
    assert track["artists"] == [
        ["K-Ci & JoJo", "main"],
        ["Club Asylum", "remixer"],
    ]
    assert "claims" not in track


def test_salmon_meta_preserves_existing_output_on_write_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output_path = tmp_path / "metadata.json"
    original_contents = "This is the original file."
    output_path.write_text(original_contents, encoding="utf-8")

    def fail_dump(metadata, file, **kwargs):
        file.write('{"partial":')
        raise TypeError("Simulated JSON serialization failure")

    monkeypatch.setattr(salmon.tagger.json, "dump", fail_dump)

    async def run() -> Result:
        return await CliRunner().invoke(
            salmon.tagger.meta,
            [RELEASE_URL, "--output", str(output_path)],
        )

    result, _ = in_fake_discogs(monkeypatch, run)

    assert result.exit_code != 0
    assert isinstance(result.exception, TypeError)
    assert output_path.read_text(encoding="utf-8") == original_contents

    temporary_paths = list(tmp_path.glob(".salmon-*"))
    assert temporary_paths == []


def test_salmon_meta_exits_with_error_when_scrape_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output_path = tmp_path / "metadata.json"

    async def fail_scrape(url: str) -> dict[str, Any]:
        raise ScrapeError("Test scrape failure")

    monkeypatch.setattr(salmon.tagger, "run_metadata", fail_scrape)

    async def run() -> Result:
        return await CliRunner().invoke(
            salmon.tagger.meta,
            [RELEASE_URL, "--output", str(output_path)],
        )

    result = anyio.run(run)

    assert result.exit_code == 1
    assert "Scrape failed: Test scrape failure" in result.output
    assert not output_path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows ignores the mode")
def test_salmon_meta_preserves_existing_output_permissions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output_path = tmp_path / "metadata.json"
    output_path.write_text("Original contents", encoding="utf-8")
    output_path.chmod(0o740)

    async def run() -> Result:
        return await CliRunner().invoke(
            salmon.tagger.meta,
            [RELEASE_URL, "--output", str(output_path)],
        )

    result, _ = in_fake_discogs(monkeypatch, run)

    assert result.exit_code == 0, result.output
    assert stat.S_IMODE(output_path.stat().st_mode) == 0o740
