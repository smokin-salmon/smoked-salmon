import asyncio
import contextlib
import os
import re
import shutil
import uuid
from collections.abc import Collection, Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

import anyio.lowlevel
import asyncclick as click
import msgspec
from mutagen import MutagenError, flac, mp3
from mutagen.flac import VCFLACDict
from mutagen.id3 import APIC, ID3, TXXX, Frames

from salmon import cfg, interaction
from salmon.common.constants import IMAGE_EXTENSIONS, LOSSY_EXTENSIONS
from salmon.common.dsd import DSD_EXTENSIONS
from salmon.common.files import get_audio_files, is_apple_double, is_torrent_file, process_tracks
from salmon.common.numbers import file_order_key
from salmon.common.progress import Audio
from salmon.converter.conversions import (
    changed_sources,
    changed_tracks,
    conversion_of,
    missing_files,
    record_conversion,
    recorded_files,
    refuse_if_being_written,
    remove_unless_being_written,
    removed_if_unfinished,
    source_fingerprints,
    source_of,
)
from salmon.errors import UploadError
from salmon.placement import data_directory_refusal, overlap
from salmon.tagger.audio_info import gather_audio_info
from salmon.tagger.cover import MAX_PICTURES_AND_PADDING
from salmon.tagger.foldername import (
    FLAC_WORD_RE,
    LOSSLESS_WORD_RE,
    drop_resolution_token,
    format_matches,
    resolution_token,
    swap_format_matches,
)

Bitrate = Literal["V0", "320"]

# LAME encoding presets
LAME_COMMAND_MAP: dict[Bitrate, list[str]] = {
    "V0": ["-V", "0", "--vbr-new"],
    "320": ["-h", "-b", "320"],
}

# The rate MP3s are resampled to where LAME, left to itself, would pick 48 kHz for a 44.1 kHz source.
_RESAMPLE_TO = "44.1"

SKIP_EXTENSIONS = frozenset((".cue", ".log", ".m3u", ".m3u8", ".accurip"))

# Vorbis comment → ID3v2 frame mapping
VORBIS_TO_ID3_MAP: dict[str, str] = {
    "title": "TIT2",
    "album": "TALB",
    "artist": "TPE1",
    "albumartist": "TPE2",
    "album artist": "TPE2",
    "conductor": "TPE3",
    "remixer": "TPE4",
    "composer": "TCOM",
    "tracknumber": "TRCK",
    "discnumber": "TPOS",
    "date": "TDRC",
    "comment": "COMM",
    "genre": "TCON",
    "language": "TLAN",
    "key": "TKEY",
    "bpm": "TBPM",
    "publisher": "TPUB",
    "label": "TPUB",
    "isrc": "TSRC",
}


class TranscodeItem(msgspec.Struct, frozen=True):
    """A FLAC file to be transcoded to MP3."""

    src: str
    dst: str
    flac_obj: flac.FLAC
    tags: dict[str, list[str]]


# Track number / disc number total merging map
_TOT_MAP: dict[str, frozenset[str]] = {
    "tracknumber": frozenset({"tracktotal", "totaltracks", "total tracks"}),
    "discnumber": frozenset({"disctotal", "totaldiscs", "total discs"}),
}


# ---------------------------------------------------------------------------
# Pure helper functions
# ---------------------------------------------------------------------------


def _build_output_path(path: str, bitrate: Bitrate, output_dir: str | None = None) -> str:
    """Generate the output directory path for a transcoded release.

    Args:
        path: Source album directory path.
        bitrate: Target MP3 bitrate label (e.g. "V0", "320").
        output_dir: Directory the output goes into; the source's own directory by default.

    Returns:
        The output directory path string.
    """
    to_append: list[str] = []
    foldername = os.path.basename(path)
    # Drop a stale resolution token before deriving the new name: an MP3 transcode must not keep
    # claiming a FLAC resolution such as "24-96". The token is computed from the source's actual
    # files, not guessed at with a pattern, so it cannot also eat unrelated digits from the title.
    foldername = drop_resolution_token(foldername, resolution_token(gather_audio_info(path)))

    flacs = format_matches(FLAC_WORD_RE, foldername)
    losslesses = format_matches(LOSSLESS_WORD_RE, foldername)
    if any(not _bracket_between(foldername, flac, lossless) for flac in flacs for lossless in losslesses):
        foldername = swap_format_matches(FLAC_WORD_RE, "MP3", foldername)
        foldername = swap_format_matches(LOSSLESS_WORD_RE, bitrate, foldername)
    elif flacs:
        foldername = swap_format_matches(FLAC_WORD_RE, f"MP3 {bitrate}", foldername)
    elif losslesses:
        foldername = swap_format_matches(LOSSLESS_WORD_RE, bitrate, foldername)
        to_append.append("MP3")
    else:
        to_append.append(f"MP3 {bitrate}")

    if to_append:
        foldername += f" [{' '.join(to_append)}]"

    return os.path.join(output_dir or os.path.dirname(path), foldername)


