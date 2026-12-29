"""Our release and the group a question asks about, row by row, for salmon web to draw side by side (#1307).

Everything here is read from what the question already holds, a search row or the group read in full: nothing is
requested and nothing is printed. A tracker's text is unescaped as it is read, and a value that cannot be read is
shown as missing, so no answer of a tracker's stops the question.

The rows are information. A difference changes no default and blocks nothing.
"""

import html
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from salmon.common.constants import AUDIO_EXTENSIONS
from salmon.common.file_list import file_list
from salmon.common.files import is_apple_double
from salmon.common.strings import (
    classical_artist_matches,
    comparable,
    group_credit_is_ours,
    group_title_forms,
    join_artists,
    names_no_artist,
    numeric_id,
)
from salmon.interaction import Comparison, ComparisonRow
from salmon.uploader.dupe_checker import matching_torrents, remaster_text
from salmon.uploader.upload import generate_catno

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

_MISSING = "–"
# What reading a tracker's answer of an unexpected shape raises.
_UNREADABLE = (AttributeError, KeyError, TypeError, ValueError)
_EDITION = "Edition (year, title)"


def compare_with_group(release: dict[str, Any] | None, rset: dict, gazelle_site: "BaseGazelleApi") -> Comparison | None:
    """Our release and the group, side by side.

    Args:
        release: Our release, as the group question takes it; None when there is none, and then nothing is compared.
        rset: The group: a search row, or the group read in full (it has a "group" key).
        gazelle_site: The tracker, for its name, the group's page and its release types.

    Returns:
        The comparison, a row missing on both sides left out; None without a release.
    """
    if not release:
        return None
    pairs = _read(lambda: list(release.get("artists") or []), [])
    full = "group" in rset
    names = _read(lambda: [_text(a["name"]) for a in rset["group"]["musicInfo"]["artists"]], []) if full else []
    values = [
        ("Artist", _our_artist(pairs), _shown(lambda: join_artists(names) if full else _text(rset["artist"]))),
        ("Title", _shown(lambda: release["title"]), _shown(lambda: _text(rset["groupName"]))),
        (
            "Original year",
            _shown(lambda: _year(release.get("group_year")) or _year(release.get("year"))),
            _shown(lambda: _year(rset["groupYear"])),
        ),
        ("Release type", _shown(lambda: release["rls_type"]), _shown(lambda: _release_type(rset, gazelle_site))),
        *_edition_values(release, rset),
    ]
    rows = []
    for label, ours, theirs in values:
        if ours == theirs == _MISSING:
            continue
        differs, reason = _decide(label, ours, theirs, release, names)
        rows.append(ComparisonRow(label, ours, theirs, differs, reason))
    link = _read(lambda: f"{gazelle_site.base_url}/torrents.php?id={int(rset['groupId'])}", None)
    return Comparison(gazelle_site.site_string, tuple(rows), link)


def facts_for_comparison(data: dict[str, Any], torrent: dict[str, Any], gazelle_site: "BaseGazelleApi") -> dict:
    """What a cross-upload's release lacks for the comparison: its release type, from the form sent to the target, and
    how many audio files the source torrent lists."""
    types = {value: name for name, value in gazelle_site.release_types.items()}
    return {"rls_type": types.get(data["releasetype"]), "track_count": _read(lambda: _audio_files(torrent), 0)}


def _decide(label: str, ours: str, theirs: str, release: dict[str, Any], their_names: list[str]) -> tuple[bool, str]:
    """Whether a row suggests the group is another release, with why."""
    if _MISSING in (ours, theirs):
        return False, "missing on one side"
    if label == "Artist":
        same = _same_artist(release.get("artists") or [], theirs, their_names)
        return (False, "names our artists") if same else (True, "Another artist")
    if label == "Title":
        composers = [name for name, role in release.get("artists") or [] if role == "composer"]
        forms, their_forms = group_title_forms(ours, composers), group_title_forms(theirs, composers)
        # A title of signs alone ("!!!") has no form to compare: it is compared as written.
        same = bool(forms & their_forms) if forms and their_forms else ours.strip().casefold() == theirs.casefold()
        return (False, "the same title") if same else (True, "Another title")
    if label == "Original year":
        if not release.get("group_year"):
            return False, "our original year is not known"
        if ours == theirs:
            return False, "the same year"
        # Before the review (no release type yet) our original year is the files' tags', which a reissue's give as
        # their own: only a group that began after them is surely another release.
        if not release.get("rls_type") and int(theirs) < int(ours):
            return False, "our files' year may be a reissue's"
        return True, "Another year"
    if label == "Release type":
        if "unknown" in (comparable(ours), comparable(theirs)):
            return False, "a type is not known"
        return (False, "the same type") if comparable(ours) == comparable(theirs) else (True, "Another type")
    return False, "one group holds other editions, media and labels"


def _same_artist(pairs: list, credit: str, their_names: list[str]) -> bool:
    """Whether the group's credit is ours, as suggest_group reads it, and for what only a comparison has to read."""
    if group_credit_is_ours(credit, pairs):
        return True
    mains = [name for name, role in pairs if role == "main"]
    # The group read in full lists its artists apart, in an order of its own.
    if their_names and {_name_key(name) for name in their_names} == {_name_key(name) for name in mains}:
        return True
    # A search row joins two with "&", in an order of its own too. It is not split: a name may hold one.
    orders = (mains, mains[::-1])
    if len(mains) <= 2 and _name_key(credit) in {_name_key(" & ".join(order)) for order in orders}:
        return True
    # A search row names three artists or more "Various Artists".
    if names_no_artist(credit):
        return len(set(mains)) > 2
    # With no composer of ours, a classical credit is checked by its performers alone.
    composer_part, classical, _ = credit.partition(" performed by ")
    if classical and not any(role == "composer" for _, role in pairs):
        return classical_artist_matches(credit, [composer_part], mains)
    return False


