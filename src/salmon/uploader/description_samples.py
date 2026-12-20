"""The sample releases `salmon descgen --sample` writes with the user's templates (#1287): between them, every
variable a template gets holds something, so a template's author sees all it can write, whatever the release.

A sample is local data: it reads no file and sends no request. Each is built by the functions a real run builds its
description with (description_context's group_description and torrent_description), so what they work out (the total
length, the links, the encode, the spectrals' names) is worked out as in an upload. `options` is the user's own
`[upload.description]`, as in an upload.

One sample per kind of description, as a real upload never has a lossless and a lossy torrent's data, or a hybrid's
and one encode's, in one description:

- group: the group description of a two-disc release, every credit role on it, guests, a remixer, links, an edition.
- torrent: a lossless torrent's description, 16-bit 44.1 kHz, with spectrals, lossy notes, a downconversion and links.
- encode: a lossy torrent's description, an MP3 transcode.
- hybrid: a hybrid's, a WEB release straight from the store whose tracks differ in bit depth and sample rate.
- dsd: a DSD torrent's description, DSD64, with spectrals.

The torrent and encode samples are folders converted earlier and uploaded on their own (`conversion.with_source`
false), so salmon's template writes every part of them. tests/test_rule_description_samples.py fails when a field a
template gets is filled by no sample.
"""

from collections.abc import Callable
from typing import Any, Literal, get_args

from salmon.tagger.audio_info import is_hybrid
from salmon.uploader.description import write_torrent_description
from salmon.uploader.description_context import (
    Credit,
    GroupDescription,
    TorrentDescription,
    TracklistLine,
    downconversion,
    format_tracklist_artists,
    group_description,
    torrent_description,
    transcode,
)
from salmon.uploader.description_templates import GROUP_TEMPLATE, render

Sample = Literal["group", "torrent", "encode", "hybrid", "dsd"]
SAMPLES: tuple[Sample, ...] = get_args(Sample)

_ARTIST = "Sample Artist"
_REMIXER = "Remy Mixer"
_GUEST = "Gina Guest"

# The release's links: two stores (named with their icons), one the torrents' source, and a site of the artist's.
_SOURCE_URL = "https://www.qobuz.com/us-en/album/sample-album/smpl0001"
_URLS = (
    _SOURCE_URL,
    "https://tidal.com/browse/album/123456789",
    "https://www.example.com/sample-artist/sample-album",
)
# The FLAC torrent each torrent sample was converted from.
_SOURCE_TORRENT = "https://tracker.example/torrents.php?torrentid=123456"
_IMAGE = "https://example.invalid/spectrals"

# The release, as metadata holds it (tagger.pre_data.EMPTY_METADATA's keys), every credit role on it.
_RELEASE: dict[str, Any] = {
    "title": "Sample Album",
    "artists": [
        (_ARTIST, "main"),
        (_GUEST, "guest"),
        (_REMIXER, "remixer"),
        ("Clara Composer", "composer"),
        ("Conrad Conductor", "conductor"),
        ("DJ Compiler", "djcompiler"),
        ("Pat Producer", "producer"),
        ("Arlo Arranger", "arranger"),
    ],
    "group_year": 2019,
    "year": 2024,
    "date": "2024-05-17",
    "edition_title": "Deluxe Edition",
    "label": "Sample Records",
    "catno": "SMPL-0001",
    "upc": "0123456789012",
    "rls_type": "Album",
    "genres": ["Electronic", "Ambient"],
    "format": "FLAC",
    "encoding": "24bit Lossless",
    "encoding_vbr": False,
    "source": "WEB",
    "scene": False,
    "comment": "The release's comment, as reviewed.",
    "urls": list(_URLS),
}

# The tracks: (disc, title, seconds, its credits but the album's artist and remixer, the artists its line names when
# they aren't the album's). Every track is remixed by _REMIXER, which the group description says once.
_TRACKS: tuple[tuple[int, str, int, tuple[tuple[str, str], ...], tuple[str, ...]], ...] = (
    (1, "Opening", 245, (("Clara Composer", "composer"), ("Pat Producer", "producer")), ()),
    (1, f"Second Song (feat. {_GUEST})", 312, ((_GUEST, "guest"),), ()),
    (1, "Duet [Live]", 287, (("Other Artist", "main"),), (_ARTIST, "Other Artist")),
    (2, "Suite No. 1 - I. Allegro", 421, (("Conrad Conductor", "conductor"), ("Arlo Arranger", "arranger")), ()),
    (2, "Interlude (Continuous Mix)", 198, (("DJ Compiler", "djcompiler"),), ()),
)


def _numbered() -> list[tuple[str, tuple[Any, ...]]]:
    """Each track with its number as a several-disc tracklist gives it: "01-02"."""
    numbered: list[tuple[str, tuple[Any, ...]]] = []
    for disc in sorted({track[0] for track in _TRACKS}):
        on_disc = [track for track in _TRACKS if track[0] == disc]
        numbered += [(f"{disc:02d}-{number:02d}", track) for number, track in enumerate(on_disc, 1)]
    return numbered


def _filename(number: str, title: str, extension: str) -> str:
    return f"{number} {title}.{extension}"


def sample_group() -> GroupDescription:
    """The group description's sample: two discs, a guest, a line that names its artists, one remixer of every track
    said once, and the total length."""
    lines = [
        TracklistLine(
            number,
            title,
            format_tracklist_artists(artists) if artists else None,
            seconds,
            (Credit(_ARTIST, "main"), *(Credit(name, role) for name, role in credits), Credit(_REMIXER, "remixer")),
        )
        for number, (_disc, title, seconds, credits, artists) in _numbered()
    ]
    return group_description(lines, _RELEASE["comment"], _RELEASE["urls"], [_REMIXER], _RELEASE)


