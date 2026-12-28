import os
import re
import subprocess
import sys
import zlib
from collections import Counter
from collections.abc import Generator, Iterable
from functools import partial
from typing import Any

import anyio
import anyio.to_thread
import asyncclick as click
import cambia

from salmon import prepared
from salmon.common.constants import AUDIO_EXTENSIONS
from salmon.common.files import is_apple_double, process_files
from salmon.common.numbers import file_order_key, read_number
from salmon.errors import CRCMismatchError, EditedLogError, LogCheckSkipped, LogParserUnavailable
from salmon.tagger.tagfile import TagFile


def _get_audio_duration_sectors(filepath: str) -> int:
    """Get the duration of an audio file in whole CD sectors using PyAV.

    Works from duration_ts and time_base, with no float. For a 44.1 kHz FLAC, whose duration_ts counts samples, that
    is duration_ts / 588 (44100 samples/sec ÷ 75 sectors/sec = 588 samples/sector). A part sector at the end is not
    counted.

    Args:
        filepath: Path to the audio file.

    Returns:
        Duration in whole CD sectors.

    Raises:
        RuntimeError: If there's an error getting duration from the file.
    """
    # PyAV is imported where it decodes, so that starting salmon does not load it.
    import av

    try:
        with av.open(filepath) as container:
            audio_stream = container.streams.audio[0]
            duration_ts = audio_stream.duration
            if duration_ts is None:
                raise RuntimeError(f"Cannot determine duration_ts for {filepath}")
            # time_base converts duration_ts to seconds; then multiply by 75 for sectors
            time_base = audio_stream.time_base
            if time_base is None:
                raise RuntimeError(f"Cannot determine time_base for {filepath}")
            # time_base is a Fraction, so this is exact. Through a float, some lengths come out a sector short, and the
            # range rip's rebuild then adds a silent sector, so its CRC no longer matches the log.
            return int(duration_ts * time_base * 75)
    except (av.FFmpegError, IndexError) as e:
        raise RuntimeError(f"Error getting duration in sectors for {filepath}: {e}") from e


def _iter_pcm_chunks(filepath: str) -> Generator[bytes]:
    """Yield raw s16le PCM chunks from an audio file.

    Decodes audio frame-by-frame and yields each resampled chunk,
    keeping memory usage constant regardless of file size.

    Args:
        filepath: Path to the audio file.

    Yields:
        Raw PCM bytes per decoded frame in s16le stereo 44100Hz format.

    Raises:
        RuntimeError: If decoding fails.
    """
    import av

    try:
        resampler = av.AudioResampler(format="s16", layout="stereo", rate=44100, threads=1)
        with av.open(filepath) as container:
            for frame in container.decode(audio=0):
                for resampled_frame in resampler.resample(frame):
                    yield resampled_frame.to_ndarray().tobytes()
            # Flush the resampler
            for resampled_frame in resampler.resample(None):
                yield resampled_frame.to_ndarray().tobytes()
    except av.FFmpegError as e:
        raise RuntimeError(f"Error decoding audio from {filepath}: {e}") from e


def _crc32_from_chunks(chunks: Iterable[bytes]) -> str:
    """Calculate CRC32 incrementally from an iterable of byte chunks.

    Args:
        chunks: Iterable of raw byte chunks.

    Returns:
        CRC32 hash as uppercase 8-char hex string.
    """
    crc = 0
    for chunk in chunks:
        crc = zlib.crc32(chunk, crc)
    return format(crc & 0xFFFFFFFF, "08X")


async def _calculate_file_crc_async(filepath: str, _: Any = None) -> str:
    """Calculate CRC32 hash for a single audio file in a thread.

    Streams audio frame-by-frame to avoid loading the entire file into memory.

    Args:
        filepath: Path to the audio file.
        _: Unused parameter for compatibility with process_files interface.

    Returns:
        CRC32 hash as uppercase hex string.
    """
    return await anyio.to_thread.run_sync(lambda: _crc32_from_chunks(_iter_pcm_chunks(filepath)))


def _range_files(track_files: list[str]) -> list[str]:
    """A range rip's track files in the order of its TOC entries: salmon's one order for an album's files."""
    return sorted(track_files, key=file_order_key)