def _bracket_between(foldername: str, flac: re.Match[str], lossless: re.Match[str]) -> bool:
    """Whether the two words sit in different bracket groups: a Lossless outside the format's group is the title's."""
    between = foldername[min(flac.end(), lossless.end()) : max(flac.start(), lossless.start())]
    return any(char in "[](){}" for char in between)


def _validate_lossless(path: str, files: Collection[str] | None = None) -> None:
    """Validate that a folder contains only lossless audio files, and no DSD: only FLAC is transcoded, and another
    audio file would be copied into the output as it is.

    Args:
        path: Path to the directory to validate.
        files: The only files of the folder checked, by path in it: a cross-upload's source torrent's. None: all.

    Raises:
        click.Abort: If a lossy or DSD file is found in the folder.
    """
    for root, _, names in os.walk(path):
        for f in names:
            if files is not None and os.path.relpath(os.path.join(root, f), path).replace(os.sep, "/") not in files:
                continue
            ext = os.path.splitext(f)[1].lower()
            if ext in LOSSY_EXTENSIONS and not is_apple_double(f):
                click.secho(f"A lossy file was found in the folder ({f}).", fg="red")
                raise click.Abort
            if ext in DSD_EXTENSIONS and not is_apple_double(f):
                click.secho(f"A DSD file was found in the folder ({f}): salmon transcodes FLAC only.", fg="red")
                raise click.Abort


def _get_id3_frame(tag_name: str, tag_value: list[str]) -> TXXX:
    """Convert a Vorbis comment tag to an ID3v2 frame.

    Args:
        tag_name: Vorbis comment tag name (lowercase).
        tag_value: List of tag values.

    Returns:
        An ID3v2 frame object.
    """
    if tag_name in VORBIS_TO_ID3_MAP:
        frame_name = VORBIS_TO_ID3_MAP[tag_name]
        frame_type = Frames[frame_name]
        return frame_type(encoding=3, text=tag_value)
    if tag_name == "artists":
        # The name Picard writes; the FLAC's field names come lowercase, and every other one stays so.
        return TXXX(encoding=3, desc="ARTISTS", text=tag_value)
    if tag_name == "albumartists":
        return TXXX(encoding=3, desc="ALBUMARTISTS", text=tag_value)
    return TXXX(encoding=3, desc=tag_name, text=tag_value)


def _parse_total(value: str) -> int | None:
    """Read one track or disc total value.

    Args:
        value: The raw tag value, such as ``12`` or ``12/12``.

    Returns:
        The total, or None for an empty value.

    Raises:
        ValueError: If the value is not a total.
    """
    stripped = value.strip()
    if not stripped:
        return None
    if "/" in stripped:
        parts = stripped.split("/")
        if len(parts) != 2 or not parts[1].strip():
            raise ValueError(value)
        stripped = parts[1].strip()
    return int(stripped)


