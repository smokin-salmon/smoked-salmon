"""Whether the files of an upload are the rip of the FLAC on the site its transcodes would cite (#1231).

Uploading only transcodes (`m` at the group question, or --skip-flac-upload) files them under a FLAC the edition
holds. They cite it as their source only when the user's audio files are that torrent's: the same paths with the same
sizes, as the folder was given. Otherwise the user is asked, and a no describes them as made from the user's own FLAC.
The torrent's fileList is in the group the run fetched already: no request of its own.
"""

import unicodedata
from itertools import zip_longest
from pathlib import Path, PurePath
from typing import Any

import asyncclick as click

from salmon import interaction
from salmon.common.constants import AUDIO_EXTENSIONS
from salmon.common.file_list import file_list
from salmon.common.files import get_audio_files, is_apple_double
from salmon.errors import UploadError
from salmon.trackers.base import TagRules
from salmon.uploader.dupe_checker import choose_source_flac, describe_torrent, matching_torrents
from salmon.uploader.rate_places import our_place, read_place, settled

# How many differences are named; the rest are counted.
SHOWN_DIFFERENCES = 3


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


def with_torrent(group: dict[str, Any], torrent: dict[str, Any]) -> dict[str, Any]:
    """A copy of the group with this torrent in the place of the one with its id."""
    torrents = [torrent if listed.get("id") == torrent.get("id") else listed for listed in group["torrents"]]
    return {**group, "torrents": torrents}


def with_our_files_settled(
    group: dict[str, Any], release: dict[str, Any], given: dict[str, int] | None, rules: TagRules | None
) -> dict[str, Any]:
    """The group, with our own sample rate for a 24-bit FLAC whose audio files are exactly ours, whatever its text
    says; the group itself when rates make no difference (rate_places.our_place)."""
    if (place := our_place(release, rules)) is None or given is None:
        return group
    for torrent in matching_torrents(group, release):
        if not rip_differences(given, torrent):
            group = with_torrent(group, settled(torrent, place, "its files are yours"))
    return group


async def cites_held_flac(
    given: dict[str, int] | None, torrent: dict[str, Any], group_info: dict[str, Any], url: str
) -> bool:
    """Whether the transcodes cite the torrent at url as their source; False describes them as made from our own FLAC.

    The files matching it, they do, unasked and unsaid: the run goes on as it did before the check. Otherwise the
    torrent and the differences are shown and the user asked, no by default; -yyy takes that default.
    """
    differences = rip_differences(given, torrent)
    if not differences:
        return True
    more = len(differences) - SHOWN_DIFFERENCES
    click.secho(f"\nYour audio files are not those of {url}:", fg="yellow", bold=True)
    click.echo(f"  {describe_torrent(torrent, group_info)}")
    click.echo(f"  {'; '.join(differences[:SHOWN_DIFFERENCES])}{f' (and {more} more)' if more > 0 else ''}")
    click.secho("A retagged or renamed copy of the same rip differs too.", fg="yellow")
    if await interaction.assume_defaults():
        click.secho("With -yyy (upload.yes_all), the transcodes are described as made from your own FLAC.", fg="yellow")
        return False
    same = await interaction.confirm(
        click.style(
            "Are your files the same rip as that torrent? No describes the transcodes as made from your own FLAC, "
            "with no link to it",
            fg="magenta",
        ),
        default=False,
    )
    if not same:
        click.secho("The transcodes are described as made from your own FLAC.", fg="yellow")
    return same


async def source_flac_to_cite(
    group: dict[str, Any],
    release: dict[str, Any],
    given: dict[str, int] | None,
    base_url: str,
    *,
    rules: TagRules | None = None,
) -> tuple[dict[str, Any], bool] | None:
    """The FLAC of the edition the transcodes are filed against (see choose_source_flac), and whether they cite it.

    None to stop: no FLAC was picked. One known to be at another sample rate than ours is not our rip: nothing to ask,
    unless its files are ours.
    """
    # Before the choice, which leaves out a FLAC at another rate: one of our very files stays in it.
    group = with_our_files_settled(group, release, given, rules)
    torrent = await choose_source_flac(group, release, base_url, rules=rules)
    if torrent is None:
        return None
    url = f"{base_url}/torrents.php?torrentid={torrent['id']}"
    ours, place = our_place(release, rules), read_place(torrent).place
    if None not in (ours, place) and ours != place:
        click.secho(
            f"\nYour FLAC is not at the sample rate of {url}: the transcodes are described as made from your own FLAC.",
            fg="yellow",
        )
        return torrent, False
    return torrent, await cites_held_flac(given, torrent, group.get("group") or {}, url)
