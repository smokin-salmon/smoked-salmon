"""Choosing which tags a retag changes (#1240).

A retag proposes changes to the files' tags. The user can apply them all, none, or only some: each tag with a
proposed change is a choice, for every file at once. ARTIST and ARTISTS are one choice, as are ALBUMARTIST and
ALBUMARTISTS, so a pair can't end up contradicting itself. A track or disc number and its total are one choice too:
an MP3 or M4A holds them in one frame, where a total can't be written without its number. A tag the retag would
remove is a choice too.

The choices kept (left as the files have them) are remembered from one pass of the metadata loop to the next, so a
later pass never overwrites them without being told to.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

import asyncclick as click

from salmon import interaction
from salmon.common.strings import numeric_id

if TYPE_CHECKING:
    from salmon.tagger.retagger import Change

# The second tag of a pair, and the choice it belongs to.
PAIRED = {
    "artists": "artist",
    "albumartists": "albumartist",
    "tracktotal": "tracknumber",
    "disctotal": "discnumber",
}

_RETAG = "\nWould you like to auto-tag the files with the updated metadata?"
_SELECT = '\nWhich tags would you like to change? (space-separated list of IDs, "0" for none, "*" for all)'


async def ask_retag(choices: list[str], kept: frozenset[str]) -> frozenset[str] | None:
    """Ask whether to retag the files: [Y]es, [n]o, or [s]elect the tags to change.

    Returns the choices to keep as the files have them from now on (none: change every tag), or None to leave the
    files as they are. ``kept`` is an earlier pass's answer: yes keeps those choices again, and select starts from it.
    With fewer than two choices and none of them kept, only yes or no is asked, as before #1240.
    """
    shown = [choice for choice in choices if choice in kept]
    if len(choices) < 2 and not shown:
        return kept if await interaction.confirm(click.style(_RETAG, fg="magenta"), default=True) else None
    names = ", ".join(label_of(choice) for choice in shown)
    keeping = f", keeping {names} as the files have them" if shown else ""
    options = interaction.Options(
        (
            interaction.Option("y", f"Retag, keeping {names}" if shown else "Retag the files"),
            interaction.Option("n", "Leave the files as they are"),
            interaction.Option("s", "Choose the tags to change"),
        )
    )
    while True:
        answer = await interaction.prompt(
            click.style(f"{_RETAG} [Y]es{keeping}, [n]o, [s]elect the tags to change", fg="magenta"),
            default="Y",
            options=options,
        )
        key = str(answer).strip()[:1].lower()
        if key == "y":
            return kept
        if key == "n":
            return None
        if key == "s":
            return await _select(choices, kept)
        click.secho("Type y, n or s.", fg="red")


async def _select(choices: list[str], kept: frozenset[str]) -> frozenset[str]:
    """Ask which choices to apply, ticked as ``kept`` leaves them, and return the choices kept from now on.

    A kept choice that isn't listed (it has no change on this pass) stays kept.
    """
    click.secho("\nTags with a proposed change:", fg="yellow", bold=True)
    for number, choice in enumerate(choices, 1):
        click.echo(f"  {number}. {label_of(choice)}")
    applied = [str(number) for number, choice in enumerate(choices, 1) if choice not in kept]
    default = "*" if len(applied) == len(choices) else " ".join(applied) or "0"
    options = interaction.Options(
        (
            *(interaction.Option(str(number), label_of(choice)) for number, choice in enumerate(choices, 1)),
            interaction.Option("*", "All tags", alone=True),
            interaction.Option("0", "None", alone=True),
        ),
        several=True,
    )
    while True:
        answer = await interaction.prompt(click.style(_SELECT, fg="magenta"), default=default, options=options)
        picked = _picked_rows(str(answer), len(choices))
        if picked is not None:
            unticked = {choice for number, choice in enumerate(choices, 1) if number not in picked}
            return frozenset((kept - set(choices)) | unticked)


def _picked_rows(answer: str, count: int) -> set[int] | None:
    """The row numbers a reply picks, or None (said in red) when it isn't one: ``*`` is every row, ``0`` none.

    ASCII digits only (``numeric_id``): another script's digit is no row anyone meant.
    """
    words = answer.split()
    if not words:
        click.secho('Type the numbers of the tags to change, "0" for none or "*" for all.', fg="red")
        return None
    if words == ["*"]:
        return set(range(1, count + 1))
    if words == ["0"]:
        return set()
    rows = {word: numeric_id(word) for word in words}
    bad = [word for word, row in rows.items() if row is None or not 1 <= row <= count]
    if not bad:
        return {row for row in rows.values() if row is not None}
    click.secho(f"Invalid choices: {' '.join(bad)}. Type numbers between 1 and {count}.", fg="red")
    return None


def choice_of(tag: str) -> str:
    """The choice a tag belongs to: ``artists`` is ``artist``'s."""
    return PAIRED.get(tag, tag)


