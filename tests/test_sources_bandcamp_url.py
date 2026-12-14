"""Bandcamp's link pattern takes any host, for artists' own domains, but never another store's: a Spotify album link
has Bandcamp's form ("https://open.spotify.com/album/...") and was scraped, and described, as Bandcamp."""

import pytest

from salmon.tagger.sources import matching_source


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-album"),
        pytest.param("https://open.spotify.com/track/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-track"),
        pytest.param("https://play.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-play"),
        pytest.param("https://OPEN.SPOTIFY.COM/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-upper-case"),
        pytest.param("https://spotify.com:443/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-port"),
        # An empty port is a valid port.
        pytest.param("https://open.spotify.com:/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-empty-port"),
        # A host may end with the root's dot, and is the same host.
        pytest.param("https://open.spotify.com./album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-root-dot"),
        pytest.param("https://open.spotify.com.:443/album/4aawyAB9vmqN3uQ7FjRGTy", id="spotify-root-dot-port"),
        # The host may end at a query or a fragment instead of a slash.
        pytest.param("https://open.spotify.com?next=/album/x", id="spotify-query-host-end"),
        pytest.param("https://open.spotify.com#next/album/x", id="spotify-fragment-host-end"),
        # The scraped stores' links that their own patterns leave out.
        pytest.param("https://www.beatport.com/track/some-track/12345678", id="beatport-track"),
        pytest.param("https://open.qobuz.com/track/12345678", id="qobuz-track"),
        # A userinfo before the host is not the host.
        pytest.param("https://listener@spotify.com/album/x", id="spotify-userinfo"),
        pytest.param("https://listener:secret@open.spotify.com:443/album/x", id="spotify-userinfo-password-port"),
        pytest.param("https://listener@www.beatport.com/track/some-track/12345678", id="beatport-userinfo"),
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
        # A userinfo on an artist's domain, or one that holds a store's name, does not change the host.
        pytest.param("https://listener@artist.bandcamp.com/album/some-album", id="bandcamp-userinfo"),
        pytest.param("https://spotify.com@music.example.com/album/some-album", id="store-name-as-userinfo"),
        # A store's name in the query or fragment is not the host.
        pytest.param("https://music.example.com?release=@spotify.com/album/x", id="store-name-in-query"),
        pytest.param("https://music.example.com#@spotify.com/album/x", id="store-name-in-fragment"),
    ],
)
def test_a_bandcamp_link_on_any_other_host_stays_bandcamps(url) -> None:
    assert matching_source(url) == "Bandcamp"
