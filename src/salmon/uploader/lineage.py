"""The lineage of a vinyl or cassette rip: what it was played on and digitised with (#1300).

It is asked for where other releases are asked for notes, and heads every torrent description of the run as they do. A
tracker may refuse a FLAC conversion made from the user's own rip without it (TagRules.own_rip_without_lineage).
"""

import codecs
import os
from typing import Any, NamedTuple

import asyncclick as click

from salmon import interaction
from salmon.common.files import album_files
from salmon.tagger.playlists import decode_text
from salmon.trackers.base import TagRules
from salmon.uploader.conversion_choice import (
    _applicable_conversions,
    conversion_kind,
    get_downconversion_options,
    wanted_conversions,
)

ANALOG_MEDIA = ("Vinyl", "Cassette")
# In bytes: a lineage is a few lines, so a longer text is something else.
_LONGEST = 20_000
_UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def _read_text(file: str, shown: str) -> str | None:
    """The text of a file of the album, with \\n line endings; None for one skipped: a symlink, a long or blank file,
    or one that is no text, which is said."""
    try:
        if os.path.islink(file) or not os.path.isfile(file) or os.path.getsize(file) > _LONGEST:
            return None
        with open(file, "rb") as f:
            data = f.read()
        if data.startswith(_UTF16_BOMS):
            text = data.decode("utf-16")
        elif (decoded := decode_text(data, ".txt")) is not None:
            text = decoded[1]
        else:
            raise ValueError("it is not text in an encoding salmon reads")
        if "\0" in text:
            raise ValueError("it is not text")
    except (OSError, ValueError) as error:
        click.secho(f"Could not read {shown}, skipping it: {error}", fg="yellow")
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text if text.strip() else None


def lineage_file(album: str) -> tuple[str, str] | None:
    """The album's lineage file, by its path in it, and its text: the one .txt with "lineage" in its name, else the
    only .txt. None when there is none, or several that do not settle it. The file is only read."""
    files = [os.path.relpath(file, album) for file in album_files(album, (".txt",), skip_unreadable=True)]
    named = [file for file in files if "lineage" in os.path.basename(file).lower()]
    for candidates in (named, [file for file in files if file not in named]):
        read = [(file, text) for file in candidates if (text := _read_text(os.path.join(album, file), file))]
        if read:
            return read[0] if len(read) == 1 else None
    return None


async def ask_lineage(album: str) -> str | None:
    """Ask for the rip's lineage, in an editor opened on the album's lineage file; None when none is given.

    An editor closed without saving gives None even when it showed the file's text, so that is asked about.
    """
    question = (
        "Would you like to add the rip's lineage to the torrent description (turntable or deck, cartridge, preamp, "
        "converter, software)?"
    )
    if not await interaction.confirm(question, default=False):
        return None
    name, text = lineage_file(album) or ("", "")
    if name:
        click.secho(f"The editor opens on the text of {name}.", fg="cyan")
    edited = await interaction.edit(text)
    if edited is None and text and await interaction.confirm(f"Use the text of {name} as it is?", default=True):
        edited = text
    return edited if edited is not None and edited.strip() else None


class WithoutLineage(NamedTuple):
    """What a tracker makes of the FLAC conversions of a rip whose lineage is not given."""

    refused: bool  # Else they are made, with a warning
    reason: str


def without_lineage(
    site: str, rules: TagRules, media: str | None, *, own_source: bool, notes: str | None
) -> WithoutLineage | None:
    """What the tracker's rule means for the FLAC conversions of this release; None when it says nothing of them.

    The one place that decides it. A conversion that cites a torrent of the site is not held to it: the lineage is that
    torrent's. salmon does not judge the text: notes count as the lineage.

    Args:
        site: The tracker's name, for the reason.
        media: The release's media, as uploaded.
        own_source: Whether the conversions are described as made from the user's own FLAC (same_rip).
        notes: The user's notes for the run, if any.
    """
    rule = rules.own_rip_without_lineage
    if not rule or not own_source or notes or media not in ANALOG_MEDIA:
        return None
    missing = f"the lineage of your {media} rip is not given"
    if rule == "refused":
        return WithoutLineage(
            True,
            f"{missing}, and {site} takes no FLAC conversion of it without. Run again and write it when salmon asks "
            "for it (with -yyy it does not ask).",
        )
    return WithoutLineage(False, f"{missing}, and {site} wants it with a FLAC conversion.")


def say_without_lineage(
    verdict: WithoutLineage | None,
    site: str,
    rls_data: dict[str, Any],
    track_data: dict[str, Any],
    held: set[str],
    conversions: tuple[str, ...] | None,
    rules: TagRules,
) -> bool:
    """Say the verdict when it is of a FLAC conversion the run may make here; whether one the run wanted is refused.

    Args:
        held: The names of the conversions the edition holds: they are not missed.
        conversions: The kinds selected for the run (--conversions), or None for upload.conversions.
    """
    if verdict is None:
        return False
    options = get_downconversion_options(rls_data, track_data, quiet=True, rules=rules)
    lossless = [option for option in options if option["action"] == "downconvert" and option["name"] not in held]
    named = [option["name"] for option in lossless if conversions is None or conversion_kind(option) in conversions]
    if not named:
        return False
    if not verdict.refused:
        click.secho(f"\nWarning: {verdict.reason} {' and '.join(named)} can go up all the same.", fg="yellow")
        return False
    # With nothing else to make, choose_conversions says why for each kind.
    if _applicable_conversions([option for option in options if option["action"] == "transcode"], conversions):
        click.secho(f"\nNo {' or '.join(named)} for {site}: {verdict.reason}", fg="yellow", bold=True)
    return bool(wanted_conversions(lossless, held, conversions))