def _name_key(name: str) -> str:
    """comparable(), or for a name of signs alone ("!!!") the name itself: comparable() reads them all as one."""
    return comparable(name) or name.strip().casefold()


def _our_artist(pairs: list) -> str:
    return _shown(lambda: join_artists([name for name, role in pairs if role == "main"] or [name for name, _ in pairs]))


def _release_type(rset: dict, gazelle_site: "BaseGazelleApi") -> str:
    """The group's release type by name: a search row names it, a group read in full mostly gives its number."""
    if "group" not in rset:
        return _text(rset["releaseType"])
    info = rset["group"]
    if name := _text(info.get("releaseTypeName")):
        return name
    return {value: name for name, value in gazelle_site.release_types.items()}[info["releaseType"]]


def _edition_values(release: dict[str, Any], rset: dict) -> list[tuple[str, str, str]]:
    """The rows read from the group's torrents of our edition: the edition, media, label, catalogue number, tracks."""
    info = _read(lambda: rset["group"] if "group" in rset else {"year": rset.get("groupYear")}, {})
    # None: the group's torrents, or ours, cannot be told apart, so theirs are not said to lack our edition.
    matched: list[dict] | None = None
    if release.get("source"):
        matched = _read(lambda: [t for t in rset["torrents"] if _in_our_edition(t, info, release)], None)
    filed = [_read(lambda t=t: _filed_as_written(t, info), ("", "", "", "")) for t in matched or []]

    ours_edition = _shown(
        lambda: ", ".join(part for part in (_year(release.get("year")), release.get("edition_title")) if part)
    )
    theirs_edition = _distinct([", ".join(part for part in (year, title) if part) for year, title, _, _ in filed])
    if matched == []:
        theirs_edition = "None like yours"
    media = _distinct([_read(lambda t=t: _text(t["media"]), "") for t in matched or []])
    return [
        (_EDITION, ours_edition, theirs_edition),
        ("Media", _shown(lambda: release["source"]), media),
        ("Label", _shown(lambda: release["label"]), _distinct([label for _, _, label, _ in filed])),
        ("Catalogue number", _shown(lambda: generate_catno(release)), _distinct([catno for *_, catno in filed])),
        ("Tracks", _our_tracks(release), _their_tracks(rset, matched)),
    ]


def _in_our_edition(torrent: dict, info: dict, release: dict[str, Any]) -> bool:
    """Whether a torrent of the group is in our edition (year, edition title, media), whatever its format: the edition
    a group holds in other formats is the usual one to upload into."""
    ours = {**release, "format": torrent.get("format"), "encoding": torrent.get("encoding")}
    return bool(matching_torrents({"group": info, "torrents": [torrent]}, ours))


def _filed_as_written(torrent: dict, info: dict) -> tuple[str, str, str, str]:
    """A torrent's edition year, title, label and catalogue number to show; an original release takes the group's."""
    fields = remaster_text(torrent)
    if fields is None:
        fields = (info.get("year"), "", info.get("recordLabel"), info.get("catalogueNumber"))
    year, title, label, catno = fields
    return _year(year), _text(title), _text(label), _text(catno)


def _our_tracks(release: dict[str, Any]) -> str:
    return _shown(
        lambda: sum(len(disc) for disc in (release.get("tracks") or {}).values()) or release.get("track_count") or ""
    )


def _their_tracks(rset: dict, matched: list[dict] | None) -> str:
    """The audio files the torrents of our edition list, or with none, the group's. Only a group read in full lists
    files: fileCount counts covers and logs too."""
    torrents = matched or _read(lambda: list(rset["torrents"]), [])
    counts = [_read(lambda t=t: _audio_files(t), 0) for t in torrents]
    return ", ".join(str(count) for count in dict.fromkeys(counts) if count) or _MISSING


def _audio_files(torrent: dict) -> int:
    return sum(
        path.lower().endswith(tuple(AUDIO_EXTENSIONS)) and not is_apple_double(path) for path in file_list(torrent)
    )


def _distinct(values: list[str]) -> str:
    """The values, each once however it is spaced or cased."""
    found: dict[str, str] = {}
    for value in values:
        if value:
            found.setdefault(comparable(value) or value, value)
    return "; ".join(found.values()) or _MISSING


def _text(value: object) -> str:
    """A tracker's text, unescaped; "" for anything that is no text."""
    return html.unescape(value).strip() if isinstance(value, str) else ""


def _year(value: object) -> str:
    """A year, "" for none: 0 is a year not known."""
    number = numeric_id(value)
    return str(number) if number else ""


def _read[T](read: Callable[[], Any], unreadable: T) -> Any | T:
    """What `read` gives, or `unreadable` for a tracker's answer of an unexpected shape."""
    try:
        return read()
    except _UNREADABLE:
        return unreadable


def _shown(read: Callable[[], Any]) -> str:
    """A value as a row shows it."""
    value = _read(read, None)
    return str(value).strip() if value else _MISSING