def label_of(choice: str) -> str:
    """How a choice is named to the user: both tags of a pair."""
    pair = next((tag for tag, first in PAIRED.items() if first == choice), None)
    return f"{choice}/{pair}" if pair else choice


def changed_choices(
    track_changes: Mapping[str, Sequence["Change"]], album_changed: Sequence[str], clear: Mapping[str, Any]
) -> list[str]:
    """The choices with a proposed change: the track tags in file order, then the album tags, then the removed ones.

    A choice is listed once, where its first tag is.
    """
    tags = [change.tag for changes in track_changes.values() for change in changes]
    return list(dict.fromkeys(choice_of(tag) for tag in [*tags, *album_changed, *sorted(clear)]))


def without_kept(
    album_changes: Mapping[str, Any],
    track_changes: Mapping[str, Sequence["Change"]],
    clear: Mapping[str, Any],
    kept: Collection[str],
) -> tuple[dict[str, Any], dict[str, list["Change"]], dict[str, Any]]:
    """The changes, without the tags of the kept choices. Every file stays listed: each one listed is saved."""
    return (
        {tag: value for tag, value in album_changes.items() if choice_of(tag) not in kept},
        {name: [c for c in changes if choice_of(c.tag) not in kept] for name, changes in track_changes.items()},
        {tag: value for tag, value in clear.items() if choice_of(tag) not in kept},
    )


def own_artist_files(track_changes: Mapping[str, Sequence["Change"]], kept: Collection[str]) -> set[str]:
    """The files whose ARTIST change is kept out: they keep an ARTIST of their own, which names them."""
    if "artist" not in kept:
        return set()
    return {name for name, changes in track_changes.items() if any(change.tag == "artist" for change in changes)}


def still_written(
    before: Mapping[str, Any], album: Mapping[str, Any], changed: Collection[str], kept: Collection[str]
) -> dict[str, Any]:
    """The album tags the files hold from salmon's passes.

    That is what this pass changed in a file (``changed``, of ``album``) and did not keep, what an earlier pass wrote
    to a tag this pass kept, and what an earlier pass wrote to a tag whose value is the album's already: the files
    hold it still. A tag the files held with the album's value, that no pass of salmon's wrote, is never listed.
    """
    written = {tag: value for tag, value in album.items() if tag in changed and choice_of(tag) not in kept}
    left = {tag: album[tag] for tag in before if tag in album and tag not in changed and choice_of(tag) not in kept}
    return written | left | {tag: value for tag, value in before.items() if choice_of(tag) in kept}


def record_written(
    written: dict[str, Any],
    album: Mapping[str, Any],
    tags: Mapping[str, Any],
    kept: Collection[str],
    changed: Collection[str],
):
    """Update ``written`` in place with what a retag wrote of ``album`` to the files ``tags`` reads.

    ``changed`` is the album tags a file would get another value for. A field no file has a place for (a catalogue
    number in MP3s) was not written, so is never cleared.
    """
    placed = {tag: value for tag, value in album.items() if any(t.has_field(tag) for t in tags.values())}
    recorded = still_written(written, placed, changed, kept)
    written.clear()
    written.update(recorded)