def _prepare_tags(tags: dict[str, list[str]]) -> dict[str, list[str]]:
    """Clean and normalize FLAC tags for ID3 conversion.

    Removes replaygain and encoder tags, merges track/disc totals.

    Args:
        tags: Raw tag dictionary from FLAC file.

    Returns:
        New cleaned tag dictionary.

    Raises:
        UploadError: If conflicting or invalid total values are found.
    """
    # Filter out unwanted tags
    result = {k: v for k, v in tags.items() if not k.startswith("replaygain") and k != "encoder"}

    # Merge track/disc totals into number tags
    for tag, tots in _TOT_MAP.items():
        if tag not in result:
            continue
        used = tots & result.keys()
        if not used:
            continue

        tot_vals: set[int] = set()
        invalid_entries: list[tuple[str, str]] = []
        for t in sorted(used):
            for raw_val in result[t]:
                try:
                    total = _parse_total(raw_val)
                except ValueError:
                    invalid_entries.append((t, raw_val))
                    continue
                if total is not None:
                    tot_vals.add(total)

        if invalid_entries:
            details = ", ".join(f"{name}={value!r}" for name, value in invalid_entries)
            raise UploadError(f"Non-integer total values for {tag}: {details}")

        # Remove total keys
        result = {k: v for k, v in result.items() if k not in used}

        if len(tot_vals) == 1:
            total = str(tot_vals.pop())
            # A number tag may already carry a total (TRACKNUMBER=1/12): keep only the number.
            nr = result[tag][0].split("/")[0].strip()
            result = {**result, tag: [f"{nr}/{total}"]}
        elif len(tot_vals) > 1:
            raise UploadError(f"conflicting values of {' and '.join(sorted(used))}")

    return result


def _parse_flac_tags(flac_path: Path) -> tuple[flac.FLAC, dict[str, list[str]]]:
    """Read a FLAC file and extract its cleaned tags.

    Args:
        flac_path: Path to the FLAC file.

    Returns:
        Tuple of (FLAC object, cleaned tag dictionary).

    Raises:
        ValueError: If FLAC file has no tags or unexpected tag type.
    """
    fl = flac.FLAC(flac_path)
    tags = fl.tags
    if tags is None:
        raise ValueError(f"FLAC file has no tags: {flac_path}")
    if not isinstance(tags, VCFLACDict):
        raise ValueError(f"FLAC tags are not VCommentDict: {flac_path}")
    return fl, _prepare_tags(tags.as_dict())


def _collect_transcode_items(
    path: str,
    new_path: str,
) -> list[TranscodeItem]:
    """Collect all FLAC files and compute their output paths and tags.

    Args:
        path: Source album directory path.
        new_path: Destination album directory path.

    Returns:
        List of TranscodeItem structs.

    Raises:
        UploadError: If a file's tags cannot be converted, naming that file.
    """
    src_path = Path(path)
    dst_path = Path(new_path)
    items: list[TranscodeItem] = []

    # Any case, as _copy_extra_files skips them: a .FLAC track would otherwise be neither transcoded nor copied.
    flac_files = (
        p for p in src_path.rglob("*") if p.is_file() and p.suffix.lower() == ".flac" and not is_apple_double(p.name)
    )
    for flac_file in sorted(flac_files, key=lambda p: file_order_key(str(p))):
        try:
            fl, tag_dict = _parse_flac_tags(flac_file)
        except UploadError as e:
            # _prepare_tags cannot tell which track it read: name it.
            raise UploadError(f"{flac_file}: {e}") from e
        rel = flac_file.relative_to(src_path).with_suffix(".mp3")
        mp3_path = dst_path / rel
        items.append(TranscodeItem(src=str(flac_file), dst=str(mp3_path), flac_obj=fl, tags=tag_dict))

    return items


# ---------------------------------------------------------------------------
# Side-effect functions
# ---------------------------------------------------------------------------


def _copy_tags(tag_dict: dict[str, list[str]], flac_obj: flac.FLAC, mp3_path: Path) -> None:
    """Copy tags and embedded pictures from a FLAC object to an MP3 file.

    Args:
        tag_dict: Cleaned tag dictionary.
        flac_obj: Source FLAC file object.
        mp3_path: Path to the destination MP3 file.

    Raises:
        ValueError: If MP3 tags cannot be created.
    """
    mp3_thing = mp3.MP3(mp3_path)

    if not mp3_thing.tags:
        mp3_thing.add_tags()
    if mp3_thing.tags is None:
        raise ValueError(f"Failed to create tags for MP3 file: {mp3_path}")

    for k, v in tag_dict.items():
        mp3_thing.tags.add(_get_id3_frame(k, v))

    # The FLAC's limit on pictures and padding holds the whole saved tag, text and padding included: a picture
    # stays only if the tag saved with it still fits.
    for pic in flac_obj.pictures:
        frame = APIC(encoding=3, mime=pic.mime, type=pic.type, desc=pic.desc, data=pic.data)
        # add() replaces a picture with the same desc, as it always did: that one goes back if this one does not fit.
        replaced = mp3_thing.tags.get(frame.HashKey)
        mp3_thing.tags.add(frame)
        mp3_thing.save(v1=0, v2_version=4)
        if ID3(mp3_path).size > MAX_PICTURES_AND_PADDING:
            if replaced is None:
                del mp3_thing.tags[frame.HashKey]
            else:
                mp3_thing.tags.add(replaced)
            # With no padding: a later save would keep the space the picture took as padding, over the limit.
            mp3_thing.save(v1=0, v2_version=4, padding=lambda _info: 0)

    mp3_thing.save(v1=0, v2_version=4)