def _range_lead_sectors(first_file: str, first_entry: cambia.TocEntry) -> int:
    """The sectors before the first TOC entry that a range rip's rebuild adds as silence.

    A whole-disc range's CRC starts at sector 0, not at the first entry. A first file longer than its entry holds those
    sectors; one no longer than its entry can't.
    """
    entry_sectors = first_entry.end_sector - first_entry.start_sector + 1
    if first_entry.start_sector > 0 and _get_audio_duration_sectors(first_file) <= entry_sectors:
        return first_entry.start_sector
    return 0


def _starts_with_sound(filepath: str) -> bool:
    """Whether an audio file's first sample isn't silent."""
    # s16le stereo = 4 bytes per sample
    return any(next(_iter_pcm_chunks(filepath), b"")[:4])


def _iter_range_pcm_chunks(track_files: list[str], toc_entries: list[cambia.TocEntry]) -> Generator[bytes]:
    """Yield PCM chunks for a range rip reconstruction, including silence gaps.

    Streams audio frame-by-frame per track, inserting silence where TOC
    indicates gaps or a lead before the first track, keeping memory usage constant.

    Args:
        track_files: List of paths to track audio files.
        toc_entries: List of TOC entries from the log file.

    Yields:
        Raw PCM bytes per decoded frame or silence chunk.

    Raises:
        ValueError: If track file count doesn't match TOC entry count.
        RuntimeError: If decoding fails.
    """
    sorted_files = _range_files(track_files)

    if len(sorted_files) != len(toc_entries):
        raise ValueError(f"Mismatch: {len(sorted_files)} track files but {len(toc_entries)} TOC entries")

    lead_sectors = _range_lead_sectors(sorted_files[0], toc_entries[0])
    if lead_sectors:
        click.secho(
            f"Adding {lead_sectors / 75:.2f}s silence before the first track ({lead_sectors} sectors)", fg="yellow"
        )
        # 2,352 bytes a sector
        yield b"\x00" * (lead_sectors * 2352)

    for track_file, toc_entry in zip(sorted_files, toc_entries, strict=True):
        track_length_sectors = toc_entry.end_sector - toc_entry.start_sector + 1
        actual_duration_sectors = _get_audio_duration_sectors(track_file)

        # Yield decoded PCM chunks from the track
        yield from _iter_pcm_chunks(track_file)

        # If there's a gap after this track, yield silence
        if track_length_sectors > actual_duration_sectors:
            gap_sectors = track_length_sectors - actual_duration_sectors
            gap_samples = int(gap_sectors * 44100 / 75)

            if gap_sectors > 0:
                click.secho(
                    f"Adding {gap_sectors / 75:.2f}s silence gap ({gap_sectors} sectors, {gap_samples} samples)",
                    fg="yellow",
                )
                # s16le stereo = 4 bytes per sample
                yield b"\x00" * (gap_samples * 4)


async def _skip_if_lead_may_not_be_silent(track_files: list[str], first_entry: cambia.TocEntry) -> None:
    """Skip a range rip that mismatches with its lead rebuilt as silence, when track 1 starts with sound.

    Sound at the very start of track 1 says the lead may hold more than silence, and no log says what it holds.

    Raises:
        LogCheckSkipped: If so. A damaged rip of this shape is skipped too, so it must never read as a pass.
    """
    first_file = _range_files(track_files)[0]

    def lead_may_not_be_silent() -> bool:
        return bool(_range_lead_sectors(first_file, first_entry)) and _starts_with_sound(first_file)

    if await anyio.to_thread.run_sync(lead_may_not_be_silent):
        raise LogCheckSkipped(
            f"Range rip whose first track is at sector {first_entry.start_sector} and starts with sound, so what the "
            "range holds before it isn't known and its CRC can't be rebuilt. The audio is not verified: a damaged rip "
            "would look the same"
        )


async def _calculate_range_crc_async(track_files: list[str], toc_entries: list[cambia.TocEntry]) -> str:
    """Calculate CRC32 hash for a range rip reconstruction in a thread.

    Args:
        track_files: List of paths to track audio files.
        toc_entries: List of TOC entries from the log file.

    Returns:
        CRC32 hash as uppercase hex string.
    """
    return await anyio.to_thread.run_sync(lambda: _crc32_from_chunks(_iter_range_pcm_chunks(track_files, toc_entries)))


