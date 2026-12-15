"""What MusicBrainz states about a track's credits, decided here and applied by the parser (ADR 0007, step 3)."""

import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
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


def _is_latin(name: str) -> bool:
    # A modifier letter (the ʿ in "Saʿid") is punctuation to a reader, though Unicode calls it a letter.
    letters = [char for char in name if char.isalpha() and unicodedata.category(char) != "Lm"]
    return bool(letters) and all(unicodedata.name(char, "").startswith("LATIN") for char in letters)


def composer_name(artist: dict[str, Any], aliases: list[dict[str, Any]]) -> tuple[str | None, str]:
    """The name a composer is credited under, and why: RED's composer tag takes the Latin alphabet, diacritics kept,
    in the English form ("Béla Bartók", not MusicBrainz's "Bartók Béla"; "Pyotr Ilyich Tchaikovsky", not the Cyrillic).
    That is the primary English alias ("en" before "en_GB"), else the longest other English one, taken from those that
    are an artist name and have not ended where there are any, and from all of them (an ended name, a search hint)
    where there are none; else their own name if every letter of it is Latin. None without any of those: salmon
    leaves the name out rather than write one RED would trump."""
    english = [
        alias
        for alias in (aliases if isinstance(aliases, list) else [])
        if isinstance(alias, dict)
        and isinstance(alias.get("name"), str)
        and str(alias.get("locale")).partition("_")[0] == "en"
        and _is_latin(alias["name"])
    ]
    primary = sorted((alias for alias in english if alias.get("primary")), key=lambda alias: alias["locale"] != "en")
    if primary:
        return primary[0]["name"], "the primary English alias"
    if english:
        # An artist search's aliases (`fetch_artist_aliases`) say an alias is retired with `end-date` alone, never
        # `ended`, so one retired with no date cannot be told from a current one there.
        names = [
            a for a in english if a.get("type") == "Artist name" and not (a.get("ended") or a.get("end-date"))
        ] or english
        return max((alias["name"] for alias in names), key=len), "the longest English alias"
    if _is_latin(artist["name"]):
        return artist["name"], "the artist's own name, in Latin letters"
    return None, f"no English alias, and {artist['name']!r} is not in Latin letters"


def _artist_key(artist: dict[str, Any]) -> str:
    return artist.get("id") or artist["name"]


def work_composers(recording: dict[str, Any]) -> list[dict[str, Any]]:
    """The composers of the works a recording performs, each once, in order: the artists of the works' `composer`
    relations. A `revised by`, lyricist, librettist or arranger relation names none, and nor does a special purpose
    artist ("[traditional]", "[unknown]"), which MusicBrainz alone names in brackets."""
    composers = {
        _artist_key(relation["artist"]): relation["artist"]
        for performance in recording.get("relations", [])
        if performance["target-type"] == "work"
        for relation in performance["work"].get("relations", [])
        if relation["type"] == "composer" and relation.get("artist") and not relation["artist"]["name"].startswith("[")
    }
    return list(composers.values())


def _aliases_in(node: Any, found: dict[str, list[dict[str, Any]]]) -> None:
    """Every artist's aliases anywhere in a release: MusicBrainz sends them on an artist's credits only."""
    if isinstance(node, dict):
        if node.get("aliases") and node.get("id"):
            found.setdefault(node["id"], node["aliases"])
        for value in node.values():
            _aliases_in(value, found)
    elif isinstance(node, list):
        for value in node:
            _aliases_in(value, found)


def _known_aliases(
    release: dict[str, Any], looked_up: Mapping[str, list[dict[str, Any]]]
) -> dict[str, list[dict[str, Any]]]:
    aliases: dict[str, list[dict[str, Any]]] = {}
    _aliases_in(release, aliases)
    aliases.update({artist_id: found for artist_id, found in looked_up.items() if found})
    return aliases


def _release_composers(release: dict[str, Any]) -> list[dict[str, Any]]:
    composers = {
        _artist_key(artist): artist
        for disc in release.get("media", [])
        for track in disc.get("tracks", [])
        for artist in work_composers(track["recording"])
    }
    return list(composers.values())


def unaliased_composers(release: dict[str, Any]) -> list[str]:
    """The ids of the release's composers that it gives no aliases for, in order: those still to look up."""
    known: dict[str, list[dict[str, Any]]] = {}
    _aliases_in(release, known)
    return [artist["id"] for artist in _release_composers(release) if artist.get("id") and artist["id"] not in known]


def composer_names(release: dict[str, Any], looked_up: Mapping[str, list[dict[str, Any]]]) -> dict[str, str | None]:
    """Each composer of the release, by id, and the name they are credited under (`composer_name`), from the aliases the
    release gives and those looked up; None where there is no Latin-alphabet name."""
    aliases = _known_aliases(release, looked_up)
    return {
        _artist_key(artist): composer_name(artist, aliases.get(_artist_key(artist), []))[0]
        for artist in _release_composers(release)
    }


