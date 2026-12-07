"""Choosing which tags a retag changes (#1240).

A retag proposes changes to the files' tags. The user can apply them all, none, or only some: each tag with a
proposed change is a choice, for every file at once. ARTIST and ARTISTS are one choice, as are ALBUMARTIST and
ALBUMARTISTS, so a pair can't end up contradicting itself. A tag the retag would remove is a choice too.

The choices kept (left as the files have them) are remembered from one pass of the metadata loop to the next, so a
later pass never overwrites them without being told to.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from salmon.tagger.retagger import Change

# The second tag of a pair, and the choice it belongs to.
PAIRED = {"artists": "artist", "albumartists": "albumartist"}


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


def still_written(before: Mapping[str, Any], now: Mapping[str, Any], kept: Collection[str]) -> dict[str, Any]:
    """The album tags the files hold from salmon's passes: what this pass wrote, and what an earlier one wrote to a
    tag this pass kept, which the files still hold."""
    written = {tag: value for tag, value in now.items() if choice_of(tag) not in kept}
    return written | {tag: value for tag, value in before.items() if choice_of(tag) in kept}
