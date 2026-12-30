"""Small audio files and albums for tests: FLACs with no audio, written byte for byte, and silent MP3s."""

import struct
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mutagen.flac import FLAC
from mutagen.id3 import ID3, Frame

# One silent MPEG-1 Layer III frame (128 kbps, 44.1 kHz): its header, and its size in bytes.
MP3_FRAME_HEADER = bytes([0xFF, 0xFB, 0x90, 0x00])
MP3_FRAME_SIZE = 417


def write_flac(path: Path, *, bits: int = 16, rate: int = 44100, samples: int = 0, **tags: str) -> Path:
    """Write a FLAC with no audio: a STREAMINFO block saying `bits`, `rate` and `samples`, and `tags` as comments.

    Creates the parent folder. Returns `path`.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    streaminfo = struct.pack(">HH", 4096, 4096) + bytes(6)
    streaminfo += ((rate << 44) | (1 << 41) | ((bits - 1) << 36) | samples).to_bytes(8, "big") + bytes(16)
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(streaminfo).to_bytes(3, "big") + streaminfo)
    tagged = FLAC(path)
    for key, value in tags.items():
        tagged[key] = value
    tagged.save()
    return path


def album(folder: Path, *, tracks: int = 2, tags: dict[str, str] | None = None, cover: bool = False) -> Path:
    """Write `tracks` FLACs (`01.flac`, `02.flac`...) in `folder`, each tagged TRACKNUMBER plus `tags`.

    `cover=True` also writes a `cover.jpg`. Returns `folder`.
    """
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, tracks + 1):
        track_tags: dict[str, Any] = {**(tags or {}), "TRACKNUMBER": str(number)}
        write_flac(folder / f"{number:02d}.flac", **track_tags)
    if cover:
        (folder / "cover.jpg").write_bytes(b"jpeg")
    return folder


def write_mp3(path: Path, *frames: Frame, v2_version: int = 4) -> Path:
    """Write a silent MP3 with an ID3v2 tag (2.4, or 2.3) holding `frames`, or no tag when there is none.

    Creates the parent folder. Returns `path`.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((MP3_FRAME_HEADER + bytes(MP3_FRAME_SIZE - len(MP3_FRAME_HEADER))) * 3)
    if frames:
        tags = ID3()
        for frame in frames:
            tags.add(frame)
        tags.save(path, v2_version=v2_version)
    return path


def hybrid_mp3s(transcode: Callable[..., Awaitable[str]]) -> Callable[..., Awaitable[str]]:
    """The fake transcode, its two MP3s made readable, at the 44.1 and 48 kHz LAME keeps for FLACs at those rates."""

    async def transcoded(path: str, bitrate: str, *args: Any, **kwargs: Any) -> str:
        folder = await transcode(path, bitrate, *args, **kwargs)
        # The header and size of a silent 128 kbps frame at each rate.
        rates = ((MP3_FRAME_HEADER, MP3_FRAME_SIZE), (bytes([0xFF, 0xFB, 0x94, 0x00]), 384))
        for mp3, (header, size) in zip(sorted(Path(folder).glob("*.mp3")), rates, strict=True):
            mp3.write_bytes((header + bytes(size - len(header))) * 3 + bitrate.encode() * 100)
        return folder

    return transcoded
