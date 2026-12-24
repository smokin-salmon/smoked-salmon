"""Asking for the sample rate of a held 24-bit FLAC that does not say it, where the rate decides (#1300).

On RED and OPS an edition's 24-bit FLAC at up to 96 kHz and the one at 176.4 or 192 kHz are two formats
(rate_places). A torrent whose rate can't be read counts as held, which can keep out an upload the tracker wants: the
user, who can open its page, is asked instead. The answer stays in the group the run already has: once per torrent,
and no request.
"""

import html
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import asyncclick as click

from salmon import interaction
from salmon.trackers.base import tag_rules
from salmon.uploader.dupe_checker import describe_torrent, shown_size
from salmon.uploader.missing_formats import edition_holdings
from salmon.uploader.rate_places import PLACE_NAMES, Place, UploadFormat, is_settled, read_place, settled
from salmon.uploader.same_rip import with_our_files_settled, with_torrent

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

_ANSWERS: dict[str, Place | None] = {"1": "lower", "2": "upper", "u": None, "": None}


async def settle_rates(
    gazelle_site: "BaseGazelleApi",
    group: dict[str, Any],
    release: dict[str, Any],
    formats: Iterable[UploadFormat],
    *,
    given_files: dict[str, int] | None = None,
    source: dict[str, Any] | None = None,
    same_edition: bool = True,
    source_is_ours: bool = True,
) -> dict[str, Any]:
    """The group, with the place of each 24-bit FLAC that decides whether the edition holds one of our formats.

    A torrent whose audio files are ours has our rate, whatever its text says. One whose rate can't be read is asked
    about when no other torrent holds the format for certain. "I don't know" is an answer too: it counts as held, and
    is not asked again. -yyy asks nothing, so it counts as held.

    Args:
        gazelle_site: The tracker, for its rules, its name and the link to the torrent.
        group: The group, as its torrentgroup response gives it: a search row has no text to read.
        release: Our release, with its edition and its sample rate (rate_places.at_rate).
        formats: What we would upload: the release's own format, or its conversions'.
        given_files: The audio files the user gave (same_rip.given_audio_files); None: not compared.
        source, same_edition, source_is_ours: As edition_holdings takes them, which decides what an answer changes:
            only a torrent it counts as held for want of a rate is asked about.

    Returns:
        The group: a copy when a torrent in it was settled.
    """
    rules = tag_rules(gazelle_site)
    group = with_our_files_settled(group, release, given_files, rules)
    if await interaction.assume_defaults():
        return group

    def undecided(target: UploadFormat) -> dict[str, Any] | None:
        """The next torrent to ask about for this format, if its rate decides."""
        [holding] = edition_holdings(
            group,
            release,
            {"": target},
            source=source,
            same_edition=same_edition,
            rules=rules,
            source_is_ours=source_is_ours,
        ).conversions
        return next((t for t in holding.torrents if not is_settled(t)), None) if holding.unsure else None

    for target in formats:
        while (torrent := undecided(target)) is not None:
            place = await _ask_place(gazelle_site, torrent, group.get("group") or {})
            group = with_torrent(group, settled(torrent, place, _answer_reason(place)))
    return group


def _answer_reason(place: Place | None) -> str:
    return "you did not know its sample rate" if place is None else f"you said it is at {PLACE_NAMES[place]}"


async def _ask_place(
    gazelle_site: "BaseGazelleApi", torrent: dict[str, Any], group_info: dict[str, Any]
) -> Place | None:
    """Ask which place the torrent takes; None when the user does not know."""
    url = f"{gazelle_site.base_url}/torrents.php?torrentid={torrent['id']}"
    size = shown_size(torrent)
    folder = html.unescape(str(torrent.get("filePath") or ""))
    reason = read_place(torrent).reason
    click.secho(
        f"\nsalmon can't tell the sample rate of a 24-bit FLAC in this edition on {gazelle_site.site_string}:",
        fg="yellow",
        bold=True,
    )
    click.echo(f"  {describe_torrent(torrent, group_info)}{f' ({size})' if size else ''}: {url}")
    if folder:
        click.echo(f"  Folder: {folder}")
    click.echo(f"  Why: {reason}.")
    # No card: the web makes one a button that answers at once, and the torrent is not any one answer's.
    options = interaction.Options(
        (
            interaction.Option("1", PLACE_NAMES["lower"]),
            interaction.Option("2", PLACE_NAMES["upper"]),
            interaction.Option("u", "I don't know: count it as held"),
        )
    )
    while True:
        answer = await interaction.prompt(
            click.style(
                f"\nWhich is it? [1] {PLACE_NAMES['lower']}, [2] {PLACE_NAMES['upper']}, "
                "[u] I don't know: count it as held",
                fg="magenta",
            ),
            default="u",
            options=options,
        )
        if (key := answer.strip().lower()) in _ANSWERS:
            return _ANSWERS[key]
        click.secho("Enter 1, 2 or u.", fg="red")