def composer_warnings(
    release: dict[str, Any], named: Mapping[str, str | None], looked_up: Mapping[str, list[dict[str, Any]]]
) -> list[str]:
    """What to tell the user of the release's composers: those left out for want of a Latin-alphabet name, and those
    credited under their own because no answer gave their aliases, which may not be the English form. An unanswered
    lookup (failed, or past the cap) may be the reason for either, and a retry may do better."""
    answered: dict[str, list[dict[str, Any]]] = {}
    _aliases_in(release, answered)
    warnings = []
    for artist in _release_composers(release):
        key = _artist_key(artist)
        unanswered = key not in answered and key not in looked_up
        if named.get(key) is None:
            why = "with no aliases found (the lookup may have failed)" if unanswered else "in no Latin-alphabet form"
            warnings.append(f"MusicBrainz names the composer {artist['name']} {why}: not credited.")
        elif unanswered:
            warnings.append(
                f"MusicBrainz's aliases for the composer {artist['name']} could not be looked up: "
                f"credited as {named[key]}."
            )
    return warnings


def _composer_name_for(artist: dict[str, Any], named: Mapping[str, str | None] | None) -> str | None:
    """A composer's name: the release's decision (`composer_names`) where it made one, else their own aliases'."""
    if named is not None and _artist_key(artist) in named:
        return named[_artist_key(artist)]
    return composer_name(artist, artist.get("aliases", []))[0]


def _composer_renames(recordings: Sequence[dict[str, Any]], chosen: Mapping[str, str | None]) -> dict[str, str]:
    """The names in the recordings' credits that are a composer's own, to the names they are credited under as composers
    (`chosen`, by id). The credits past here are names, so a name stays where renaming it would make two artists one:
    another artist of the recordings has it, or has or would take the composer's name."""
    sharing: dict[str, set[str]] = {}
    composers: dict[str, str] = {}
    for recording in recordings:
        artists = [credit["artist"] for credit in recording["artist-credit"]]
        artists += [r["artist"] for r in recording.get("relations", []) if r["target-type"] == "artist"]
        for artist in artists:
            sharing.setdefault(artist["name"], set()).add(_artist_key(artist))
        composers.update({_artist_key(artist): artist["name"] for artist in work_composers(recording)})
    performing = [
        (key, own, name) for key, own in composers.items() if (name := chosen[key]) and key in sharing.get(own, set())
    ]
    taken = Counter(name for _, _, name in performing)
    return {
        own: name
        for key, own, name in performing
        if sharing[own] == {key} and sharing.get(name, set()) <= {key} and taken[name] == 1
    }


def composer_renames(release: dict[str, Any], named: Mapping[str, str | None]) -> dict[str, str]:
    """`_composer_renames` over the whole release: a composer who performs has one name on every track, whether or not
    the track's own recording links a work of theirs."""
    tracks = [track for disc in release.get("media", []) for track in disc.get("tracks", [])]
    return _composer_renames([track["recording"] for track in tracks], named)


def track_credits(
    recording: dict[str, Any],
    *,
    classical: bool = False,
    named: Mapping[str, str | None] | None = None,
    renames: Mapping[str, str] | None = None,
) -> tuple[list[tuple[str, Role]], list[dict[str, str]]]:
    """A recording's credits as MusicBrainz states them: its artist credit, with what its artist relations say of
    each artist applied (`artist_roles`; a conductor's on a classical release only), each name and role once, and the
    name each artist is credited as where it is not their own (#1114), in the shape Discogs' variations have: the
    artist's name and role, and the name they are credited as. On a classical release (EXTRA_ROLES) the works'
    composers follow as composers. `renames` are the release's
    (`composer_renames`); left out, this recording's."""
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
        chosen = {_artist_key(a): _composer_name_for(a, named) for a in work_composers(recording)}
        # One name for all they do on the track: a composer who also plays or conducts is not two artists.
        rename = _composer_renames([recording], chosen) if renames is None else renames
        artists: list[tuple[str, Role]] = list(dict.fromkeys((rename.get(name, name), role) for name, role in artists))
        credited_as = {rename.get(name, name): credited for name, credited in credited_as.items()}
        relation_credits = {(rename.get(name, name), role): names for (name, role), names in relation_credits.items()}
        artists.extend(
            [(n, "composer") for n in dict.fromkeys(chosen.values()) if n and (n, "composer") not in artists]
        )
    spelled = {(n, r): credited_name(n, credited_as.get(n), relation_credits.get((n, r), set()))[0] for n, r in artists}
    variations = [
        {"name": name, "role": role, "anv": spelled[name, role]}
        for name, role in artists
        # A composer goes by the name `composer_name` chose, never by a performing credit's.
        if role != "composer" and spelled[name, role] != name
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
