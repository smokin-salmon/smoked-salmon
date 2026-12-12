"""Bandcamp's link pattern takes any host, for artists' own domains, but never another store's: a Spotify album link
has Bandcamp's form ("https://open.spotify.com/album/...") and was scraped, and described, as Bandcamp."""

import pytest

from salmon.tagger.sources import matching_source
from salmon.uploader.description import generate_source_links

SPOTIFY = "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy"


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(SPOTIFY, id="spotify-album"),
        pytest.param("https://open.spotify.com/track/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-track"),
        pytest.param("https://play.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-play"),
        pytest.param("https://OPEN.SPOTIFY.COM/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-upper-case"),
        pytest.param("https://spotify.com:443/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-port"),
        # A host may end with the root's dot, and is the same host.
        pytest.param("https://open.spotify.com./album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-root-dot"),
        pytest.param("https://open.spotify.com.:443/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-root-dot-port"),
        # The scraped stores' links that their own patterns leave out.
        pytest.param("https://www.beatport.com/track/some-track/12345678", id="beatport-track"),
        pytest.param("https://open.qobuz.com/track/12345678", id="qobuz-track"),
        pytest.param("https://musicbrainz.org/track/0a1b2c3d-0000-0000-0000-000000000000", id="musicbrainz-track"),
    ],
)
def test_another_stores_link_is_not_bandcamps(url) -> None:
    assert matching_source(url) != "Bandcamp"


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://artist.bandcamp.com/album/some-album", id="bandcamp"),
        pytest.param("https://artist.bandcamp.com/track/some-track", id="bandcamp-track"),
        pytest.param("https://music.example.com/album/some-album", id="own-domain"),
        # A domain that only holds a store's name, or ends with it, is no store's.
        pytest.param("https://notspotify.com/album/some-album", id="name-inside-a-domain"),
        pytest.param("https://spotify.com.example.net/album/some-album", id="name-before-a-domain"),
    ],
)
def test_a_bandcamp_link_on_any_other_host_stays_bandcamps(url) -> None:
    assert matching_source(url) == "Bandcamp"


def test_a_spotify_link_in_a_description_is_named_by_its_host() -> None:
    assert generate_source_links([SPOTIFY]) == f"[url={SPOTIFY}]open.spotify.com[/url]"
