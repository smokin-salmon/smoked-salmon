"""What MusicBrainz states about a track's credits, decided here and applied by the parser (ADR 0007, step 3)."""

from collections.abc import Mapping
from typing import Any, Literal

from salmon.common import RE_FEAT_JOIN
from salmon.common.credits import Role
from salmon.tagger.sources.base import is_classical_release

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


def relation_role(relation: dict[str, Any], classical: bool) -> tuple[Role | Unlisted | None, str]:
    """What a relation to an artist says of the track's credits, and why: the role it gives its artist, "unlisted"
    where they are not an artist of the track, or None where it adds nothing to the credit by itself (a performer's
    instrument, a producer). A conductor or chorus master relation counts on a classical release only, as the other
    stores read a conductor (EXTRA_ROLES)."""
    kind = relation["type"]
    if kind == "remixer":
        return "remixer", "remixer relation"
    if kind in ("conductor", "chorus master") and not classical:
        return None, f"a {kind} relation counts on a classical release only"
    if kind == "conductor":
        return "conductor", "conductor relation"
    if kind == "chorus master":
        return "unlisted", "a chorus master is credited on the recording, but did not perform"
    return None, f"a {kind} relation adds nothing to the credit"


def artist_roles(
    credited: Role | None, effects: set[Role | Unlisted], performs: bool, keeps_main: bool = False
) -> tuple[list[Role], str]:
    """The roles one artist has on a track, and why, decided from all they do: the role their credit gives them (None
    if it names them not), what their relations say (`relation_role`), and whether any says they performed. A
    conductor is a conductor in place of their credit's role, unless they performed too; a chorus master who did not
    perform is out; a remixer is one beside it, for the merge's clean_metadata to decide (ADR 0007 decision 3). Where
    the track would be left with no main (`keeps_main`, decided by `track_roles`), a credited main stays main."""
    roles: list[Role] = [credited] if credited else []
    reasons = [f"credited {credited}" if credited else "not in the artist credit"]
    kept = keeps_main and credited == "main"
    if "conductor" in effects:
        roles = roles if performs or kept else []
        roles.append("conductor")
        if not credited:
            reasons.append("conductor relation")
        elif performs:
            reasons.append("conductor relation beside it, as they performed too")
        elif kept:
            reasons.append("conductor relation beside it, as the track keeps a main")
        else:
            reasons.append("conductor relation, in place of it")
    elif "unlisted" in effects:
        roles = roles if performs or kept else []
        if performs:
            reasons.append("a chorus master who performed too")
        elif kept:
            reasons.append("a chorus master who did not perform, kept as the track keeps a main")
        else:
            reasons.append("a chorus master who did not perform: out")
    if "remixer" in effects:
        roles.append("remixer")
        reasons.append("remixer relation")
    return roles, "; ".join(reasons)


def track_roles(
    names: list[str],
    credited_role: Mapping[str, Role],
    effects: Mapping[str, set[Role | Unlisted]],
    performers: set[str],
) -> tuple[list[tuple[str, Role]], str]:
    """A track's credits, each name and role once, and why: each artist's roles from `artist_roles`, unless that leaves
    the track no main, where the credited mains stay main beside what their relations make them, as the merge's
    classical rule keeps a track a main (`_mains_to_drop`)."""

    def decided(keeps_main: bool) -> list[tuple[str, Role]]:
        roles = (
            artist_roles(credited_role.get(name), effects.get(name, set()), name in performers, keeps_main)[0]
            for name in names
        )
        return list(dict.fromkeys((name, role) for name, theirs in zip(names, roles, strict=True) for role in theirs))

    artists = decided(keeps_main=False)
    if any(role == "main" for _, role in artists) or not any(role == "main" for role in credited_role.values()):
        return artists, "each artist's roles as their credit and relations make them"
    return decided(keeps_main=True), "the relations would leave no main, so the credited mains stay main"


