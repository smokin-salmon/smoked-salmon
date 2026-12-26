"""What a run's last question about a group said it holds, for the comparison once the group is read again (#1300).

A search row gives a 24-bit FLAC's sample rate only by its edition title, and the group may change between two reads. So
what the question named is noted as it is asked, never worked out again from a later answer of the tracker. Only for a
release whose sample rate counts (rate_places.our_place).
"""

from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from salmon.common.strings import numeric_id

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi


@dataclass(frozen=True)
class ShownGroup:
    # The ids of the torrents it named as holding our format.
    named: frozenset[int] = frozenset()
    # The search row it was asked from, None when it read the group in full. What the row puts beside ours, it does by
    # an edition title alone; kept whole, as the review may change our edition.
    row: dict[str, Any] | None = None

    def named_all(self, held: Iterable[Mapping[str, Any]]) -> bool:
        """Whether it named every one of these torrents of the fetched group. One with no id was not named."""
        return all(numeric_id(torrent.get("id")) in self.named for torrent in held)


# By tracker and group. Replaced, never changed in place: a web job's run must not write into another's.
_shown: ContextVar[Mapping[tuple[str, int], ShownGroup] | None] = ContextVar("shown_groups", default=None)


def note_shown(gazelle_site: "BaseGazelleApi", group_id: int, shown: ShownGroup) -> None:
    _shown.set({**(_shown.get() or {}), (gazelle_site.site_code, group_id): shown})


def shown_group(gazelle_site: "BaseGazelleApi", group_id: int) -> ShownGroup:
    """What the run's last question about the group said; that it named nothing, when none was asked."""
    return (_shown.get() or {}).get((gazelle_site.site_code, group_id), ShownGroup())
