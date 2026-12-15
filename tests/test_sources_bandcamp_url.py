"""Bandcamp's link pattern takes any host, for artists' own domains, but never another store's: a Spotify album link
has Bandcamp's form ("https://open.spotify.com/album/...") and was scraped, and described, as Bandcamp."""

import pytest

from salmon.sources import BandcampBase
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
        # A host is read as IDNA writes it, as a browser asks DNS for it: full-width letters and dots are ASCII ones.
        pytest.param("https://\uff53\uff50\uff4f\uff54\uff49\uff46\uff59.com/album/x", id="spotify-full-width"),
        pytest.param("https://open.spotify\u3002com/album/x", id="spotify-ideographic-dot"),
        pytest.param("https://open.spotify\uff0ecom/album/x", id="spotify-full-width-dot"),
        # Stores salmon neither reads nor names a link by.
        pytest.param("https://web.napster.com/album/alb.123456789", id="napster"),
        pytest.param("https://music.yandex.ru/album/123456", id="yandex-music"),
        pytest.param("https://music.yandex.com/album/123456/track/7890", id="yandex-music-track"),
        # A host no one can reach is no artist's site.
        pytest.param("https://open..spotify.com/album/x", id="empty-label"),
        # A browser ends the host at a backslash, where urlsplit reads on to the "@": the two read different hosts.
        pytest.param("https://open.spotify.com\\@music.example.com/album/x", id="backslash-before-userinfo"),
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
        # A lookalike letter makes another domain: a dotless \u0131 is not an i once IDNA writes it.
        pytest.param("https://spot\u0131fy.com/album/some-album", id="dotless-i-lookalike"),
        pytest.param("https://m\u00fasica.example/album/some-album", id="unicode-own-domain"),
    ],
)
def test_a_bandcamp_link_on_any_other_host_stays_bandcamps(url) -> None:
    assert matching_source(url) == "Bandcamp"


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://listen.tidal.com/album/12345678", id="tidal-listen"),
        pytest.param(
            "https://\uff4f\uff50\uff45\uff4e.\uff53\uff50\uff4f\uff54\uff49\uff46\uff59.com/album/x", id="full-width"
        ),
        pytest.param("https://music.amazon.co.uk/albums/B0ABCDEFGH/track/x", id="link-only-store"),
    ],
)
def test_bandcamps_pattern_neither_matches_nor_finds_another_stores_link(url) -> None:
    # Callers use the pattern as a compiled one: matching_source and the merge match, an album's identity searches.
    assert BandcampBase.regex.match(url) is None
    assert BandcampBase.regex.search(url) is None


def test_bandcamps_pattern_gives_the_groups_of_an_artists_link() -> None:
    match = BandcampBase.regex.search("https://Artist.bandcamp.com/album/some-album/")
    assert match is not None
    assert match.groups() == ("Artist.bandcamp.com", "album", "some-album")
