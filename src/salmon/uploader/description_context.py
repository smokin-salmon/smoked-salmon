"""What a description says, decided before it is written: the data the group and torrent description templates get
(description_templates). Every decision is made here or in description.py; a template only lays it out."""

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple

from salmon import cfg
from salmon.common.dsd import track_dsd_encoding
from salmon.config.validations import UploadDescription
from salmon.converter.conversions import described_source
from salmon.converter.downconverting import BitDepth, sox_commands
from salmon.converter.transcoding import Bitrate, lame_command_line
from salmon.release_notification import get_version
from salmon.sources import SOURCE_ICONS
from salmon.sources.link_only import link_only_source
from salmon.tagger.sources import matching_source, without_tracking

# The icon before a lossless torrent's bit depth and sample rate: CD quality, or anything else.
CD_QUALITY_ICON = "https://i.ibb.co/hPnL0dT/cdq.png"
HI_RES_ICON = "https://i.ibb.co/4R16Ktwx/hires.png"

SALMON_URL = "https://github.com/smokin-salmon/smoked-salmon"


def clock(seconds: int) -> str:
    """A length as a tracklist gives it, in minutes and seconds: 3723 is "62:03"."""
    return f"{seconds // 60}:{seconds % 60:02d}"


def khz(rate: float) -> str:
    """A sample rate in Hz as kHz, to one decimal: 44100 is "44.1"."""
    return f"{rate / 1000:.01f}"


def format_tracklist_artists(artists: Sequence[str]) -> str:
    """Format a track's artist list for the group description's tracklist.

    Args:
        artists: Track artist names.

    Returns:
        The joined artist names, wrapped in [artist][/artist] BBCode when the
        `artist_tags_in_tracklist` setting is on. A name containing "[" or "]" is
        left plain, since wrapping it could break the tag.
    """
    if not cfg.upload.description.artist_tags_in_tracklist:
        return ", ".join(artists)
    return ", ".join(
        f"[artist]{artist}[/artist]" if "[" not in artist and "]" not in artist else artist for artist in artists
    )


@dataclass(frozen=True)
class Credit:
    """One name a release or a track credits, and as what: main, guest, remixer, composer, conductor, djcompiler,
    producer or arranger."""

    name: str
    role: str


@dataclass(frozen=True)
class Release:
    """The release's metadata, as reviewed. Any of it may be missing: a cross-upload's group description has none."""

    title: str | None = None
    artists: tuple[Credit, ...] = ()
    group_year: int | None = None
    year: int | None = None
    date: str | None = None
    edition_title: str | None = None
    label: str | None = None
    catno: str | None = None
    upc: str | None = None
    release_type: str | None = None
    genres: tuple[str, ...] = ()
    format: str | None = None
    encoding: str | None = None
    vbr: bool | None = None
    media: str | None = None
    scene: bool = False
    comment: str | None = None
    urls: tuple[str, ...] = ()


def release_of(metadata: Mapping[str, Any]) -> Release:
    """The Release a metadata dict (tagger.pre_data.EMPTY_METADATA's keys) describes."""
    return Release(
        title=metadata.get("title"),
        artists=tuple(Credit(name, role) for name, role in metadata.get("artists") or ()),
        group_year=metadata.get("group_year"),
        year=metadata.get("year"),
        date=metadata.get("date"),
        edition_title=metadata.get("edition_title"),
        label=metadata.get("label"),
        catno=metadata.get("catno"),
        upc=metadata.get("upc"),
        release_type=metadata.get("rls_type"),
        genres=tuple(metadata.get("genres") or ()),
        format=metadata.get("format"),
        encoding=metadata.get("encoding"),
        vbr=metadata.get("encoding_vbr"),
        media=metadata.get("source"),
        scene=bool(metadata.get("scene")),
        comment=metadata.get("comment"),
        urls=tuple(metadata.get("urls") or ()),
    )


@dataclass(frozen=True)
class Link:
    """A link a description shows: to a store, by its name, or to another site, by its host."""

    url: str
    name: str
    icon: str | None  # The store's icon; None for another site.


def source_name(url: str) -> str | None:
    """The store a description names a link by, with its icon (SOURCE_ICONS): one salmon reads metadata from, or one it
    only links to, looked at first, as Bandcamp's pattern takes any host. None for any other site."""
    return link_only_source(url) or matching_source(url)


