"""Whether the files of an upload are the rip of the FLAC on the site its transcodes would cite (#1231).

Uploading only transcodes (`m` at the group question, or --skip-flac-upload) files them under a FLAC the edition
holds. They cite it as their source only when the user's audio files are that torrent's: the same paths with the same
sizes, as the folder was given. Otherwise the user is asked, and a no describes them as made from the user's own FLAC.
Where the edition holds no such FLAC, --skip-flac-upload asks whether to go on from the user's own (#1300).
The torrent's fileList is in the group the run fetched already: no request of its own.
"""

from typing import TYPE_CHECKING, Any

import asyncclick as click

from salmon import interaction
from salmon.trackers.base import TagRules, tag_rules
from salmon.uploader.dupe_checker import (
    choose_source_flac,
    describe_torrent,
    filed_edition,
    held_in_group,
    matching_torrents,
)
from salmon.uploader.given_files import rip_differences, with_our_files_settled
from salmon.uploader.held_edition import edition_line
from salmon.uploader.rate_places import is_settled, our_place, read_place
from salmon.uploader.upload_checks import _bare_edition_refusal, _year_refusal

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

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


def _to_choose_from(group: dict[str, Any], release: dict[str, Any], rules: TagRules | None) -> dict[str, Any]:
    """The group with the FLACs the user may pick from.

    The transcodes are filed in the edition of the one picked, so a FLAC at another rate than ours is left out only
    when its own edition, as the site files it, has one that can be ours, or when a torrent of our very files tells the
    edition. A group with no FLAC that can be ours keeps them all.
    """
    can_be_ours = held_in_group(group, release, rules=rules)
    if any(is_settled(torrent) for torrent in can_be_ours):
        return {**group, "torrents": can_be_ours}
    editions = {filed_edition(torrent, group) for torrent in can_be_ours}
    others = [t for t in matching_torrents(group, release) if filed_edition(t, group) not in editions]
    return {**group, "torrents": [t for t in group.get("torrents") or [] if t in can_be_ours or t in others]}


async def _own_flac_instead(gazelle_site: "BaseGazelleApi", group: dict[str, Any], release: dict[str, Any]) -> bool:
    """Whether to upload transcodes of the user's own FLAC into an edition that holds no such FLAC; no by default.

    No held FLAC will give the edition a year, or anything to tell it by, so one the site can't take is refused first.
    """
    site_code = gazelle_site.site_code
    if _year_refusal(gazelle_site, release, new_group=False) or _bare_edition_refusal(site_code, release):
        return False
    click.secho(
        f"\nGroup {(group.get('group') or {}).get('id')} on {gazelle_site.site_string} has no {release.get('source')} "
        f"FLAC {release.get('encoding')} in this release's edition ({edition_line(release)}) to transcode from.",
        fg="yellow",
        bold=True,
    )
    click.secho("A wrong year, edition title or group looks the same.", fg="yellow")
    return await interaction.confirm(
        click.style("Upload transcodes of your own FLAC there? The FLAC itself is not uploaded.", fg="magenta"),
        default=False,
    )


async def source_flac_to_cite(
    gazelle_site: "BaseGazelleApi", group: dict[str, Any], release: dict[str, Any], given: dict[str, int] | None
) -> tuple[dict[str, Any] | None, bool] | None:
    """The FLAC of the edition the transcodes are filed against (see choose_source_flac), and whether they cite it.

    No FLAC, and False, when the edition holds none and the user goes on from their own. None to stop: no FLAC was
    picked, or the user does not go on; -yyy never does.
    """
    rules = tag_rules(gazelle_site)
    if not matching_torrents(group, release) and not await interaction.assume_defaults():
        return (None, False) if await _own_flac_instead(gazelle_site, group, release) else None
    # Before the choice, which leaves out a FLAC at another rate: one of our very files stays in it.
    group = with_our_files_settled(group, release, rules)
    base_url = gazelle_site.base_url
    # Without the rules: the rates have ruled out what they can.
    torrent = await choose_source_flac(_to_choose_from(group, release, rules), release, base_url, rules=None)
    if torrent is None:
        return None
    url = f"{base_url}/torrents.php?torrentid={torrent['id']}"
    info = group.get("group") or {}
    return torrent, await cites_held_flac(given, torrent, info, url, release=release, rules=rules)
