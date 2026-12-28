"""The audio files the user gave, compared with those a torrent on the site lists (#1231).

The torrent's fileList is in the group the run fetched already: no request of its own.
"""

import unicodedata
from itertools import zip_longest
from pathlib import Path, PurePath
from typing import Any

from salmon.common.constants import AUDIO_EXTENSIONS
from salmon.common.file_list import file_list
from salmon.common.files import get_audio_files, is_apple_double
from salmon.errors import UploadError
from salmon.trackers.base import TagRules
from salmon.uploader.rate_places import our_place, settled


def given_audio_files(path: str) -> dict[str, int] | None:
    """The audio files of the folder the user gave, by path in it (`/` separated, NFC), with their size.

    Read before anything changes them. None when the folder or a file cannot be read: the run goes on, and fails
    where it would have. None too when two names are one in NFC: one key would hide a track.
    """
    given: dict[str, int] = {}
    try:
        for name in get_audio_files(path):
            key = unicodedata.normalize("NFC", PurePath(name).as_posix())
            if key in given:
                return None
            given[key] = (Path(path) / name).stat().st_size
    except (OSError, UploadError):
        return None
    return given


def still_as_given(given: dict[str, int] | None, path: str) -> dict[str, int] | None:
    """The files given, when the audio at path is still theirs; None when the user's pre_upload script changed it: it
    may have resampled them, and a torrent of the files as given is then not at the rate of ours."""
    return given if given is not None and given_audio_files(path) == given else None


def rip_differences(given: dict[str, int] | None, torrent: dict[str, Any]) -> list[str]:
    """How the given audio files differ from the torrent's: none when they are its files.

    Only audio files count, both ways: a cover, log or cue the torrent lists is not compared, nor is its folder name.

    Args:
        given: The audio files the user gave, as given_audio_files reads them; None when they could not be read.
        torrent: The torrent, as a torrentgroup response lists it, with its fileList.
    """
    if given is None:
        return ["your files could not be read"]
    listed = {
        name: size
        for name, size in file_list(torrent).items()
        if name.lower().endswith(tuple(AUDIO_EXTENSIONS)) and not is_apple_double(name)
    }
    if not listed:
        return ["its file list is empty or could not be read"]
    missing = [f"missing {name}" for name in listed if name not in given]
    extra = [f"not in the torrent: {name}" for name in given if name not in listed]
    # Side by side: a renamed copy shows its own names next to the torrent's among the first few.
    differences = [line for pair in zip_longest(missing, extra) for line in pair if line is not None]
    differences += [
        f"{name} is {given[name]} bytes, not {size}"
        for name, size in listed.items()
        if name in given and given[name] != size
    ]
    return differences


def with_our_files_settled(
    group: dict[str, Any], release: dict[str, Any] | None, rules: TagRules | None
) -> dict[str, Any]:
    """The group, with our own sample rate for each 24-bit FLAC whose audio files are exactly ours, whatever its text
    says: done before anything reads the group's rates.

    The group itself when rates make no difference (rate_places.our_place), or when the release has no given_files
    (at_rate). A search row lists no files, so nothing in it is settled.
    """
    if not release or (given := release.get("given_files")) is None or (place := our_place(release, rules)) is None:
        return group

    def ours(torrent: dict[str, Any]) -> bool:
        same_format = all(torrent.get(key) == release[key] for key in ("format", "encoding"))
        return same_format and not rip_differences(given, torrent)

    torrents = [settled(t, place, "its files are yours") if ours(t) else t for t in group.get("torrents") or []]
    return {**group, "torrents": torrents}
