"""What MusicBrainz states about a track's credits, decided here and applied by the parser (ADR 0007, step 3)."""

from typing import Any, Literal

from salmon.common import RE_FEAT_JOIN
from salmon.common.credits import Role

# A relation that takes its artist out of the track's credits: MusicBrainz credits the chorus master on the recording,
# but the chorus master did not perform the track.
Unlisted = Literal["unlisted"]
# The relations that say an artist performed, whatever else they did on the recording: a pianist who conducts is still
# a performer of the track.
_PERFORMER_RELATIONS = frozenset({"instrument", "vocal", "performing orchestra", "performer"})


def parse_artists(artist_credits: list[dict[str, Any]]) -> list[tuple[str, Role]]:
    """
    Create the artists list from a MusicBrainz artist credit. Each credit carries the join
    phrase to the next; after a feat. one (" feat. ", " ft. ", " featuring "), all of the
    artists are guests, as for a Discogs join.
    """
    artists: list[tuple[str, Role]] = []
    is_guest = False
    for credit in artist_credits:
        artists.append((credit["artist"]["name"], "guest" if is_guest else "main"))
        if RE_FEAT_JOIN.fullmatch((credit.get("joinphrase") or "").strip()):
            is_guest = True
    return artists


def relation_role(relation: dict[str, Any]) -> tuple[Role | Unlisted | None, str]:
    """What a relation to an artist says of the track's credits, and why: the role it gives its artist, "unlisted"
    where they are not an artist of the track, or None where it adds nothing to the credit by itself (a performer's
    instrument, a producer)."""
    kind = relation["type"]
    if kind == "remixer":
        return "remixer", "remixer relation"
    if kind == "conductor":
        return "conductor", "conductor relation"
    if kind == "chorus master":
        return "unlisted", "a chorus master is credited on the recording, but did not perform"
    return None, f"a {kind} relation adds nothing to the credit"


def artist_roles(credited: Role | None, effects: set[Role | Unlisted], performs: bool) -> list[Role]:
    """The roles one artist has on a track, decided from all they do: the role their credit gives them (None if it
    names them not), what their relations say (`relation_role`), and whether any says they performed. A conductor is a
    conductor in place of their credit's role, unless they performed too; a chorus master who did not perform is out; a
    remixer is one beside it, for the merge's clean_metadata to decide (ADR 0007 decision 3)."""
    roles: list[Role] = [credited] if credited else []
    if "conductor" in effects:
        roles = roles if performs else []
        roles.append("conductor")
    elif "unlisted" in effects and not performs:
        roles = []
    if "remixer" in effects:
        roles.append("remixer")
    return roles


def track_credits(recording: dict[str, Any]) -> tuple[list[tuple[str, Role]], list[dict[str, str]]]:
    """A recording's credits as MusicBrainz states them: its artist credit, with what its artist relations say of
    each artist applied (`artist_roles`), each name and role once, and the name each artist is credited as where it is
    not their own (#1114), in the shape Discogs' variations have: the artist's name and role, and the name they are
    credited as."""
    credits = recording["artist-credit"]
    base = parse_artists(credits)
    credited_as = {credit["artist"]["name"]: credit.get("name") or credit["artist"]["name"] for credit in credits}
    effects: dict[str, set[Role | Unlisted]] = {}
    performers: set[str] = set()
    for relation in recording.get("relations", []):
        if relation["target-type"] != "artist":
            continue
        name = relation["artist"]["name"]
        if relation["type"] in _PERFORMER_RELATIONS:
            performers.add(name)
        role, _ = relation_role(relation)
        if role is None:
            continue
        effects.setdefault(name, set()).add(role)
        if relation.get("target-credit"):
            credited_as.setdefault(name, relation["target-credit"])
    credited_role = dict(reversed(base))
    names = list(dict.fromkeys([name for name, _ in base] + list(effects)))
    artists: list[tuple[str, Role]] = [
        (name, role)
        for name in names
        for role in artist_roles(credited_role.get(name), effects.get(name, set()), name in performers)
    ]
    artists = list(dict.fromkeys(artists)) or base
    variations = [
        {"name": name, "role": role, "anv": credited_as[name]}
        for name, role in artists
        if credited_as.get(name, name) != name
    ]
    return artists, variations