def link_to(url: str) -> Link | None:
    """The link a description shows for url; None for one with no host to name it by."""
    if name := source_name(url):
        return Link(url, name, SOURCE_ICONS[name])
    if host := re.match(r"https?://(?:www\.)?([^/]+)", url):
        return Link(url, host.group(1), None)
    return None


def described_links(urls: Sequence[str], source_url: str | None = None) -> list[Link]:
    """The release's links a description lists, each once (two forms of one store link are one), without their
    tracking and without the source's: the stores' first, then the other sites', each in the order given."""
    shown = {without_tracking(source_url.strip())} if source_url else set()
    links: list[Link] = []
    for url in urls:
        normalized = without_tracking(url.strip())
        if normalized in shown:
            continue
        shown.add(normalized)
        if link := link_to(normalized):
            links.append(link)
    return [link for link in links if link.icon] + [link for link in links if not link.icon]


@dataclass(frozen=True)
class Audio:
    """A file's audio properties."""

    bit_depth: int | None  # None for a lossy file; 1 for DSD.
    sample_rate: int  # In Hz.
    bitrate: int  # In bits per second.
    channels: int | None
    dsd: str | None  # "DSD64" and the like; None for PCM or lossy.


def audio_of(track: Mapping[str, Any]) -> Audio:
    """The Audio of a gather_audio_info entry."""
    return Audio(
        bit_depth=track["precision"],
        sample_rate=track["sample rate"],
        bitrate=track["bit rate"],
        channels=track.get("channels"),
        dsd=track_dsd_encoding(track),
    )


@dataclass(frozen=True)
class TorrentTrack:
    """One file of the torrent."""

    filename: str
    name: str  # The filename without its extension.
    seconds: int
    audio: Audio


def torrent_tracks(track_data: Mapping[str, Mapping[str, Any]]) -> list[TorrentTrack]:
    return [
        TorrentTrack(filename, os.path.splitext(filename)[0], track["duration"], audio_of(track))
        for filename, track in track_data.items()
    ]


@dataclass(frozen=True)
class Spectral:
    """One track's spectrals, as the image host gave them."""

    name: str  # The file's name, "[" and "]" made "_" so it can't break the BBCode.
    full: str
    zoomed: str | None  # A track given by URL (--spectral-url) may have its Full image only.


def spectrals_of(
    spectral_ids: Mapping[int, str] | None, spectral_urls: Mapping[int, list[str]] | None
) -> list[Spectral]:
    if not spectral_urls or not spectral_ids:
        return []
    return [
        Spectral(re.sub(r"[\[\]]", "_", spectral_ids[spec_id]), urls[0], urls[1] if len(urls) > 1 else None)
        for spec_id, urls in spectral_urls.items()
    ]


@dataclass(frozen=True)
class Conversion:
    """How the torrent's files were made from another torrent's (or the uploader's own) FLAC."""

    kind: Literal["downconversion", "transcode"]
    # Uploaded in the run that made it, after the torrent it was made from; False for a folder a converter made earlier,
    # uploaded on its own.
    with_source: bool
    source: str  # The source torrent's URL, or what salmon calls the uploader's own FLAC (described_source).
    commands: tuple[str, ...]  # The sox or lame command lines: one per rate a downconversion kept or a lame --resample.
    bit_depth: int | None = None  # A downconversion's.
    sample_rates: tuple[int, ...] = ()  # A downconversion's, in Hz.
    bitrate: str | None = None  # A transcode's: "V0" or "320".


def downconversion(
    url: str | None, sample_rate: int | Sequence[int] | None, bit_depth: BitDepth, with_source: bool
) -> Conversion | None:
    """A downconversion from the FLAC at url (see described_source) to sample_rate, several when a mixed-family folder
    kept each track's family; None with no rate, which describes no conversion."""
    if not sample_rate:
        return None
    rates = (sample_rate,) if isinstance(sample_rate, int) else tuple(sample_rate)
    commands = tuple(sox_commands(rates, bit_depth))
    return Conversion("downconversion", with_source, described_source(url), commands, bit_depth, sample_rates=rates)


def transcode(
    url: str | None, bitrate: Bitrate, with_source: bool, resamples: Sequence[str | None] = (None,)
) -> Conversion:
    """A transcode from the FLAC at url (see described_source) to MP3 at bitrate, resamples as lame_resamples gives
    them: a command for each."""
    commands = tuple(lame_command_line(bitrate, resample) for resample in resamples)
    return Conversion("transcode", with_source, described_source(url), commands, bitrate=bitrate)


