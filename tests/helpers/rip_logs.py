"""Minimal EAC and XLD rip logs that cambia parses, built from end sectors and peaks (#1228).

Track 1 starts at sector 0 and each next track one sector after the previous end; times are the sectors at 75 a
second. Our own logs, never a user's: a riplog answer in a fake tracker is built from one of these.
"""

import base64
import hashlib
from collections.abc import Sequence
from typing import Any

SECTORS_PER_SECOND = 75


def _starts(ends: Sequence[int]) -> list[int]:
    return [0, *(end + 1 for end in ends[:-1])]


def _crcs(ends: Sequence[int], crcs: Sequence[str] | None) -> Sequence[str]:
    return crcs if crcs is not None else [f"{number:08X}" for number in range(1, len(ends) + 1)]


def _eac_time(sectors: int) -> str:
    seconds, frames = divmod(sectors, SECTORS_PER_SECOND)
    return f"{seconds // 60}:{seconds % 60:02}.{frames:02}"


def _xld_time(sectors: int) -> str:
    seconds, frames = divmod(sectors, SECTORS_PER_SECOND)
    return f"{seconds // 60:02}:{seconds % 60:02}:{frames:02}"


def eac_log(
    ends: Sequence[int],
    peaks: Sequence[float],
    *,
    crcs: Sequence[str] | None = None,
    data_track: tuple[int, int] | None = None,
    toc: bool = True,
) -> str:
    """An EAC log of one disc: peaks 0 to 1, written as EAC does, in percent with one decimal.

    data_track, its start and end sectors, adds a data track to the TOC after the audio, which the log does not rip
    (an enhanced CD). cambia reads no TOC unless it starts 11400 sectors after the last audio track ends. Without toc,
    the log has none, as EAC's before 0.99 did.
    """
    spans = list(zip(_starts(ends), ends, strict=True)) + ([data_track] if data_track else [])
    rows = [
        f"        {number:>2}  | {_eac_time(start):>8} | {_eac_time(end - start + 1):>8} | {start:>9}    | {end:>9}   "
        for number, (start, end) in enumerate(spans, 1)
    ]
    tracks = [
        f"Track {number:>2}\n\n     Filename C:\\{number:02}.wav\n\n     Peak level {peak * 100:.1f} %\n"
        f"     Extraction speed 5.0 X\n     Track quality 100.0 %\n     Test CRC {crc}\n     Copy CRC {crc}\n"
        "     Copy OK\n"
        for number, (peak, crc) in enumerate(zip(peaks, _crcs(ends, crcs), strict=True), 1)
    ]
    return (
        "Exact Audio Copy V1.6 from 23. October 2020\n\n"
        "EAC extraction logfile from 1. January 2021, 12:00\n\n"
        "Artist / Album\n\n"
        "Used drive  : HL-DT-STBD-RE  WH16NS40   Adapter: 1  ID: 0\n\n"
        "Read mode               : Secure\n"
        "Utilize accurate stream : Yes\n"
        "Defeat audio cache      : Yes\n"
        "Make use of C2 pointers : No\n\n"
        "Read offset correction                      : 6\n"
        "Overread into Lead-In and Lead-Out          : No\n"
        "Fill up missing offset samples with silence : Yes\n"
        "Delete leading and trailing silent blocks   : No\n"
        "Null samples used in CRC calculations       : Yes\n"
        "Used interface                              : Native Win32 interface for Win NT & 2000\n"
        "Gap handling                                : Appended to previous track\n\n"
        "Used output format              : User Defined Encoder\n"
        "Selected bitrate                : 1024 kBit/s\n"
        "Quality                         : High\n"
        "Add ID3 tag                     : No\n"
        "Command line compressor         : C:\\Program Files\\FLAC\\flac.exe\n"
        "Additional command line options : -8 -V %source% -o %dest%\n\n\n"
        + (
            "TOC of the extracted CD\n\n"
            "     Track |   Start  |  Length  | Start sector | End sector \n"
            "    ---------------------------------------------------------\n" + "\n".join(rows) + "\n\n\n"
            if toc
            else ""
        )
        + "\n".join(tracks)
        + "\nNo errors occurred\n\nEnd of status report\n"
    )


def appended(*logs: str) -> str:
    """EAC logs appended in one file, as EAC writes them: CRLF, a line of dashes between (cambia splits on it)."""
    return ("\n\n" + "-" * 60 + "\n\n").join(logs).replace("\n", "\r\n")


def xld_log(ends: Sequence[int], peaks: Sequence[float], *, crcs: Sequence[str] | None = None) -> str:
    """An XLD log of one disc: peaks 0 to 1, written as XLD does, with six decimals."""
    rows = [
        f"       {number:>2}  | {_xld_time(start)} | {_xld_time(end - start + 1)} | {start:>9}    | {end:>9}   "
        for number, (start, end) in enumerate(zip(_starts(ends), ends, strict=True), 1)
    ]
    tracks = [
        f"Track {number:02}\n    Filename : /{number:02}.flac\n\n    CRC32 hash               : {crc}\n"
        f"    CRC32 hash (skip zero)  : {crc}\n    Statistics\n        Read error                           : 0\n"
        f"    Peak : {peak:.6f}\n"
        for number, (peak, crc) in enumerate(zip(peaks, _crcs(ends, crcs), strict=True), 1)
    ]
    return (
        "X Lossless Decoder version 20230627 (157.2)\n\n"
        "XLD extraction logfile from 2021-01-01 12:00:00 +0000\n\n"
        "Artist / Album\n\n"
        "Used drive : HL-DT-ST BD-RE WH16NS40 (revision 1.05)\n"
        "Media type : Pressed CD\n\n"
        "Ripper mode             : XLD Secure Ripper\n"
        "Disable audio cache     : OK\n"
        "Make use of C2 pointers : NO\n"
        "Read offset correction  : 6\n"
        "Max retry count         : 20\n"
        "Gap status              : Analyzed, Appended\n\n"
        "TOC of the extracted CD\n"
        "     Track |   Start  |  Length  | Start sector | End sector \n"
        "    ---------------------------------------------------------\n"
        + "\n".join(rows)
        + "\n\n"
        + "\n".join(tracks)
        + "\nNo errors occurred\n\nEnd of status report\n"
    )


def riplog_answer(log: str, torrent_id: int = 1, log_id: int = 10) -> dict[str, Any]:
    """A riplog answer as RED's and OPS's APIs give it: the raw file in base64, with its SHA-256."""
    raw = log.encode()
    return {
        "id": torrent_id,
        "log": base64.b64encode(raw).decode(),
        "log_sha256": hashlib.sha256(raw).hexdigest(),
        "logid": log_id,
        "score": 100,
        "checksum": True,
    }
