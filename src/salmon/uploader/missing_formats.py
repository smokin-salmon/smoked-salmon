"""Upload only what a tracker's edition is missing (#1169): which of our formats the edition already holds."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

import asyncclick as click

from salmon.trackers.base import TagRules
from salmon.uploader.conversion_choice import get_downconversion_options, upload_format, wanted_conversions
from salmon.uploader.dupe_checker import describe_torrent, filed_edition, held_in_group
from salmon.uploader.rate_places import PLACE_NAMES, UploadFormat, at_rate, our_place, own_format, rate_note, read_place


@dataclass(frozen=True)
class Holding:
    """One format we would upload, and the edition's torrents that already hold it (none: missing)."""

    name: str
    torrents: tuple[dict[str, Any], ...]
    reason: str
    # It counts as held only for want of a sample rate: no torrent holding it is known to be at a rate like ours.
    unsure: bool = False

    @property
    def torrent(self) -> dict[str, Any] | None:
        """The first torrent holding it, None when it is missing."""
        return self.torrents[0] if self.torrents else None


@dataclass(frozen=True)
class EditionHoldings:
    """What the edition holds of the source's format and of each conversion's."""

    source: Holding
    conversions: tuple[Holding, ...]
    # The conversions the run makes by default, by name; None: all of them.
    wanted: frozenset[str] | None = None

    @property
    def held_conversions(self) -> set[str]:
        """The names of the conversions the edition already holds."""
        return {holding.name for holding in self.conversions if holding.torrents}

    @property
    def wanted_conversions(self) -> tuple[Holding, ...]:
        """The conversions the run makes by default."""
        return tuple(holding for holding in self.conversions if self.wanted is None or holding.name in self.wanted)

    @property
    def nothing_missing(self) -> bool:
        """Whether the edition holds the source's format and every conversion made by default: nothing is left."""
        return bool(self.source.torrents) and all(holding.torrents for holding in self.wanted_conversions)

    @property
    def unsure(self) -> bool:
        """Whether the source's format or a conversion made by default counts as held only for want of a sample rate."""
        return any(holding.unsure for holding in (self.source, *self.wanted_conversions))


def _torrent_id(torrent: dict[str, Any]) -> str | None:
    """A listed torrent's id as text (an id sent as text is the same torrent); None when it has none."""
    return str(torrent["id"]) if torrent.get("id") is not None else None


def _held_by(
    name: str,
    torrents: tuple[dict[str, Any], ...],
    release: dict[str, Any],
    group_info: dict[str, Any],
    rules: TagRules | None,
) -> Holding:
    """The holding of a format these torrents hold, named by one known to be at a rate like ours when there is one."""
    known = next((torrent for torrent in torrents if read_place(torrent).place is not None), None)
    shown = known or torrents[0]
    reason = f"this edition has {describe_torrent(shown, group_info)}{rate_note(shown, release, rules)}"
    return Holding(name, torrents, reason, unsure=known is None and our_place(release, rules) is not None)


def edition_holdings(
    rset: dict[str, Any],
    release: dict[str, Any],
    conversions: Mapping[str, tuple[str, str] | UploadFormat],
    wanted: frozenset[str] | None = None,
    source: dict[str, Any] | None = None,
    *,
    same_edition: bool = True,
    rules: TagRules | None = None,
    source_is_ours: bool = True,
) -> EditionHoldings:
    """Decide, for the source and each conversion, whether the release's edition in the group already holds it.

    The one place that decides it, for uploading only what is missing, --skip-flac-upload and cross-upload's
    conversions. It reads only the group listing given and sends no request. The match is
    held_in_group's: the edition's year and edition title, media, format and encoding, and for a 24-bit FLAC its
    sample rate where the tracker's rules tell them apart (#1300).

    Args:
        rset: The group listing, a search row or a torrentgroup response.
        release: Our release, with its source, format, encoding, year and edition title, and its sample rate (at_rate).
        conversions: The format and encoding of each conversion offered, by name, and its sample rate when known.
        wanted: The names of the conversions the run makes by default; None: all of them.
        source: The FLAC the conversions are made from and filed as transcodes of: the held torrent picked among
            several, our FLAC just uploaded, or the one --skip-flac-upload transcodes. It is the source, and never
            holds a conversion. Found in the group (by id), a conversion counts as held only in its edition as the
            site files it (catalogue number included). None, or not in the group: every match counts.
        same_edition: Whether the conversions are filed under the source's edition. False: every match counts,
            the source's own torrent aside.
        rules: The tracker's rules. None: any 24-bit FLAC is the same format.
        source_is_ours: Whether the source is our own rip. One that is not can hold the 24-bit FLAC we would make: the
            edition's 24/96, when ours is a 24/192. Only where rates are told apart: elsewhere the source never does.

    Returns:
        Each decision with its reason, the source's first.
    """
    group_info = rset.get("group") or {}
    # A source with no id is no torrent of the listing: none without an id is taken for it.
    source_id = _torrent_id(source) if source is not None else None
    placed = next((t for t in rset.get("torrents") or [] if _torrent_id(t) == source_id), None) if source_id else None
    filed_under = filed_edition(placed, rset) if placed is not None and same_edition else None

    def decide(name: str, target: UploadFormat) -> Holding:
        ours = {**release, **target._asdict()}
        source_may_hold = not source_is_ours and our_place(ours, rules) is not None
        held = tuple(
            torrent
            for torrent in held_in_group(rset, ours, rules=rules)
            if (source_id is None or _torrent_id(torrent) != source_id or source_may_hold)
            and (filed_under is None or filed_edition(torrent, rset) == filed_under)
        )
        if held:
            return _held_by(name, held, ours, group_info, rules)
        wanted_format = f"{release.get('source')} / {target.format} / {target.encoding}"
        at = f" at {PLACE_NAMES[place]}" if (place := our_place(ours, rules)) else ""
        return Holding(name, (), f"no torrent of this edition is {wanted_format}{at}")

    def decide_source() -> Holding:
        if source is None:
            return decide("source", own_format(release))
        shown = placed or source
        if all(shown.get(key) for key in ("media", "format", "encoding")):
            return replace(_held_by("source", (shown,), release, group_info, rules), torrents=(source,))
        # A caller may pass an id alone, of a torrent the listing given does not have.
        return Holding("source", (source,), f"torrent {source_id} is the source")

    return EditionHoldings(
        source=decide_source(),
        conversions=tuple(
            decide(name, target if isinstance(target, UploadFormat) else UploadFormat(*target))
            for name, target in conversions.items()
        ),
        wanted=wanted,
    )


