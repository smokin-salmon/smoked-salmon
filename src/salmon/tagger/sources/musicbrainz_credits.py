"""What MusicBrainz states about a track's credits, decided here and applied by the parser (ADR 0007, step 3)."""

from collections.abc import Sequence
from typing import Any


def credited_names(credits: list[dict[str, Any]], roles: Sequence[str]) -> list[dict[str, str]]:
    """The name each credit gives its artist, for each whose name is not the artist's own, in the shape Discogs'
    variations have: the artist's name and role, and the name it is credited as (#1114). `roles` is each credit's."""
    return [
        {"name": credit["artist"]["name"], "role": role, "anv": credit["name"]}
        for credit, role in zip(credits, roles, strict=True)
        if credit["name"] != credit["artist"]["name"]
    ]
