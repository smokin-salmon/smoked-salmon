import os
import re
import shutil
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import anyio
import asyncclick as click
import msgspec

from salmon import cfg
from salmon.common.constants import IMAGE_EXTENSIONS, LOSSY_EXTENSIONS
from salmon.common.dsd import DSD_EXTENSIONS
from salmon.common.files import get_audio_files, is_apple_double, is_torrent_file, process_tracks
from salmon.common.progress import Audio
from salmon.converter.conversions import (
    audio_identity,
    changed_sources,
    changed_tracks,
    conversion_of,
    missing_files,
    record_conversion,
    recorded_files,
    removed_if_unfinished,
    source_fingerprints,
    source_of,
)
from salmon.errors import InvalidSampleRate, UploadError
from salmon.tagger.audio_info import gather_audio_info
from salmon.tagger.foldername import (
    FLAC_WORD_RE,
    drop_resolution_token,
    format_matches,
    holds_resolution_token,
    resolution_token,
    swap_format_matches,
    swap_resolution_token,
)

BitDepth = Literal[16, 24]

SOX_DEPTH_ARGS: dict[BitDepth, list[str]] = {
    16: ["-R", "-G", "-b", "16"],
    24: ["-R", "-G"],
}


class ConvertItem(msgspec.Struct, frozen=True):
    """A file that needs sample rate / bit depth conversion. Its duration is in seconds, 0 when not known."""

    src: str
    dst: str
    sample_rate: int
    target_rate: int
    duration: float = 0


# ---------------------------------------------------------------------------
# Pure helper functions
# ---------------------------------------------------------------------------


def _resolve_sample_rate(sample_rate: int) -> int:
    """Determine the standard sample rate family for a given rate.

    Args:
        sample_rate: The original sample rate.

    Returns:
        44100 or 48000 depending on the rate family.

    Raises:
        InvalidSampleRate: If the rate doesn't belong to either family.
    """
    if sample_rate % 44100 == 0:
        return 44100
    if sample_rate % 48000 == 0:
        return 48000
    raise InvalidSampleRate


def _build_output_path(
    path: str,
    bit_depth: BitDepth,
    sample_rate: int | None,
    output_dir: str | None = None,
    *,
    says_bit_depth: bool = False,
) -> str:
    """Generate the output directory path based on source path and conversion params.

    Args:
        path: Source album directory path.
        bit_depth: Target bit depth.
        sample_rate: Target sample rate, or None.
        output_dir: Directory the output goes into; the source's own directory by default.
        says_bit_depth: Name the conversion with its bit depth, where the name would otherwise leave it out: "16bit
            FLAC" for a "24bit FLAC" source, not "FLAC", and a "16-44.1" token, not none. For when that name is the
            album's own.

    Returns:
        The output directory path string.
    """
    foldername = os.path.basename(path)
    # A stale resolution token, e.g. "24-192", is computed from the source's actual files, not
    # guessed at with a pattern, so it cannot also eat unrelated digits from the album title. It
    # only counts if that exact text is actually in the name; a folder that happens to be 24/96
    # inside is not the same thing as one whose name says so.
    audio_info = gather_audio_info(path)
    current_token = resolution_token(audio_info)
    has_token = holds_resolution_token(foldername, current_token)
    # A {resolution}-only name (the recommended template does not pair it with {format}) has no
    # "24bit"/"16bit FLAC" wording to rewrite: swap its token for the conversion's own one in
    # place instead of running it through the FLAC/bit-depth rewriting below.
    carries_bit_depth_wording = bool(re.search(r"\d+ ?bit FLAC", foldername, flags=re.IGNORECASE))

    if has_token and not carries_bit_depth_wording:
        target_rate = sample_rate
        if target_rate is None:
            (source_rate,) = {info["sample rate"] for info in audio_info.values()}
            target_rate = _resolve_sample_rate(source_rate)
        new_token = resolution_token({"_": {"precision": bit_depth, "sample rate": target_rate}})
        if says_bit_depth and not new_token:
            # 16/44.1 has no token of its own, which would leave the album's name without its "24-44.1".
            new_token = f"{bit_depth}-{target_rate / 1000:g}"
        if new_token:
            foldername = swap_resolution_token(foldername, current_token, new_token)
        else:
            foldername = drop_resolution_token(foldername, current_token)
        return os.path.join(output_dir or os.path.dirname(path), foldername)

    if has_token:
        # A template pairing {format} and {resolution} (e.g. "24bit FLAC 24-96"): drop the stale
        # token so the FLAC/bit-depth rewriting below does not have to work around it.
        foldername = drop_resolution_token(foldername, current_token)

    appended = not format_matches(FLAC_WORD_RE, foldername)
    if appended:
        foldername += " [FLAC]"

    if sample_rate and bit_depth == 24:
        # Straight to the "24-NN" token: a "16bit FLAC" step first would leave "16bit" in the name.
        foldername = swap_format_matches(FLAC_WORD_RE, f"24-{sample_rate / 1000:.0f}", foldername)
    elif not appended:
        foldername = swap_format_matches(
            FLAC_WORD_RE, lambda m: "FLAC" if m.group(1) and not says_bit_depth else "16bit FLAC", foldername
        )

    return os.path.join(output_dir or os.path.dirname(path), foldername)


