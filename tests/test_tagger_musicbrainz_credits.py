"""What MusicBrainz states about a track's credits: the name each is credited as beside the artist's own (#1114), and
the roles its relations give (#1136). The parse of whole releases: tests/test_sources_musicbrainz.py.
"""

import anyio

from salmon.tagger.sources import musicbrainz as musicbrainz_tagger
from salmon.tagger.sources.musicbrainz_credits import credited_names


def _credit(credited: str, artist: str, joinphrase: str = "") -> dict:
    return {"name": credited, "joinphrase": joinphrase, "artist": {"name": artist}}


def test_a_credit_whose_name_differs_from_its_artists_is_kept_as_a_variation() -> None:
    # My Beautiful Dark Twisted Fantasy: the release credits "Kanye West", the artist is "Ye".
    credits = [_credit("Kanye West", "Ye")]

    assert credited_names(credits, ["main"]) == [{"name": "Ye", "role": "main", "anv": "Kanye West"}]


def test_a_credit_named_as_its_artist_has_no_variation() -> None:
    credits = [_credit("Lady Gaga", "Lady Gaga"), _credit("The RZA", "RZA")]

    assert credited_names(credits, ["main", "guest"]) == [{"name": "RZA", "role": "guest", "anv": "The RZA"}]


def test_a_tracks_variations_are_marked_on_it_and_nothing_is_guessed() -> None:
    track = {
        "number": "1",
        "title": "Dark Fantasy",
        "recording": {"title": "Dark Fantasy", "artist-credit": [_credit("Kanye West", "Ye")]},
    }

    tracks = anyio.run(musicbrainz_tagger.Scraper().parse_tracks, {"media": [{"position": 1, "tracks": [track]}]})

    assert tracks["1"]["1"]["artists"] == [("Ye", "main")]
    assert tracks["1"]["1"]["artist_variations"] == [{"name": "Ye", "role": "main", "anv": "Kanye West"}]
    assert tracks["1"]["1"]["assumed_artists"] == []
