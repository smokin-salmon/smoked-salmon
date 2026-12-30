import os
from collections.abc import Mapping
from typing import Any

import asyncclick as click
from mutagen import File as MutagenFile
from mutagen import MutagenError
from mutagen.dsf import DSFInfo
from mutagen.mp4 import MP4Info

from salmon.common import get_audio_files
from salmon.common.files import CompressResult, compress, process_files
from salmon.errors import UploadError


def gather_audio_info(path):
    """
    Iterate over all audio files in the directory and parse the technical
    information about the files into a dictionary.
    """
    files = get_audio_files(path)
    if not files:
        raise UploadError("No audio files found.")

    audio_info = {}
    for filename in files:
        try:
            mut = MutagenFile(os.path.join(path, filename))
        except MutagenError as e:
            raise UploadError(f"Could not read audio file: {filename} ({e})") from e
        if mut is None:
            raise UploadError(f"Could not read audio file: {filename}")
        audio_info[filename] = _parse_audio_info(mut.info)
    return audio_info


def _parse_audio_info(streaminfo):
    precision = getattr(streaminfo, "bits_per_sample", None)
    if isinstance(streaminfo, MP4Info) and streaminfo.codec != "alac":
        # mutagen gives AAC the sample entry's 16 bits: a lossy file has no bit depth.
        precision = None
    elif isinstance(streaminfo, DSFInfo):
        precision = 1  # See bit_rate: DSD is 1-bit, whichever order a DSF stores its bits in.
    return {
        "channels": streaminfo.channels,
        "sample rate": streaminfo.sample_rate,
        "bit rate": bit_rate(streaminfo),
        "precision": precision,
        "duration": int(streaminfo.length),
        # Not rounded: "duration" is 0 for a track under a second long.
        "length": streaminfo.length,
    }


def bit_rate(streaminfo: Any) -> int:
    """The stream's bitrate. A DSF's is its rate times its channels: its header gives 8 bits per sample when it stores
    its bits most significant first, and mutagen counts them, as if DSD were 8-bit."""
    if isinstance(streaminfo, DSFInfo):
        return streaminfo.sample_rate * streaminfo.channels
    return streaminfo.bitrate


def is_hybrid(audio_info: Mapping[str, Mapping[str, Any]]) -> bool:
    """Whether the files do not all share one bit depth and sample rate."""
    return len({(info["precision"], info["sample rate"]) for info in audio_info.values()}) > 1


def check_hybrid(tags):
    """Check whether or not the release has mixed precisions/sample rate."""
    if is_hybrid(tags):
        click.secho(
            "Release has mixed bit depths / sample rates. Flagging as hybrid.",
            fg="yellow",
        )
        return True
    return False


async def recompress_path(path: str, files: list[str] | None = None) -> None:
    """Recompress flacs in the directory to the configured compression level.

    Files are re-encoded in parallel, as many at once as files_at_once() says.
    A file that fails to re-encode keeps its original content untouched.

    Args:
        path: Path to the directory containing FLAC files.
        files: Relative paths (within `path`) of the FLAC files to recompress. When
            omitted, every audio file under `path` is discovered, and the whole
            folder is skipped if any of them is not a FLAC.

    Raises:
        UploadError: If one or more files failed to recompress.
    """
    if files is None:
        files = get_audio_files(path)
        if not files or not all(f.lower().endswith(".flac") for f in files):
            return click.secho("No flacs found to recompress. Skipping...", fg="red")
    filepaths = [os.path.join(path, filename) for filename in files]

    async def _compress_one(filepath: str, _idx: int) -> CompressResult:
        return await compress(filepath)

    results = await process_files(filepaths, _compress_one, "Recompressing")
    failures = [result for result in results if not result.success]
    if failures:
        for failure in failures:
            click.secho(f"Failed to recompress {failure.filepath}: {failure.error}", fg="red")
        raise UploadError(f"Failed to recompress {len(failures)} file(s).")