def _copy_extra_files(
    path: str, new_path: str, *, essential_only: bool = False, files: Collection[str] | None = None
) -> None:
    """Copy the album's top-level non-audio files to the output directory.

    By default all non-FLAC files at the top level are copied except those in SKIP_EXTENSIONS, .torrent files and
    macOS metadata files. Nothing from a subfolder is copied (artwork scans, say): the MP3s keep the cover embedded in
    the FLACs, and the audio in disc folders is transcoded, not copied.
    When essential_only is True, only image files (matching IMAGE_EXTENSIONS) are kept.

    Args:
        path: Source album directory path.
        new_path: Destination album directory path.
        essential_only: If True, only copy image files; skip everything else.
        files: The only files of the album that may be copied, by path in it: a cross-upload's source torrent's.
            None: any.
    """
    src_path = Path(path)
    dst_path = Path(new_path)

    for p in src_path.rglob("*"):
        if not p.is_file() or p.suffix.lower() == ".flac":
            continue
        rel = p.relative_to(src_path)
        if files is not None and rel.as_posix() not in files:
            click.secho(f"Skip  {rel} (not in the torrent)", fg="yellow")
            continue
        if len(rel.parts) > 1:
            click.secho(f"Skip  {rel}", fg="yellow")
            continue
        if p.suffix.lower() in SKIP_EXTENSIONS or is_torrent_file(p.name) or is_apple_double(p.name):
            click.secho(f"Skip  {rel}", fg="yellow")
            continue
        if essential_only and p.suffix.lower() not in IMAGE_EXTENSIONS:
            click.secho(f"Skip  {rel}", fg="yellow")
            continue
        click.secho(f"Copy  {rel}", fg="cyan")
        out = dst_path / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(p, out)


def _warn_if_no_cover(new_path: str, items: list[TranscodeItem]) -> None:
    """Say so when the MP3s will have no cover: no image at the output's top level and no picture in any FLAC."""
    out = Path(new_path)
    has_image = out.is_dir() and any(
        p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS - {".pdf"} and not is_apple_double(p.name)
        for p in out.iterdir()
    )
    if not has_image and not any(item.flac_obj.pictures for item in items):
        click.secho(
            "No cover: the album has no image at its top level and no FLAC has an embedded picture.", fg="yellow"
        )


def _lame_resample(sample_rate: int) -> str | None:
    """What a transcode of a track at sample_rate gives LAME's --resample; None where LAME picks the rate itself.

    LAME makes 88.2, 176.4 and 352.8 kHz into 48 kHz unless told otherwise (#1319).
    """
    return _RESAMPLE_TO if sample_rate > 48000 and sample_rate % 44100 == 0 else None


def lame_resamples(sample_rates: Iterable[int]) -> tuple[str | None, ...]:
    """The --resample values a transcode of tracks at these rates ran LAME with, each once, None (no option) first."""
    return tuple(sorted({_lame_resample(rate) for rate in sample_rates}, key=lambda value: value or "")) or (None,)


def recorded_resamples(record: dict[str, Any]) -> tuple[str | None, ...]:
    """What a transcode's record says of lame_resamples; (None,), no option, in a record from before salmon noted it."""
    values = record.get("lame_resample")
    if isinstance(values, list) and values and all(value in (None, _RESAMPLE_TO) for value in values):
        return tuple(values)
    return (None,)


def _lame_options(bitrate: Bitrate, resample: str | None) -> list[str]:
    return [*LAME_COMMAND_MAP[bitrate], *(["--resample", resample] if resample else [])]


