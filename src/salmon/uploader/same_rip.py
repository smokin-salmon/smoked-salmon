"""Whether the files of an upload are the rip of the FLAC on the site its transcodes would cite (#1231).

Uploading only transcodes (`m` at the group question, or --skip-flac-upload) files them under a FLAC the edition
holds. They cite it as their source only when the user's audio files are that torrent's: the same paths with the same
sizes, as the folder was given. Otherwise the user is asked, and a no describes them as made from the user's own FLAC.
The torrent's fileList is in the group the run fetched already: no request of its own.
"""

from typing import Any

import asyncclick as click

from salmon import interaction
from salmon.trackers.base import TagRules
from salmon.uploader.dupe_checker import choose_source_flac, describe_torrent, filed_edition, matching_torrents
from salmon.uploader.given_files import rip_differences, with_our_files_settled
from salmon.uploader.rate_places import our_place, read_place

# How many differences are named; the rest are counted.
SHOWN_DIFFERENCES = 3


async def cites_held_flac(
    given: dict[str, int] | None,
    torrent: dict[str, Any],
    group_info: dict[str, Any],
    url: str,
    *,
    release: dict[str, Any],
    rules: TagRules | None,
) -> bool:
    """Whether the transcodes cite the torrent at url as their source; False describes them as made from our own FLAC.

    One known to be at another sample rate than ours (rate_places) is not our rip: nothing to ask.
    The files matching it, they do, unasked and unsaid: the run goes on as it did before the check. Otherwise the
    torrent and the differences are shown and the user asked, no by default; -yyy takes that default.
    """
    ours, place = our_place(release, rules), read_place(torrent).place
    if None not in (ours, place) and ours != place:
        click.secho(
            f"\nYour FLAC is not at the sample rate of {url}: the transcodes are described as made from your own FLAC.",
            fg="yellow",
        )
        return False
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

    None to stop: no FLAC was picked.
    """
    # Before the choice, which leaves out a FLAC at another rate: one of our very files stays in it.
    group = with_our_files_settled(group, release, rules)
    # The transcodes are filed in the edition of the FLAC picked: a rate rules out one of that edition, never another.
    editions = {filed_edition(torrent, group) for torrent in matching_torrents(group, release)}
    torrent = await choose_source_flac(group, release, base_url, rules=rules if len(editions) == 1 else None)
    if torrent is None:
        return None
    url = f"{base_url}/torrents.php?torrentid={torrent['id']}"
    info = group.get("group") or {}
    return torrent, await cites_held_flac(given, torrent, info, url, release=release, rules=rules)