def _collect_convert_items(
    path: str,
    new_path: str,
    sample_rate: int | None,
    targets: Mapping[str, int | None] | None = None,
) -> list[ConvertItem]:
    """Collect the FLAC files to convert and compute their output paths and target rates.

    Args:
        path: Source album directory path.
        new_path: Destination album directory path.
        sample_rate: Explicit target sample rate, or None for automatic.
        targets: Each track's own target rate, None for one left as it is, by its path in the album: a tier plan's
            (converter.tiers). None: every 24-bit file goes to sample_rate.

    Returns:
        List of ConvertItem structs.

    Raises:
        UploadError: The targets' tracks are not the album's, or one would go up to its target.
    """
    src_path = Path(path)
    dst_path = Path(new_path)
    audio_info = gather_audio_info(path)
    if targets is not None and set(targets) != set(audio_info):
        changes = [
            f"{what}: {', '.join(sorted(names))}"
            for what, names in (("gone", set(targets) - set(audio_info)), ("new", set(audio_info) - set(targets)))
            if names
        ]
        raise UploadError(
            f"Not converting {path}: its tracks changed since its conversion was planned ({'; '.join(changes)}). "
            "Run salmon on it again."
        )

    items: list[ConvertItem] = []
    for info_file, file_info in audio_info.items():
        target_rate = _target_rate(info_file, file_info, sample_rate, targets)
        if target_rate is None:
            continue
        # A plan only ever goes down: a target above the track means the file changed under its name since.
        if targets is not None and target_rate > file_info["sample rate"]:
            raise UploadError(
                f"Not converting {path}: {info_file} is at {file_info['sample rate'] / 1000:g} kHz now, below its "
                f"planned {target_rate / 1000:g} kHz; its tracks changed since its conversion was planned. "
                "Run salmon on it again."
            )
        src_file = src_path / info_file
        rel = Path(info_file)
        dst_file = dst_path / rel
        items.append(
            ConvertItem(
                src=str(src_file),
                dst=str(dst_file),
                sample_rate=file_info["sample rate"],
                target_rate=target_rate,
                duration=file_info["duration"],
            )
        )

    return items


def _target_rate(
    name: str, info: Mapping[str, Any], sample_rate: int | None, targets: Mapping[str, int | None] | None
) -> int | None:
    """The rate a track is converted to, or None when it is copied as it is."""
    if targets is not None:
        return targets[name]
    if info["precision"] != 24:
        return None
    return sample_rate or _resolve_sample_rate(info["sample rate"])


# ---------------------------------------------------------------------------
# Side-effect functions
# ---------------------------------------------------------------------------