def _find_audio_files(path: str) -> list[str]:
    """Return every audio file under a directory, recursively.

    Args:
        path: Directory to search.

    Returns:
        Paths of the .flac, .mp3 and .m4a files found; none if the directory does not exist.

    Raises:
        OSError: If the directory, or a folder under it, cannot be read.
    """
    try:
        os.stat(path)
    except FileNotFoundError:
        return []  # e.g. the dirname of a bare "rip.log"; any other stat error propagates

    def _raise_scan_error(error: OSError) -> None:
        raise error

    audio_files: list[str] = []
    # An unreadable or vanished disc folder would otherwise pass as "audio missing" and skip the check.
    for root, _folders, files_ in os.walk(path, onerror=_raise_scan_error):
        for f in files_:
            if os.path.splitext(f.lower())[1] in AUDIO_EXTENSIONS and not is_apple_double(f):
                audio_files.append(os.path.join(root, f))
    return audio_files


def _disc_number(path: str) -> int | None:
    """Read an audio file's disc number tag.

    Args:
        path: Path to the audio file.

    Returns:
        The disc number, or None if the file has none or cannot be read.
    """
    try:
        value = TagFile(path).discnumber
    except Exception:
        return None
    return read_number(value)


def _audio_files_of_disc(audio_files: list[str], logpath: str) -> list[str]:
    """Keep the tracks of the log's disc when the files hold several discs.

    A multi-disc release kept in one folder (split_multi_disc_into_folders = false) has every
    disc's tracks next to every disc's log, each log named for its disc: rip.2.log. Checking
    that log against every track would rebuild a range rip from all discs and decode each
    disc once per log, so only the tracks tagged with the log's disc are kept.

    Args:
        audio_files: The audio files the log would be checked against.
        logpath: Path to the log file.

    Returns:
        The tracks of the log's disc, or ``audio_files`` unchanged when the log is not named
        for a disc, a file has no disc number, or the files are all of one disc.
    """
    named_for_disc = re.search(r"\.(\d+)\.log$", os.path.basename(logpath), flags=re.IGNORECASE)
    if not named_for_disc:
        return audio_files
    disc_numbers = {path: _disc_number(path) for path in audio_files}
    if None in disc_numbers.values() or len(set(disc_numbers.values())) < 2:
        return audio_files
    disc = int(named_for_disc[1])
    return [path for path, number in disc_numbers.items() if number == disc] or audio_files


async def check_log_cambia(logpath: str, basepath: str) -> None:
    """Check a log file using Cambia.

    Args:
        logpath: Path to the log file to check.
        basepath: Release folder, checked when the log's own folder holds no audio files, and
            for a log covering several discs.

    Raises:
        LogCheckSkipped: If the log's CRCs can't be checked against the audio (see each raise).
        EditedLogError: If a log's checksum shows it was edited.
        CRCMismatchError: If the audio doesn't match the log's CRCs.
        Exception: Any other error means the audio could not be verified.
    """
    cambia_output = await parse_log_file(logpath)

    score = log_score(cambia_output)
    if score is None:
        click.secho("Could not read the log score; checking its CRCs anyway.", fg="yellow")
    elif score < 100:
        click.secho(f"Log Score: {score} (The torrent will be trumpable)", fg="yellow", bold=True)
    else:
        click.secho(f"Log Score: {score}", fg="green")

    integrity = log_checksum(cambia_output)
    if integrity == cambia.Integrity.Mismatch:
        raise EditedLogError("Edited logs")
    elif integrity == cambia.Integrity.Unknown:
        click.secho("Lacking a valid checksum. The torrent will be marked as trumpable.", fg="yellow")

    await verify_log_crcs(cambia_output, logpath, basepath)
    click.secho("All CRC values match the log file.", fg="green")