def held_sources(
    group: dict[str, Any], release: dict[str, Any], rules: TagRules | None = None
) -> tuple[dict[str, Any], ...]:
    """The torrents of the release's edition in the group that hold its format. With any, uploading only what is missing
    leaves the album itself out."""
    return edition_holdings(group, release, {}, rules=rules).source.torrents


def conversion_holdings(
    group: dict[str, Any],
    release: dict[str, Any],
    source_flac: dict[str, Any] | None,
    rls_data: dict[str, Any],
    track_data: dict[str, Any],
    *,
    same_edition: bool = False,
    rules: TagRules | None = None,
    source_is_ours: bool = True,
) -> EditionHoldings:
    """What the release's edition in the group already holds of the conversions offered for it.

    One that counts as held only for want of a sample rate is said, with the reason.

    Args:
        group: The group, as the tracker's torrentgroup API returns it.
        release: The reviewed release metadata.
        source_flac: The FLAC the conversions are made from (the torrent just uploaded, or the one
            --skip-flac-upload transcodes), which never counts as held when it is our own rip. None: the edition
            holds none, and every match counts.
        rls_data: The release data the conversions are offered for.
        track_data: The tracks' audio info.
        same_edition: Whether the source FLAC is filed under the conversions' edition (see edition_holdings).
        rules: The tracker's rules, for the conversions it takes and whether it tells 24-bit FLACs apart by rate.
        source_is_ours: Whether source_flac is our own rip (see edition_holdings).
    """
    options = get_downconversion_options(rls_data, track_data, quiet=True, rules=rules)
    holdings = edition_holdings(
        group,
        release,
        {option["name"]: upload_format(option) for option in options},
        source=source_flac,
        same_edition=same_edition,
        rules=rules,
        source_is_ours=source_is_ours,
    )
    for holding in holdings.conversions:
        if holding.unsure:
            click.secho(f"\n{holding.name}: {holding.reason}.", fg="yellow")
    return holdings


def wanted_formats(
    rls_data: dict[str, Any],
    track_data: dict[str, Any],
    conversions: tuple[str, ...] | None,
    rules: TagRules | None,
) -> list[UploadFormat]:
    """The formats of the conversions the run makes by default."""
    options = get_downconversion_options(rls_data, track_data, quiet=True, rules=rules)
    return [upload_format(option) for option in wanted_conversions(options, conversions=conversions)]


def holdings_for_turn(
    group: dict[str, Any],
    metadata: dict[str, Any],
    rls_data: dict[str, Any],
    track_data: dict[str, Any],
    conversions: tuple[str, ...] | None,
    source: dict[str, Any] | None = None,
    *,
    rules: TagRules | None = None,
) -> EditionHoldings:
    """What a tracker's edition holds of what this run would upload there.

    Every conversion offered is decided, as the conversion question may pick any; the run makes those of
    --conversions, or upload.conversions, by default, as -yyy makes them.

    Args:
        group: The group, as fetched when the user chose to upload only what is missing.
        metadata: The reviewed release.
        rls_data: The release data the conversions are offered for.
        track_data: The tracks' audio info.
        conversions: The conversion kinds selected for the run (--conversions), or None for upload.conversions.
        source: The held torrent picked among several, if any (see edition_holdings).
        rules: The tracker's rules, for the conversions it takes and whether it tells 24-bit FLACs apart by rate.
    """
    options = get_downconversion_options(rls_data, track_data, quiet=True, rules=rules)
    wanted = frozenset(option["name"] for option in wanted_conversions(options, set(), conversions))
    offered = {option["name"]: upload_format(option) for option in options}
    # The held source is judged by its own rate, as any other torrent: it may not be our rip.
    return edition_holdings(
        group, at_rate(metadata, track_data), offered, wanted, source, rules=rules, source_is_ours=False
    )


def say_not_uploading(
    site: str, holdings: EditionHoldings, metadata: dict[str, Any], notes: Mapping[str, str] | None = None
) -> None:
    """Say each format the run leaves out of this tracker because its edition holds it, in one line each.

    Args:
        site: The tracker's name.
        holdings: What the edition holds (holdings_for_turn).
        metadata: The reviewed release.
        notes: What to add about a conversion, by its name (uploader.replacing).
    """
    ours = f"{metadata.get('source')} / {metadata.get('format')} / {metadata.get('encoding')}"
    for holding in (holdings.source, *holdings.wanted_conversions):
        if holding.torrents:
            name = ours if holding is holdings.source else holding.name
            note = f" {notes[holding.name]}" if notes and holding.name in notes else ""
            click.secho(f"\nNot uploading {name} to {site}: {holding.reason}.{note}", fg="yellow")