def _validate_lossless(path: str, files: Collection[str] | None = None) -> None:
    """Validate that a folder contains no lossy audio files, and no DSD: only FLAC is converted, and another audio
    file would be copied into the output as it is.

    Args:
        path: Path to the directory to validate.
        files: The only files of the folder checked, by path in it: a cross-upload's source torrent's. None: all.

    Raises:
        click.Abort: If a lossy or DSD file is found.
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
                click.secho(f"A DSD file was found in the folder ({f}): salmon converts FLAC only.", fg="red")
                raise click.Abort


def _copy_extra_files(
    path: str,
    new_path: str,
    convert_srcs: frozenset[str],
    *,
    essential_only: bool = False,
    files: Collection[str] | None = None,
) -> None:
    """Copy non-conversion files (images, text, 16-bit audio) to the output directory, but no .torrent or macOS
    metadata file, and not the album's Spectrals folder when salmon made it: an upload moves that folder out of the
    album before its conversions are made, so none of them holds it.

    Args:
        path: Source album directory path.
        new_path: Destination album directory path.
        convert_srcs: Set of source paths that will be converted (to exclude).
        essential_only: If True, only copy image files; skip everything else.
        files: The only files of the album that may be copied, by path in it: a cross-upload's source torrent's.
            None: any.
    """
    from salmon.uploader.spectrals import made_by_salmon  # local: the uploader imports this module

    src_path = Path(path)
    dst_path = Path(new_path)
    salmon_spectrals = made_by_salmon(str(src_path / "Spectrals"))

    for p in src_path.rglob("*"):
        if not p.is_file() or str(p) in convert_srcs:
            continue
        rel = p.relative_to(src_path)
        if files is not None and rel.as_posix() not in files:
            click.secho(f"Skip  {rel} (not in the torrent)", fg="yellow")
            continue
        unwanted = (
            is_torrent_file(p.name) or is_apple_double(p.name) or (salmon_spectrals and rel.parts[0] == "Spectrals")
        )
        if unwanted or (essential_only and p.suffix.lower() not in IMAGE_EXTENSIONS):
            click.secho(f"Skip  {rel}", fg="yellow")
            continue
        out = dst_path / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        click.secho(f"Copy  {rel}", fg="cyan")
        shutil.copy(p, out)


async def _convert_audio_files(
    items: list[ConvertItem],
    bit_depth: BitDepth,
) -> None:
    """Convert audio files concurrently using sox.

    Args:
        items: List of ConvertItem structs.
        bit_depth: Target bit depth (16 or 24).
    """
    if not items:
        return

    async def _convert_one(file: str, idx: int) -> None:
        item = items[idx]
        Path(item.dst).parent.mkdir(parents=True, exist_ok=True)

        command = [
            "sox",
            item.src,
            *SOX_DEPTH_ARGS[bit_depth],
            item.dst,
            "rate",
            "-v",
            "-L",
            str(item.target_rate),
            "dither",
        ]

        result = await anyio.run_process(command, check=False)
        if result.returncode != 0:
            err = result.stderr.decode(errors="replace") if result.stderr else ""
            if err:
                click.secho(err, fg="yellow")
            raise UploadError(f"sox conversion failed for {os.path.basename(item.src)} with code {result.returncode}")

    file_paths = [item.src for item in items]
    made = _made_in_words(items, bit_depth)
    audio = Audio(made, [item.duration for item in items])
    await process_tracks(file_paths, _convert_one, f"Converting to {made}", audio=audio)


def _made_in_words(items: list[ConvertItem], bit_depth: BitDepth) -> str:
    """What a conversion makes, as its progress names it: "16-bit", "24-bit 96 kHz". A 24-bit one of several rates has
    none to name."""
    rates = {item.target_rate for item in items}
    return f"{bit_depth}-bit" + (f" {rates.pop() / 1000:g} kHz" if bit_depth == 24 and len(rates) == 1 else "")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _recorded_rate(items: list[ConvertItem]) -> int | list[int]:
    """The target sample rate as a conversion record holds it: the one rate, or each rate in order."""
    rates = sorted({item.target_rate for item in items})
    return rates[0] if len(rates) == 1 else rates


def _check_finished_conversion(path: str, new_path: str, items: list[ConvertItem], bit_depth: BitDepth) -> None:
    """Make sure new_path holds every converted file and a record that it is this conversion of path.

    The record is written after the last file, so a run that died has none. It lists the files the conversion
    wrote, under the names the folder check may have shortened since; a record from before it did is checked
    against the names this conversion would give them.

    Raises:
        UploadError: new_path is not this conversion, complete.
    """
    record = conversion_of(new_path)
    # The name alone can match: a 16-bit conversion at 44.1 kHz and at 48 kHz can share one.
    wanted = {"kind": "downconvert", "bit_depth": bit_depth, "sample_rate": _recorded_rate(items)}
    recorded = None if record is None else recorded_files(record)
    if (
        record is not None
        and os.path.realpath(record["source"]) == os.path.realpath(source_of(path))
        and all(record.get(key) == value for key, value in wanted.items())
        # A track the album gained or lost since is not in this conversion, or no longer in the album.
        and (recorded is None or _records_these_files(path, new_path, items, record, recorded))
    ):
        # Its files carry the tags and pictures the tracks had then: a retag since would go up without them.
        if changed := changed_sources(path, record):
            raise UploadError(
                f"{new_path} is salmon's conversion of this album at these settings, from before "
                f"{changed_tracks(changed)}: remove it and run again."
            )
        missing = missing_files(new_path, record)
        if missing:
            raise UploadError(
                f"{new_path} is salmon's conversion of this album at these settings, but {', '.join(missing)} "
                f"{'is' if len(missing) == 1 else 'are'} missing: remove it and run again."
            )
        if missing is not None or all(os.path.isfile(item.dst) for item in items):
            return
    raise UploadError(
        f"{new_path} is incomplete or not salmon's conversion of this album at these settings: remove it and run again."
    )


def _records_these_files(
    path: str, new_path: str, items: list[ConvertItem], record: dict[str, Any], recorded: dict[str, str]
) -> bool:
    """Whether a record lists the album's files as they are now: each one to convert, and none since gone."""
    album_files = record.get("album_files")
    if isinstance(album_files, list):
        return sorted(album_files) == sorted(get_audio_files(path))
    # A record from before records listed the album's files: --essential-only leaves 16-bit ones out of it.
    converted = {os.path.relpath(item.dst, new_path) for item in items}
    return converted <= recorded.keys() and all(os.path.isfile(os.path.join(path, source)) for source in recorded)