# Some malformed logs make cambia panic, which aborts the process (and under salmon web, the server): no except
# catches it. So a child parses each log first, and only a log it got through is parsed here. The child says when it
# holds the log: one that ends before that could not start. A ValueError is no panic: the child exits cleanly, and
# parsing here raises it again with cambia's message.
_PARSE_IN_A_CHILD = """
import sys, cambia
raw = sys.stdin.buffer.read()
print("started", flush=True)
try:
    cambia.parse_log_content(raw)
except ValueError:
    pass
"""
PARSE_SECONDS = 30


async def parse_log_file(logpath: str) -> Any:
    """parse_log for the log at logpath.

    Raises:
        LogCheckSkipped: As parse_log.
        OSError: If it cannot be read.
    """
    return await parse_log(await anyio.Path(logpath).read_bytes(), logpath)


async def parse_log(raw: bytes, name: str) -> Any:
    """Parse a rip log with cambia, once a child process has got through it within PARSE_SECONDS.

    Args:
        raw: The log file's bytes.
        name: What the error calls the log.

    Raises:
        LogCheckSkipped: If cambia cannot parse it, or would crash or hang on it.
        LogParserUnavailable: If the parse was not the log's to fail: the child did not start, got no threads or was
            killed by the system.
    """
    # The child imports from where salmon does, and -P keeps the working folder (an album's) off that path.
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(entry for entry in sys.path if entry)}
    command = [sys.executable, "-P", "-c", _PARSE_IN_A_CHILD]
    # subprocess.run rather than anyio's: it gives an empty log a pipe too (not salmon's own input), and keeps the
    # child's output when it ends before reading a large one.
    run = partial(subprocess.run, command, input=raw, capture_output=True, env=env, timeout=PARSE_SECONDS, check=False)
    try:
        # A cancel does not wait for the thread: its child is still killed at the time limit.
        child = await anyio.to_thread.run_sync(run, abandon_on_cancel=True)
    except subprocess.TimeoutExpired as e:
        if b"started" not in (e.stdout or b"").splitlines():
            raise _parser_unavailable(name, f"it did not start within {e.timeout} s") from e
        raise LogCheckSkipped(f"Could not parse {name}: cambia did not finish reading it within {e.timeout} s.") from e
    except OSError as e:
        raise _parser_unavailable(name, str(e)) from e
    if child.returncode != 0:
        said = child.stderr.decode(errors="replace").strip().splitlines()
        said = [line for line in said if not line.startswith("note: run with")]
        last = said[-1] if said else f"exit code {child.returncode}"
        # cambia starts its threads as it parses, so this one comes after the child holds the log.
        # -9 is the system's kill (out of memory, say), not a crash.
        if b"started" not in child.stdout.splitlines() or child.returncode == -9 or "ThreadPoolBuildError" in last:
            raise _parser_unavailable(name, last)
        raise LogCheckSkipped(f"Could not parse {name}: cambia crashed on it.")
    try:
        return await anyio.to_thread.run_sync(cambia.parse_log_content, raw)
    except ValueError as e:
        raise LogCheckSkipped(f"Could not parse {name}: {e}") from e


def _parser_unavailable(name: str, reason: str) -> LogParserUnavailable:
    return LogParserUnavailable(
        f"Could not parse {name}: salmon's log parser could not run, a problem with salmon or the system and not with "
        f"the log ({reason})."
    )


def log_score(cambia_output: Any) -> int | None:
    """The log's combined score, or None if cambia gave none."""
    try:
        return int(cambia_output.evaluation_combined[0].combined_score)
    except (IndexError, ValueError):
        return None


def log_checksum(cambia_output: Any) -> cambia.Integrity:
    """Mismatch if any appended log's checksum fails, else Unknown if any has none, else Match.

    Every appended log carries its own checksum; an edited rerip log must not pass on the first one's.
    """
    integrities = [parsed_log.checksum.integrity for parsed_log in cambia_output.parsed.parsed_logs]
    if cambia.Integrity.Mismatch in integrities:
        return cambia.Integrity.Mismatch
    if cambia.Integrity.Unknown in integrities:
        return cambia.Integrity.Unknown
    return cambia.Integrity.Match