async def _flac_to_mp3(lame_qual: Bitrate, flac_path: str, mp3_path: str, sample_rate: int) -> None:
    """Decode a FLAC file and pipe directly to LAME for MP3 encoding.

    Uses asyncio subprocesses to connect flac stdout to lame stdin,
    avoiding temporary files.

    Args:
        lame_qual: LAME quality setting key (e.g. "V0", "320").
        flac_path: Path to the source FLAC file.
        mp3_path: Destination path for the MP3 file.
        sample_rate: The source's sample rate in Hz (see _lame_resample).

    Raises:
        UploadError: If FLAC decoding or LAME encoding fails.
    """
    Path(mp3_path).parent.mkdir(parents=True, exist_ok=True)
    track = os.path.basename(flac_path)

    read_fd, write_fd = os.pipe()
    try:
        flac_proc = await asyncio.create_subprocess_exec(
            "flac",
            "-Vdsc",
            "-o",
            "-",
            flac_path,
            stdout=write_fd,
            stderr=asyncio.subprocess.PIPE,
        )
        os.close(write_fd)
        write_fd = -1

        try:
            lame_proc = await asyncio.create_subprocess_exec(
                "lame",
                *_lame_options(lame_qual, _lame_resample(sample_rate)),
                "--quiet",
                "--add-id3v2",
                "--ignore-tag-errors",
                "-",
                mp3_path,
                stdin=read_fd,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception:
            flac_proc.kill()
            await flac_proc.wait()
            raise
        os.close(read_fd)
        read_fd = -1
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if read_fd >= 0:
            os.close(read_fd)

    try:
        _, flac_err = await flac_proc.communicate()
        _, lame_err = await lame_proc.communicate()
    except BaseException:
        # Cancelled (Ctrl-C, a salmon web job): the encoders must not go on writing the MP3 after the run.
        for proc in (flac_proc, lame_proc):
            if proc.returncode is None:
                proc.kill()
        await asyncio.gather(flac_proc.wait(), lame_proc.wait(), return_exceptions=True)
        raise

    # A flac killed because lame stopped reading says nothing of why: lame's own failure does.
    if flac_proc.returncode and not (flac_proc.returncode < 0 and lame_proc.returncode):
        err = flac_err.decode(errors="replace")
        if err:
            click.secho(err, fg="yellow")
        raise UploadError(f"FLAC decoding of {track} failed with code {flac_proc.returncode}")

    if lame_proc.returncode:
        # Its message names at most the temporary file.
        reason = lame_err.decode(errors="replace").strip() or f"code {lame_proc.returncode}"
        raise UploadError(f"LAME encoding of {track} failed: {reason}")


async def _transcode_audio_files(
    items: list[TranscodeItem],
    bitrate: Bitrate,
) -> None:
    """Transcode FLAC files to MP3 concurrently.

    Args:
        items: List of TranscodeItem structs.
        bitrate: LAME quality setting key (e.g. "V0", "320").
    """
    if not items:
        return

    async def _transcode_one(file: str, idx: int) -> None:
        item = items[idx]
        # Finished and tagged before it takes its name: a later run reuses a folder with every MP3 in it. Beside the
        # MP3 and short, as its name may be as long as the filesystem allows.
        partial = Path(item.dst).with_name(f".{uuid.uuid4().hex}.part")
        try:
            await _flac_to_mp3(bitrate, item.src, str(partial), item.flac_obj.info.sample_rate)
            _copy_tags(item.tags, item.flac_obj, partial)
            os.replace(partial, item.dst)
        except BaseException:
            # The encoder's own error is the one to report, not a failed cleanup.
            with contextlib.suppress(OSError):
                partial.unlink()
            raise

    file_paths = [item.src for item in items]
    audio = Audio(bitrate, [item.flac_obj.info.length for item in items])
    await process_tracks(file_paths, _transcode_one, f"Transcoding to {bitrate}", audio=audio)


def _validate_channel_count(items: list[TranscodeItem]) -> None:
    """Refuse a source of more than two channels, before anything is written or a prior output deleted."""
    for item in items:
        if item.flac_obj.info.channels > 2:
            raise ValueError(f"{item.src} has {item.flac_obj.info.channels} channels. Cannot convert to MP3.")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def transcode_folder(
    path: str,
    bitrate: Bitrate,
    essential_only: bool = False,
    output_dir: str | None = None,
    held: Sequence[str] = (),
    made: set[str] | None = None,
    files: Collection[str] | None = None,
) -> str:
    """Transcode a lossless folder to MP3 at the specified bitrate.

    Args:
        path: Path to the directory containing lossless audio files.
        bitrate: Target MP3 bitrate (e.g. "V0", "320").
        essential_only: If True, only image files are copied; all other extra
            files (scans, cues, logs, etc.) are skipped.
        output_dir: Directory the output goes into; the source's own directory by default.
        held: Folders the run keeps (PlacedFolders.held): an output that is, holds or is inside one is refused,
            unless it is this transcode, finished.
        made: Where to add the output's path once this call starts to make it, not when it was there already.
        files: The only files of the album its other files are copied from, by path in it (see _copy_extra_files).

    Returns:
        Path to the newly created transcoded directory.
    """
    _validate_lossless(path, files)
    new_path = _build_output_path(path, bitrate, output_dir)
    # Resolved, so a symlink on the way cannot carry the output, or the removal of an incomplete one, into a library.
    if cfg.directory.protects(new_path):
        raise UploadError(f"Not transcoding into {new_path}: it is in library_dirs, or holds one.")
    if (reason := data_directory_refusal(new_path)) is not None:
        raise UploadError(f"Not transcoding into {new_path}: {reason}.")

    # Before the tags are read: a track retagged while the transcode runs then differs from its record.
    fingerprints = source_fingerprints(path, get_audio_files(path))
    # Before the overwrite below: a source that cannot be transcoded must not cost the output already there.
    items = _collect_transcode_items(path, new_path)
    _validate_channel_count(items)

    if _can_reuse(path, new_path, bitrate):
        click.secho(f"{new_path} already exists.", fg="yellow")
        return new_path
    # Before the question below: whatever the answer, a folder the run keeps is never deleted or written into.
    if (reason := overlap(new_path, *held)) is not None:
        raise UploadError(f"Not transcoding into {new_path}: {reason}.")
    if os.path.isdir(new_path):
        if not items:
            raise UploadError(f"Refusing to overwrite {new_path}: no expected MP3 output was computed.")
        # Not salmon's transcode of this album as far as it can tell, such as an upload made with another file
        # template, which may be seeding: deleted only when the user says so. -yyy takes the default, no.
        if await interaction.assume_defaults():
            raise UploadError(
                f"Not overwriting {new_path} with -yyy (upload.yes_all): it doesn't match the expected transcode, "
                "and you may be seeding it. Run without -yyy, and with upload.yes_all off, to choose."
            )
        if not await interaction.confirm(
            click.style(
                f"{new_path} exists but doesn't match the expected transcode. Delete it and re-transcode?",
                fg="magenta",
                bold=True,
            ),
            default=False,
        ):
            raise UploadError(f"Not overwriting existing folder {new_path}.")
        # A Ctrl-C, or salmon web's Cancel, at the question takes effect here, before the delete.
        await anyio.lowlevel.checkpoint()
        # Another job may have finished its own transcode here while the question waited: that one is kept.
        if _can_reuse(path, new_path, bitrate):
            click.secho(f"{new_path} already exists.", fg="yellow")
            return new_path
        click.secho(
            f"{new_path} exists but appears incomplete, re-transcoding...",
            fg="yellow",
        )
        remove_unless_being_written(new_path)

    with removed_if_unfinished(new_path, made):
        _copy_extra_files(path, new_path, essential_only=essential_only, files=files)
        _warn_if_no_cover(new_path, items)
        await _transcode_audio_files(items, bitrate)

    if items:
        files = {os.path.relpath(item.src, path): os.path.relpath(item.dst, new_path) for item in items}
        record_conversion(
            new_path,
            source=source_of(path),
            kind="transcode",
            bitrate=bitrate,
            files=files,
            lame_resample=list(lame_resamples(item.flac_obj.info.sample_rate for item in items)),
            # A source the snapshot could not read counts as one that changed, as _fingerprint reads it: "".
            source_fingerprints={name: fingerprints.get(name, "") for name in files},
        )
    return new_path


def _can_reuse(path: str, new_path: str, bitrate: Bitrate) -> bool:
    """Whether new_path is there, holding this transcode of path, complete.

    Raises:
        UploadError: new_path is still being written, however complete it looks: that job removes it if it fails.
            Or _is_finished_transcode refuses it.
    """
    if not os.path.isdir(new_path):
        return False
    refuse_if_being_written(new_path)
    return _is_finished_transcode(path, new_path, bitrate)


def _is_finished_transcode(path: str, new_path: str, bitrate: Bitrate) -> bool:
    """Whether new_path, which exists, is this transcode of path, complete; False when it is to be made again.

    salmon's record of the transcode lists the files it wrote, under the names the folder check may have shortened
    since. Only a folder with no record, a transcode that stopped before its last file, is ever made again: one with a
    record may be what a torrent seeds from. A record of another conversion (another kind, bitrate or source, or this
    album before it gained or lost a track) is refused whatever names the folder holds.

    Raises:
        UploadError: new_path has a record and is not this transcode, complete.
    """
    record = conversion_of(new_path)
    items = _collect_transcode_items(path, new_path)
    if record is not None:
        if differs := _how_record_differs(record, path, bitrate, {os.path.relpath(item.src, path) for item in items}):
            raise UploadError(f"{new_path} holds {differs}, not this transcode: remove it and run again.")
        if _made_at_48_khz(record, items):
            # Never deleted here: it may be seeding.
            raise UploadError(
                f"{new_path} holds a transcode of this album at 48 kHz, from before salmon resampled it to 44.1 kHz: "
                "remove it and run again (if you are seeding it, removing it stops that torrent)."
            )
        missing = missing_files(new_path, record)
        if missing:
            raise UploadError(
                f"{new_path} is salmon's transcode of this album at {bitrate}, but {', '.join(missing)} "
                f"{'is' if len(missing) == 1 else 'are'} missing: remove it and run again."
            )
        if missing is not None:
            return True
    # No record, or this transcode's from before salmon listed the files it wrote: the paths it would give them.
    expected_mp3s = {Path(item.dst).relative_to(new_path) for item in items}
    existing_files = {p.relative_to(new_path) for p in Path(new_path).rglob("*") if p.suffix.lower() == ".mp3"}
    if expected_mp3s and expected_mp3s <= existing_files and all(map(_at_the_resampled_rate, items)):
        return True
    if record is not None:
        raise UploadError(
            f"{new_path} is incomplete or not salmon's transcode of this album at {bitrate}: remove it and run again."
        )
    return False


def _made_at_48_khz(record: dict[str, Any], items: list[TranscodeItem]) -> bool:
    """Whether a transcode's record is of MP3s left at 48 kHz that are now resampled: from before salmon did."""
    needed = lame_resamples(item.flac_obj.info.sample_rate for item in items)
    return not set(needed) <= {None, *recorded_resamples(record)}


def _at_the_resampled_rate(item: TranscodeItem) -> bool:
    """Whether the MP3 at item.dst, which exists, has the rate a resampled track's would; True for any other track."""
    resample = _lame_resample(item.flac_obj.info.sample_rate)
    if resample is None:
        return True
    try:
        return getattr(mp3.MP3(item.dst).info, "sample_rate", None) == round(float(resample) * 1000)
    except MutagenError:
        return False


def _how_record_differs(record: dict[str, Any], path: str, bitrate: Bitrate, sources: set[str]) -> str | None:
    """What a conversion record is of, when it is not this transcode of path at bitrate; None when it is.

    ``sources`` are the files of path the transcode makes, relative to it.
    """
    if os.path.realpath(record["source"]) != os.path.realpath(source_of(path)):
        return f"a conversion of another album ({record['source']})"
    if record["kind"] != "transcode":
        return "a downconversion of this album"
    if record["bitrate"] != bitrate:
        return f"a transcode of this album at {record['bitrate']}"
    # A track the album gained or lost since is not in this transcode, or no longer in the album.
    recorded = recorded_files(record)
    if recorded is not None and recorded.keys() != sources:
        return "a transcode of this album from before its files changed"
    # Its MP3s carry the tags and pictures the tracks had then: a retag since would go up without them.
    if changed := changed_sources(path, record):
        return f"a transcode of this album from before {changed_tracks(changed)}"
    return None


def lame_command_line(bitrate: Bitrate, resample: str | None = None) -> str:
    """The command line a transcode to bitrate ran, as a description gives it; resample as lame_resamples gives it."""
    lame_command = " ".join(_lame_options(bitrate, resample))
    return f"flac -Vdsc -- input.flac | lame -S {lame_command} --ignore-tag-errors - output.mp3"