def _audio_of(folder: str) -> list[tuple[int, int, int, int]] | None:
    """The audio of folder's tracks (audio_identity), sorted: whatever their names and tags. None for a folder without
    tracks, or with one whose audio cannot be told so."""
    audio = [audio_identity(os.path.join(folder, name)) for name in get_audio_files(folder)]
    return None if None in audio else sorted(a for a in audio if a is not None) or None


def _holds_album(folder: str, album: list[tuple[int, int, int, int]]) -> bool:
    """Whether folder holds the album's own audio: the album itself or a copy of it. Never one salmon converted."""
    return os.path.isdir(folder) and conversion_of(folder) is None and _audio_of(folder) == album


def _output_path_of_its_own(path: str, bit_depth: BitDepth, sample_rate: int | None, output_dir: str | None) -> str:
    """The conversion's output path, which _build_output_path gives unless the album itself, or a copy of it, is there.

    An album named "[WEB FLAC]" and renamed "[WEB 24bit FLAC]" has its old name for its 16-bit one, and the rename
    copies it: the album (or a dry run's copy of it) is still there, under the name. The conversion then names its
    bit depth ("16bit FLAC"), and keeps that name for the runs after, once the album has gone from the other.

    Raises:
        UploadError: The album, or a copy of it, is under that name too.
    """
    new_path = _build_output_path(path, bit_depth, sample_rate, output_dir)
    named = _build_output_path(path, bit_depth, sample_rate, output_dir, says_bit_depth=True)
    if named != new_path and not os.path.isdir(new_path) and _converted_from(named, path):
        return named  # An earlier run's, made while the album was under the other name.
    if not os.path.isdir(new_path) or (album := _audio_of(path)) is None or not _holds_album(new_path, album):
        return new_path
    if named == new_path or _holds_album(named, album):
        raise UploadError(
            f"{named} holds this album, or a copy of it, under the name its {bit_depth}-bit conversion would take: "
            "move or rename that folder, or give the album another name, and run again."
        )
    return named