@dataclass(frozen=True)
class Salmon:
    version: str | None
    url: str


def salmon_info() -> Salmon:
    return Salmon(get_version(), SALMON_URL)


class TracklistLine(NamedTuple):
    """One line of a group description's tracklist, decided (description.generate_description)."""

    number: str  # "01", or "01-03" when the release has several discs
    title: str
    artist: str | None  # None: the line leaves the artist out (#895)
    seconds: int | None  # None: the source gave no length
    credits: tuple[Credit, ...] = ()  # Everyone the track credits, as (name, role), whatever the line shows of them.


@dataclass(frozen=True)
class GroupDescription:
    """What a group description says. tracks are the tracklist's lines, decided."""

    release: Release
    tracks: Sequence[TracklistLine]
    remixed_by: tuple[str, ...]  # Who remixed every track, said once (#971); empty when not every track is.
    total_seconds: int | None  # The total length: only for more than one track, and when every one has a length.
    comment: str | None
    urls: tuple[str, ...]  # The links as given; links is what the description shows of them.
    links: list[Link]
    options: UploadDescription


def group_description(
    lines: Sequence[TracklistLine],
    comment: str | None,
    urls: Sequence[str] | None,
    remixers: Sequence[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> GroupDescription:
    """What a group description says, from its tracklist (see description.tracklist_description). The total is
    given for more than one line, and only when every line has a length, as a total of some of them would be wrong."""
    known = [line.seconds for line in lines if line.seconds is not None]
    return GroupDescription(
        release=release_of(metadata or {}),
        tracks=list(lines),
        remixed_by=tuple(remixers or ()),
        total_seconds=sum(known) if len(lines) > 1 and len(known) == len(lines) else None,
        comment=comment,
        urls=tuple(urls or ()),
        links=described_links(urls or []),
        options=cfg.upload.description,
    )


@dataclass(frozen=True)
class TorrentDescription:
    """What a torrent description says."""

    release: Release
    tracks: list[TorrentTrack]
    hybrid: bool  # Tracks of different bit depths or sample rates.
    # A hybrid's highest bit depth and highest sample rate (Hz), what it is labelled by; None when it isn't hybrid, or
    # a track has no bit depth (a lossy one).
    highest: tuple[int, int] | None
    encode: Audio | None  # The first track's, when the release isn't hybrid.
    encode_icon: str | None  # CD_QUALITY_ICON or HI_RES_ICON for a lossless encode; None for a lossy one.
    spectrals: list[Spectral]
    lossy_comment: str | None
    source: Link | None  # Where the files came from (a WEB release's store, say).
    links: list[Link]  # The release's other links.
    conversion: Conversion | None
    salmon: Salmon
    options: UploadDescription


def torrent_description(
    metadata: Mapping[str, Any],
    track_data: Mapping[str, Mapping[str, Any]],
    hybrid: bool,
    metadata_urls: Sequence[str],
    spectral_urls: Mapping[int, list[str]] | None,
    spectral_ids: Mapping[int, str] | None,
    lossy_comment: str | None,
    source_url: str | None,
    conversion: Conversion | None,
) -> TorrentDescription:
    tracks = torrent_tracks(track_data)
    encode = tracks[0].audio if tracks and not hybrid else None
    depths = [track.audio.bit_depth for track in tracks if track.audio.bit_depth is not None]
    highest = None
    if hybrid and tracks and len(depths) == len(tracks):
        highest = (max(depths), max(track.audio.sample_rate for track in tracks))
    icon = None
    if encode is not None and encode.bit_depth:
        icon = CD_QUALITY_ICON if encode.bit_depth == 16 else HI_RES_ICON
    return TorrentDescription(
        release=release_of(metadata),
        tracks=tracks,
        hybrid=hybrid,
        highest=highest,
        encode=encode,
        encode_icon=icon,
        spectrals=spectrals_of(spectral_ids, spectral_urls),
        lossy_comment=lossy_comment,
        source=link_to(source_url) if source_url is not None else None,
        links=described_links(metadata_urls, source_url),
        conversion=conversion,
        salmon=salmon_info(),
        options=cfg.upload.description,
    )