def credited_name(name: str, credited: str | None, relation_credits: set[str]) -> tuple[str, str]:
    """The name an artist is credited as in one role on a track, and why: the artist credit's (their first credit's)
    in every role; else the names that role's relations credit them as, the first in alphabetical order where several
    differ, so the relations' order decides nothing; else their own."""
    if credited:
        return credited, "the artist credit's name, in every role"
    if len(relation_credits) > 1:
        return min(relation_credits), "the relations of this role credit several names: the first alphabetically"
    if relation_credits:
        return next(iter(relation_credits)), "the name this role's relation credits"
    return name, "no credited name: the artist's own"


def work_composers(recording: dict[str, Any]) -> list[str]:
    """The composers of the works a recording performs, each once, in order: the artists of the works' `composer`
    relations. A `revised by`, lyricist, librettist or arranger relation names none."""
    names = [
        relation["artist"]["name"]
        for performance in recording.get("relations", [])
        if performance["target-type"] == "work"
        for relation in performance["work"].get("relations", [])
        if relation["type"] == "composer" and relation.get("artist")
    ]
    return list(dict.fromkeys(names))


def track_credits(
    recording: dict[str, Any], *, classical: bool = False
) -> tuple[list[tuple[str, Role]], list[dict[str, str]]]:
    """A recording's credits as MusicBrainz states them: its artist credit, with what its artist relations say of
    each artist applied (`artist_roles`; a conductor's on a classical release only), each name and role once, and the
    name each artist is credited as where it is not their own (#1114), in the shape Discogs' variations have: the
    artist's name and role, and the name they are credited as. On a classical release (EXTRA_ROLES) the works'
    composers follow as composers."""
    credits = recording["artist-credit"]
    base = parse_artists(credits)
    # Each artist's first credit, whose role credited_role takes too.
    credited_as = {c["artist"]["name"]: c.get("name") or c["artist"]["name"] for c in reversed(credits)}
    effects: dict[str, set[Role | Unlisted]] = {}
    relation_credits: dict[tuple[str, Role | Unlisted], set[str]] = {}
    performers: set[str] = set()
    for relation in recording.get("relations", []):
        if relation["target-type"] != "artist":
            continue
        name = relation["artist"]["name"]
        if relation["type"] in _PERFORMER_RELATIONS:
            performers.add(name)
        role, _ = relation_role(relation, classical)
        if role is None:
            continue
        effects.setdefault(name, set()).add(role)
        if relation.get("target-credit"):
            relation_credits.setdefault((name, role), set()).add(relation["target-credit"])
    credited_role = dict(reversed(base))
    names = list(dict.fromkeys([name for name, _ in base] + list(effects)))
    artists, _ = track_roles(names, credited_role, effects, performers)
    if classical:
        artists.extend([(name, "composer") for name in work_composers(recording) if (name, "composer") not in artists])
    spelled = {(n, r): credited_name(n, credited_as.get(n), relation_credits.get((n, r), set()))[0] for n, r in artists}
    variations = [
        {"name": name, "role": role, "anv": spelled[name, role]}
        for name, role in artists
        if spelled[name, role] != name
    ]
    return artists, variations


def release_genres(release: dict[str, Any]) -> list[str]:
    """The genres MusicBrainz gives a release and its release group, which often carries them alone. Read for the
    classical gate only: the release's own genres in the merge are left as they were."""
    group = release.get("release-group") or {}
    return [genre["name"] for genre in [*(release.get("genres") or []), *(group.get("genres") or [])]]


# MusicBrainz's genres that name classical music on their own, where salmon's genre table (the other stores' gate)
# knows only classical, baroque, chamber music, choral, modern classical, opera and orchestral.
_CLASSICAL_GENRES = frozenset(
    {
        "contemporary classical",
        "minimalism",
        "post-minimalism",
        "early music",
        "renaissance",
        "romantic classical",
        "impressionism",
        "symphony",
        "concerto",
        "string quartet",
        "oratorio",
        "operetta",
        "lied",
        "art song",
    }
)


def release_is_classical(release: dict[str, Any]) -> bool:
    """Whether a release is classical by its own or its release group's genres: salmon's table, as for the other
    stores (EXTRA_ROLES), or one of MusicBrainz's narrower classical genres."""
    genres = release_genres(release)
    return is_classical_release(genres) or any(genre.lower() in _CLASSICAL_GENRES for genre in genres)