async def verify_log_crcs(cambia_output: Any, logpath: str, basepath: str) -> None:
    """Check the audio against the CRCs of a parsed log.

    Args:
        cambia_output: What parse_log returned for the log.
        logpath: Path to the log file.
        basepath: Release folder, as for check_log_cambia.

    Raises:
        LogCheckSkipped: If the log's CRCs can't be checked against the audio (see each raise).
        CRCMismatchError: If the audio doesn't match the log's CRCs.
        Exception: Any other error means the audio could not be verified.
    """
    parsed_logs = cambia_output.parsed.parsed_logs
    # A log without a TOC has an empty disc id, so appended logs of different discs would merge.
    if len(parsed_logs) > 1 and not all(pl.toc.accurip_tocid.hash for pl in parsed_logs):
        raise LogCheckSkipped("Appended logs without a TOC: can't tell which disc each track is on.")

    # Appended rerip logs: last log per (disc, track) wins. Key on the disc's TOC id
    # so a second disc's track numbers don't overwrite the first's (#358).
    last_copy_hash: dict[tuple[str, int], str] = {}
    last_is_range: dict[tuple[str, int], bool] = {}
    for parsed_log in parsed_logs:
        disc_id = parsed_log.toc.accurip_tocid.hash
        for track in parsed_log.tracks:
            last_copy_hash[(disc_id, track.num)] = track.test_and_copy.copy_hash
            last_is_range[(disc_id, track.num)] = track.is_range
    if not last_copy_hash:
        raise LogCheckSkipped("The log lists no tracks, so there are no CRCs to check.")
    expected_crcs = Counter(last_copy_hash.values())

    # A single-disc log is checked against the audio in its own folder, so a release with one log
    # per disc folder decodes each disc once instead of once per log (#444). A log kept apart from
    # the audio (Logs/CD1.log) has none in its folder: check it against the whole release then. A
    # log covering several discs holds every disc's CRCs, so it checks the whole release wherever
    # it sits, and is not narrowed to one disc's tracks even when named for one (rip.1.log, #479).
    multi_disc = len({pl.toc.accurip_tocid.hash for pl in parsed_logs}) > 1
    files_to_check = [] if multi_disc else _find_audio_files(os.path.dirname(logpath))
    files_to_check = files_to_check or _find_audio_files(basepath)
    if not files_to_check:
        raise LogCheckSkipped("No audio files found!")
    if not multi_disc:
        files_to_check = await anyio.to_thread.run_sync(_audio_files_of_disc, files_to_check, logpath)

    click.secho("\nVerifying audio file CRC values...", fg="cyan", bold=True)
    if multi_disc and len(files_to_check) < len(last_copy_hash):
        raise LogCheckSkipped(
            f"Multi-disc log, but only {len(files_to_check)} audio file(s) under {basepath} for "
            f"{len(last_copy_hash)} tracks. Every disc's audio must be under that folder for it to be checked."
        )
    # Latest entries, as a rerip replaces a range rip. A range CRC matches no single file, and one
    # range rebuilt from the first disc's TOC can't stand for several discs (#358).
    range_rip = any(last_is_range.values())
    if multi_disc and range_rip:
        raise LogCheckSkipped("Multi-disc range rip log: a range can't be rebuilt across discs.")
    if range_rip:
        toc_entries = parsed_logs[0].toc.raw.entries
        if len(files_to_check) != len(toc_entries):
            raise LogCheckSkipped(
                f"Range rip of {len(toc_entries)} tracks, but {len(files_to_check)} audio file(s) found: "
                "can't rebuild the range."
            )

        # Log contains range rip CRC, but we have individual track files
        # Concatenate track files to recreate the original range rip for CRC verification
        range_crc = await _calculate_range_crc_async(files_to_check, toc_entries)
        found_crcs = Counter({range_crc: 1})
        if expected_crcs - found_crcs:
            await _skip_if_lead_may_not_be_silent(files_to_check, toc_entries[0])
    else:
        # A file prepared before the upload ran is not decoded again (salmon.prepared).
        crc_results = await process_files(
            files_to_check, prepared.reusing("crc", basepath, _calculate_file_crc_async), "Calculating CRC32 hashes"
        )
        # Counted, not a set: two tracks can share a CRC, and each needs a file of its own.
        found_crcs = Counter(crc_results)

    if expected_crcs - found_crcs:
        raise CRCMismatchError("CRC Mismatch")
