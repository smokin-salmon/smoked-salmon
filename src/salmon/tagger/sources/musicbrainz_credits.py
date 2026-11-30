"""What MusicBrainz states about a track's credits, decided here and applied by the parser (ADR 0007, step 3)."""

from typing import Any, Literal

from salmon.common import RE_FEAT_JOIN
from salmon.common.credits import Role

# A relation that takes its artist out of the track's credits: MusicBrainz credits the chorus master on the recording,
# but the chorus master did not perform the track.
Unlisted = Literal["unlisted"]
_CHORUS_MASTER = "chorus master"


def parse_artists(artist_credits: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """
    Create the artists list from a MusicBrainz artist credit. Each credit carries the join
    phrase to the next; after a feat. one (" feat. ", " ft. ", " featuring "), all of the
    artists are guests, as for a Discogs join.
    """
    artists = []
    is_guest = False
    for credit in artist_credits:
        artists.append((credit["artist"]["name"], "guest" if is_guest else "main"))
        if RE_FEAT_JOIN.fullmatch((credit.get("joinphrase") or "").strip()):
            is_guest = True
    return artists


def relation_role(relation: dict[str, Any]) -> tuple[Role | Unlisted | None, str]:
    """What a relation to an artist says of the track's credits, and why: the role it gives its artist, "unlisted"
    where they are not an artist of the track, or None where it says nothing the credit does not (a performer's
    instrument, a producer)."""
    kind = relation["type"]
    if kind == "remixer":
        return "remixer", "remixer relation"
    if kind == "conductor":
        if _CHORUS_MASTER in relation.get("attributes", ()):
            return "unlisted", "a chorus master is credited on the recording, but did not perform"
        return "conductor", "conductor relation"
    return None, f"a {kind} relation adds nothing to the credit"


def track_credits(recording: dict[str, Any]) -> tuple[list[tuple[str, str]], list[dict[str, str]]]:
    """A recording's credits as MusicBrainz states them: its artist credit with each artist relation applied
    (`relation_role`), and the name each artist is credited as where it is not their own (#1114), in the shape Discogs'
    variations have: the artist's name and role, and the name they are credited as."""
    credits = recording["artist-credit"]
    artists = parse_artists(credits)
    credited_as = {credit["artist"]["name"]: credit["name"] for credit in credits}
    for relation in recording.get("relations", []):
        if relation["target-type"] != "artist":
            continue
        role, _ = relation_role(relation)
        if role is None:
            continue
        name = relation["artist"]["name"]
        if role == "unlisted":
            artists = [credit for credit in artists if credit[0] != name]
        elif role != "remixer" and any(artist == name for artist, _ in artists):
            artists = [(artist, role if artist == name else old) for artist, old in artists]
        elif (name, role) not in artists:
            artists.append((name, role))
        if relation.get("target-credit"):
            credited_as.setdefault(name, relation["target-credit"])
    variations = [
        {"name": name, "role": role, "anv": credited_as[name]}
        for name, role in artists
        if credited_as.get(name, name) != name
    ]
    return artists, variations