def _converted_from(folder: str, path: str) -> bool:
    """Whether salmon recorded folder as a conversion of the album path is (or is a run's copy of)."""
    record = conversion_of(folder)
    return record is not None and os.path.realpath(record["source"]) == os.path.realpath(source_of(path))


async def convert_folder(
    path: str,
    bit_depth: BitDepth = 16,
    sample_rate: int | None = None,
    essential_only: bool = False,
    output_dir: str | None = None,
    made: set[str] | None = None,
    files: Collection[str] | None = None,
    targets: Mapping[str, int | None] | None = None,
) -> tuple[int | None, str]:
    """Convert a folder of 24-bit FLAC files to the target bit depth.

    Args:
        path: Path to the source album directory.
        bit_depth: Target bit depth. Defaults to 16.
        sample_rate: Target sample rate. None for automatic detection.
        essential_only: If True, only image files are copied; all other extra
            files (scans, cues, logs, etc.) are skipped.
        output_dir: Directory the output goes into; the source's own directory by default.
        made: Where to add the output's path once this call starts to make it, not when it was there already.
        files: The only files of the album its other files are copied from, by path in it (see _copy_extra_files).
        targets: Each track's own target rate, None for one copied as it is (see _collect_convert_items); sample_rate
            then names the folder.

    Returns:
        Tuple of (final_sample_rate, new_folder_path).

    Raises:
        UploadError: The conversion cannot be made, or the targets' tracks are not the album's.
    """
    _validate_lossless(path, files)
    new_path = _output_path_of_its_own(path, bit_depth, sample_rate, output_dir)
    # Resolved, so a symlink on the way cannot carry the output into a library.
    if cfg.directory.protects(new_path):
        raise UploadError(f"Not converting into {new_path}: it is in library_dirs, or holds one.")

    # Before the tracks are read: one changed while the conversion runs then differs from its record.
    album_files = sorted(get_audio_files(path))
    fingerprints = source_fingerprints(path, album_files)
    items = _collect_convert_items(path, new_path, sample_rate, targets)
    if os.path.isdir(new_path):
        # Never removed: unlike a transcode's, this name can belong to a folder the user made.
        # With nothing left to convert, a record still tells an album that lost its last 24-bit track.
        if items or conversion_of(new_path) is not None:
            _check_finished_conversion(path, new_path, items, bit_depth)
        click.secho(f"{new_path} already exists.", fg="yellow")
        return sample_rate, new_path

    convert_srcs = frozenset(item.src for item in items)
    with removed_if_unfinished(new_path, made):
        _copy_extra_files(path, new_path, convert_srcs, essential_only=essential_only, files=files)
        await _convert_audio_files(items, bit_depth)

    final_rate = items[-1].target_rate if items else None
    if items:
        # Each audio file keeps its name: the converted ones, and those copied as they are.
        written = [os.path.relpath(item.dst, new_path) for item in items] + get_audio_files(new_path)
        files = {name: name for name in sorted(set(written))}
        record_conversion(
            new_path,
            source=source_of(path),
            kind="downconvert",
            bit_depth=bit_depth,
            sample_rate=_recorded_rate(items),
            files=files,
            # Every audio file of the album, the 16-bit ones copied as they are too: to tell when it gains or loses one.
            album_files=album_files,
            source_fingerprints=fingerprints,
        )
    return final_rate or sample_rate, new_path


def sox_commands(sample_rate: int | Sequence[int], bit_depth: BitDepth = 16) -> list[str]:
    """The sox command line a conversion to sample_rate ran, one per rate a mixed-family folder kept, as a
    description gives them."""
    rates = [sample_rate] if isinstance(sample_rate, int) else list(sample_rate)
    depth_args = " ".join(SOX_DEPTH_ARGS[bit_depth])
    return [f"sox input.flac {depth_args} output.flac rate -v -L {rate} dither" for rate in rates]