def _track_data(extension: str, audio: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The tracks' audio, as gather_audio_info gives it."""
    return {
        _filename(number, title, extension): {"duration": seconds, "channels": 2, **audio}
        for number, (_disc, title, seconds, _credits, _artists) in _numbered()
    }


def _spectrals(tracks: dict[str, Any]) -> tuple[dict[int, str], dict[int, list[str]]]:
    """Spectrals of every track, as the image host gives them, by spectral ID: each full and zoomed, but the third
    track's full one only, as a spectral given by URL may be."""
    spectral_ids = dict(enumerate(tracks, 1))
    spectral_urls = {number: [f"{_IMAGE}/{number}-full.png", f"{_IMAGE}/{number}-zoom.png"] for number in spectral_ids}
    spectral_urls[3] = spectral_urls[3][:1]
    return spectral_ids, spectral_urls


def sample_torrent() -> TorrentDescription:
    """A lossless torrent's sample: 16-bit 44.1 kHz FLAC downconverted from a 24-bit 96 kHz torrent, with spectrals,
    lossy notes, its source and links."""
    tracks = _track_data("flac", {"precision": 16, "sample rate": 44100, "bit rate": 950_000})
    spectral_ids, spectral_urls = _spectrals(tracks)
    return torrent_description(
        {**_RELEASE, "encoding": "Lossless"},
        tracks,
        hybrid=False,
        metadata_urls=_RELEASE["urls"],
        spectral_urls=spectral_urls,
        spectral_ids=spectral_ids,
        lossy_comment="The lossy WEB or lossy master notes.",
        source_url=_SOURCE_URL,
        conversion=downconversion(_SOURCE_TORRENT, 44100, 16, with_source=False),
    )


def sample_encode() -> TorrentDescription:
    """A lossy torrent's sample: an MP3 V0 transcode of the FLAC torrent, with its source and links."""
    release = {**_RELEASE, "format": "MP3", "encoding": "V0 (VBR)", "encoding_vbr": True}
    return torrent_description(
        release,
        _track_data("mp3", {"precision": None, "sample rate": 44100, "bit rate": 256_000}),
        hybrid=False,
        metadata_urls=release["urls"],
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=None,
        source_url=_SOURCE_URL,
        conversion=transcode(_SOURCE_TORRENT, "V0", with_source=False),
    )


# A hybrid WEB release's tracks, as the store delivered them: (bit depth, sample rate, bitrate), in track order.
_HYBRID_AUDIO = (
    (16, 44100, 900_000),
    (16, 44100, 950_000),
    (24, 48000, 1_500_000),
    (24, 96000, 2_900_000),
    (24, 96000, 3_000_000),
)


def sample_hybrid() -> TorrentDescription:
    """A hybrid's sample: a WEB release straight from the store whose tracks differ in bit depth and sample rate (16-bit
    44.1 kHz, 24-bit 48 and 96 kHz), with spectrals, its source and links. It is labelled by its highest bit depth and
    sample rate (`highest`), and has no one `encode`."""
    tracks = {
        name: {**audio, "precision": bits, "sample rate": rate, "bit rate": bitrate}
        for (name, audio), (bits, rate, bitrate) in zip(_track_data("flac", {}).items(), _HYBRID_AUDIO, strict=True)
    }
    spectral_ids, spectral_urls = _spectrals(tracks)
    return torrent_description(
        _RELEASE,
        tracks,
        hybrid=is_hybrid(tracks),
        metadata_urls=_RELEASE["urls"],
        spectral_urls=spectral_urls,
        spectral_ids=spectral_ids,
        lossy_comment=None,
        source_url=_SOURCE_URL,
        conversion=None,
    )


def sample_dsd() -> TorrentDescription:
    """A DSD torrent's sample: DSD64 files with spectrals, its links and no conversion (salmon converts no DSD)."""
    tracks = _track_data("dsf", {"precision": 1, "sample rate": 2_822_400, "bit rate": 5_644_800})
    spectral_ids, spectral_urls = _spectrals(tracks)
    return torrent_description(
        {**_RELEASE, "format": "DSD", "encoding": "DSD64", "encoding_vbr": None},
        tracks,
        hybrid=False,
        metadata_urls=_RELEASE["urls"],
        spectral_urls=spectral_urls,
        spectral_ids=spectral_ids,
        lossy_comment=None,
        source_url=None,
        conversion=None,
    )


_TORRENT_SAMPLES: dict[Sample, Callable[[], TorrentDescription]] = {
    "torrent": sample_torrent,
    "encode": sample_encode,
    "hybrid": sample_hybrid,
    "dsd": sample_dsd,
}


def sample_contexts() -> dict[Sample, GroupDescription | TorrentDescription]:
    """Every sample's data, by its name."""
    return {"group": sample_group(), **{name: sample() for name, sample in _TORRENT_SAMPLES.items()}}


def sample_description(sample: Sample) -> str:
    """What the user's template (or salmon's) writes from a sample: the group description, or a torrent's, ending
    with the line every torrent description salmon writes ends with.

    Raises:
        DescriptionTemplateError: The template failed, naming its line.
    """
    if sample == "group":
        return render(GROUP_TEMPLATE, sample_group())
    return write_torrent_description(_TORRENT_SAMPLES[sample]())
