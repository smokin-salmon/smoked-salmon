"""A torrent's files as a Gazelle tracker's torrentgroup response lists them."""

import html
import re
import unicodedata
from typing import Any

_FILE_ENTRY = re.compile(r"(.+)\{\{\{(\d+)\}\}\}$", re.DOTALL)


def file_list(torrent: dict[str, Any]) -> dict[str, int]:
    """The torrent's files from its fileList, by path in the torrent's folder (NFC), with their size."""
    files: dict[str, int] = {}
    for entry in (torrent.get("fileList") or "").split("|||"):
        match = _FILE_ENTRY.match(entry)
        if match:
            files[unicodedata.normalize("NFC", html.unescape(match[1]))] = int(match[2])
    return files
