"""A description names a store's link, after its icon, for the stores salmon reads metadata from and those it only links
to (sources.link_only); a link to any other site, by its host."""

import pytest
from helpers.conversion_descriptions import more_info

from salmon import cfg
from salmon.sources import SOURCE_ICONS
from salmon.sources.link_only import LINK_ONLY_SOURCES
from salmon.tagger.sources import METASOURCES
from salmon.uploader.description import generate_t_description, source_name

SPOTIFY = "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy"
HDTRACKS = "https://www.hdtracks.com/#/album/0123456789"


def test_every_store_a_link_is_named_by_has_an_icon() -> None:
    assert set(SOURCE_ICONS) == set(METASOURCES) | set(LINK_ONLY_SOURCES)


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://music.amazon.com/albums/B0ABCDEFGH", "Amazon Music"),
        ("https://music.amazon.co.uk/albums/B0ABCDEFGH", "Amazon Music"),
        ("https://music.amazon.com.br/albums/B0ABCDEFGH", "Amazon Music"),
        ("https://www.even.biz/releases/some-release", "EVEN"),
        (HDTRACKS, "HDtracks"),
        ("https://www.highdeftapetransfers.ca/products/some-record", "HDTT"),
        ("https://www.highdeftapetransfers.com/products/some-record", "HDTT"),
        ("https://soundcloud.com/artist/sets/some-album", "SoundCloud"),
        ("https://on.soundcloud.com/AbCdE", "SoundCloud"),
        # Spotify's links have Bandcamp's form: its pattern takes any host.
        (SPOTIFY, "Spotify"),
        ("https://OPEN.SPOTIFY.COM/track/4aawyAB9vmqN3uQ7FjRGTy", "Spotify"),
        ("https://spotify.link/AbCdE", "Spotify"),
        # A host is read as a browser reads it: full-width letters, the root's dot and a userinfo change no host.
        ("https://open.\uff53\uff50\uff4f\uff54\uff49\uff46\uff59.com/album/x", "Spotify"),
        ("https://soundcloud.com./artist/sets/some-album", "SoundCloud"),
        ("https://listener@music.youtube.com/playlist?list=OLAK5uy_abc", "YouTube Music"),
        ("https://music.youtube.com/playlist?list=OLAK5uy_abc", "YouTube Music"),
        # The stores salmon reads metadata from keep their names.
        ("https://www.deezer.com/album/322064097", "Deezer"),
        ("https://artist.bandcamp.com/album/some-album", "Bandcamp"),
    ],
)
def test_a_stores_link_is_named_by_its_store(url, name) -> None:
    assert source_name(url) == name


@pytest.mark.parametrize(
    "url",
    [
        # Amazon sells CDs and vinyl too; YouTube is not YouTube Music.
        "https://www.amazon.com/dp/B0ABCDEFGH",
        "https://www.youtube.com/watch?v=abc",
        "https://notspotify.com/albums/x",
        "https://spotify.com.example.net/albums/x",
        "https://music.amazon.com.example.net/albums/x",
        "https://example.net/?u=https://soundcloud.com/a/b",
        # A lookalike letter makes another domain.
        "https://spot\u0131fy.com/albums/x",
        # A browser ends the host at a backslash (open.spotify.com, then soundcloud.com), where urlsplit reads on to
        # the host after the "@": a link the two read differently is named by no store.
        "https://open.spotify.com\\@soundcloud.com/a/b",
        "https://soundcloud.com\\@open.spotify.com/a/b",
    ],
)
def test_a_link_to_another_site_or_a_lookalike_is_no_stores(url) -> None:
    assert source_name(url) is None


def test_more_info_shows_a_link_only_stores_icon_and_name() -> None:
    assert more_info([SPOTIFY, HDTRACKS]) == (
        f"[pad=0|3][url={SPOTIFY}][img]{SOURCE_ICONS['Spotify']}[/img] Spotify[/url][/pad] "
        f"[pad=0|3][url={HDTRACKS}][img]{SOURCE_ICONS['HDtracks']}[/img] HDtracks[/url][/pad]"
    )


@pytest.mark.parametrize("icons", [True, False])
def test_the_torrent_descriptions_source_names_a_link_only_store(monkeypatch, icons) -> None:
    monkeypatch.setattr(cfg.upload.description, "icons_in_descriptions", icons)
    description = generate_t_description(
        metadata={"date": None},
        track_data={"01. Intro.flac": {"duration": 185, "bit rate": 0, "precision": 24, "sample rate": 96000}},
        hybrid=False,
        metadata_urls=[],
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=None,
        source_url=HDTRACKS,
    )

    link = (
        f"[pad=0|3][url={HDTRACKS}][img]{SOURCE_ICONS['HDtracks']}[/img] HDtracks[/url][/pad]"
        if icons
        else f"[url={HDTRACKS}]HDtracks[/url]"
    )
    assert f"[b]Source:[/b] {link}\n" in description
