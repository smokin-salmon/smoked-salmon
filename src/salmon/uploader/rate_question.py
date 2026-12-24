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
from salmon.trackers.base import TagRules, tag_rules
from salmon.uploader.dupe_checker import describe_torrent, held_in_group, matching_torrents, shown_size
from salmon.uploader.rate_places import (
    PLACE_NAMES,
    Place,
    UploadFormat,
    is_settled,
    our_place,
    read_place,
    settled,
)
from salmon.uploader.same_rip import rip_differences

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
    own_id: Any = None,
) -> dict[str, Any]:
    """The group, with the place of each 24-bit FLAC that decides whether the edition holds one of our formats.

    A torrent whose audio files are ours has our rate, whatever its text says. One whose rate can't be read is asked
    about when no other torrent holds the format for certain. "I don't know" is an answer too: it counts as held, and
    is not asked again. -yyy asks nothing, so it counts as held.

    Args:
        gazelle_site: The tracker, for its rules, its name and the link to the torrent.
        group: The group, as its torrentgroup response gives it: a search row has no text to read.
        release: Our release, with its edition and its sample rate (rate_places.at_rate).
        formats: What we would upload: the release's own format, its conversions', or both.
        given_files: The audio files the user gave (same_rip.given_audio_files); None: not compared.
        own_id: A torrent of our own in the group, never asked about: its rate is known.

    Returns:
        The group: a copy when a torrent in it was settled.
    """
    rules = tag_rules(gazelle_site)
    group = _with_our_files_settled(group, release, rules, given_files)
    for target in formats:
        ours = {**release, **target._asdict()}
        while (torrent := _undecided(group, ours, rules, own_id)) is not None:
            if await interaction.assume_defaults():
                break
            place = await _ask_place(gazelle_site, torrent, group.get("group") or {})
            group = _replaced(group, settled(torrent, place, _answer_reason(place)))
    return group


def _answer_reason(place: Place | None) -> str:
    return "you did not know its sample rate" if place is None else f"you said it is at {PLACE_NAMES[place]}"


def _replaced(group: dict[str, Any], torrent: dict[str, Any]) -> dict[str, Any]:
    """A copy of the group with this torrent in the place of the one with its id."""
    torrents = [torrent if listed.get("id") == torrent.get("id") else listed for listed in group["torrents"]]
    return {**group, "torrents": torrents}


def _with_our_files_settled(
    group: dict[str, Any], release: dict[str, Any], rules: TagRules, given_files: dict[str, int] | None
) -> dict[str, Any]:
    """The group, with our own rate for a torrent whose audio files are exactly ours."""
    if (place := our_place(release, rules)) is None or given_files is None:
        return group
    for torrent in matching_torrents(group, release):
        if not rip_differences(given_files, torrent):
            group = _replaced(group, settled(torrent, place, "its files are yours"))
    return group


def _undecided(group: dict[str, Any], ours: dict[str, Any], rules: TagRules, own_id: Any) -> dict[str, Any] | None:
    """The next torrent to ask about: it holds our format only for want of its rate, and none does for certain."""
    if our_place(ours, rules) is None:
        return None
    held = [
        torrent
        for torrent in held_in_group(group, ours, rules=rules)
        if own_id is None or str(torrent.get("id")) != str(own_id)
    ]
    if any(read_place(torrent).place is not None for torrent in held):
        return None
    return next((torrent for torrent in held if not is_settled(torrent)), None)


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
    fields = (("Torrent ID", str(torrent["id"])), *((("Size", size),) if size else ()), ("Folder", folder))
    card = interaction.Card(fields=fields, link=url, note=reason)
    options = interaction.Options(
        (
            interaction.Option("1", PLACE_NAMES["lower"], card=card),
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
