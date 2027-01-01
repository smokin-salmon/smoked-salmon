import re
from collections import defaultdict
from itertools import pairwise

from salmon.common import RE_FEAT, parse_copyright
from salmon.common.strings import split_type_marker
from salmon.errors import ScrapeError
from salmon.sources import AppleMusicBase
from salmon.tagger.sources.base import MetadataMixin, add_track

ALIAS_GENRE = {
    "Hip-Hop/Rap": {"Hip Hop", "Rap"},
    "R&B/Soul": {"Rhythm & Blues", "Soul"},
    "Music": {},  # Aliasing Music to an empty set because we don't want a genre 'music'
}


class Scraper(AppleMusicBase, MetadataMixin):
    def parse_release_title(self, soup):
        """Parse release title from amp-api album attributes."""
        try:
            title = soup["album"].get("name", "").strip()
            if not title:
                raise ScrapeError("No album name found in Apple Music API response")
            return RE_FEAT.sub("", title)
        except (TypeError, KeyError) as e:
            raise ScrapeError("Failed to parse release title from Apple Music API") from e

    def parse_cover_url(self, soup):
        """Parse cover URL from amp-api album artwork.

        The artwork URL template uses ``{w}x{h}bb.jpg``; we substitute a high
        resolution size so the scraper returns a full-quality image.
        """
        try:
            artwork = soup["album"].get("artwork", {}) or {}
            url_template = artwork.get("url", "")
            if not url_template:
                return None
            return url_template.replace("{w}x{h}", "5000x5000")
        except (TypeError, KeyError) as e:
            raise ScrapeError("Could not parse cover URL from Apple Music API") from e

    def parse_genres(self, soup):
        """Parse genres from amp-api album genreNames list."""
        try:
            genre_names = soup["album"].get("genreNames") or []
            genres: set[str] = set()
            for genre in genre_names:
                if not genre:
                    continue
                aliased = ALIAS_GENRE.get(genre)
                if aliased is not None:
                    genres.update(aliased)
                else:
                    genres.add(genre)
            return genres
        except (TypeError, KeyError) as e:
            raise ScrapeError("Could not parse genres from Apple Music API") from e

    def parse_release_year(self, soup):
        """Parse release year from amp-api album releaseDate."""
        try:
            release_date = soup["album"].get("releaseDate", "")
            if release_date:
                year_match = re.search(r"(\d{4})", release_date)
                if year_match:
                    return int(year_match.group(1))
            raise ScrapeError("No valid release date found in Apple Music API response")
        except (TypeError, ValueError) as e:
            raise ScrapeError("Could not parse release year from Apple Music API") from e

    def parse_release_type(self, soup):
        """Parse release type from amp-api album attributes.

        amp-api exposes ``isSingle`` and ``isCompilation`` boolean flags, and
        the ``name`` field may contain EP/Single suffixes.
        """
        try:
            attrs = soup["album"]
            name = attrs.get("name", "").strip()
            track_count = attrs.get("trackCount", 0) or 0

            if re.search(r"\bE\.?P\.?\b", name, re.IGNORECASE):
                return "EP"
            if split_type_marker(name, bare=False).rls_type == "Single":
                return "Single"

            if attrs.get("isSingle"):
                return "Single"
            if attrs.get("isCompilation"):
                return "Compilation"

            if track_count == 1:
                return "Single"
            if track_count <= 6:
                return "EP"
            return "Album"
        except (TypeError, KeyError) as e:
            raise ScrapeError("Could not parse release type from Apple Music API") from e

    def parse_release_date(self, soup):
        """Parse full release date (YYYY-MM-DD) from amp-api album attributes."""
        try:
            release_date = soup["album"].get("releaseDate", "")
            if release_date:
                return release_date.split("T")[0]
            return None
        except (TypeError, KeyError):
            return None

    def parse_release_label(self, soup):
        """Parse record label from amp-api album attributes."""
        try:
            attrs = soup["album"]
            # amp-api returns recordLabel directly
            label = attrs.get("recordLabel", "")
            if label:
                return label
            # Fall back to copyright string parsing
            copyright_text = attrs.get("copyright", "")
            if copyright_text:
                return parse_copyright(copyright_text)
            return attrs.get("artistName", "Unknown")
        except (TypeError, KeyError) as e:
            raise ScrapeError("Could not parse record label from Apple Music API") from e

    def parse_upc(self, soup):
        """Parse UPC from amp-api album attributes."""
        try:
            return soup["album"].get("upc") or None
        except (TypeError, KeyError):
            return None

    def parse_comment(self, soup):
        """amp-api does not provide editorial notes in the catalog endpoint."""
        return None

    async def parse_tracks(self, soup):
        """Parse tracks from amp-api relationships.tracks.data list.

        Each entry in ``soup["tracks"]`` is a catalog song object with an
        ``attributes`` dict containing name, artistName, trackNumber,
        discNumber, isrc, etc. When the relationship holds the songs' artists
        one by one, in Apple's order, they become separate main credits, except
        for any the title credits as a guest. The ``artistName`` display string
        is used only if the relationship is missing or incomplete: splitting it
        would break names like "Simon & Garfunkel" that hold a separator.
        """
        tracks: dict[str, dict] = defaultdict(dict)

        try:
            track_list = soup.get("tracks", [])
            if not track_list:
                raise ScrapeError("No tracks found in Apple Music API response")

            for item in track_list:
                # Skip music-video or other non-song entries
                if item.get("type") not in ("songs", None):
                    continue

                attrs = item.get("attributes", {}) or {}
                track_num = attrs.get("trackNumber", 0) or 0
                disc_num = attrs.get("discNumber", 1) or 1

                if track_num <= 0:
                    continue

                raw_title = (attrs.get("name") or "").strip()
                title = RE_FEAT.sub("", raw_title)

                artist_rels = (item.get("relationships") or {}).get("artists") or {}
                rel_names: list[str] = []
                for rel in artist_rels.get("data") or []:
                    name = ((rel.get("attributes") or {}).get("name") or "").strip()
                    if rel.get("type") == "artists" and name and name not in rel_names:
                        rel_names.append(name)

                # A title's feat. clause lists guests in free text, even when Apple also lists them in the
                # relationship. Match whole relationship names first so a guest like "Simon & Garfunkel"
                # stays a single guest and is excluded from mains.
                feat_match = RE_FEAT.search(raw_title)
                title_guests = _extract_title_guests(feat_match.group(1), rel_names) if feat_match else []
                artist_name = (attrs.get("artistName") or "").strip()
                artists, explicit_main_artists, _reason = _decide_artists(rel_names, artist_name, title_guests)

                new_track = self.generate_track(
                    trackno=track_num,
                    discno=disc_num,
                    artists=artists,
                    title=title,
                    isrc=attrs.get("isrc"),
                    explicit=attrs.get("contentRating") == "explicit",
                )
                if explicit_main_artists:
                    # These main credits are stated per artist by the store, not inferred from a joined string:
                    # the split-repair and fragment check must keep Apple's own mains intact while still letting
                    # other sources' credits repair against them. See TrackMetadata.explicit_main_artists.
                    new_track["explicit_main_artists"] = True
                add_track(tracks, str(disc_num), track_num, new_track)

            if not tracks:
                raise ScrapeError("No valid song tracks found in Apple Music API response")

            return dict(tracks)

        except (TypeError, KeyError, ValueError) as e:
            raise ScrapeError("Could not parse tracks from Apple Music API") from e


def _with_guests(mains: list[tuple[str, str]], guests: list[str]) -> list[tuple[str, str]]:
    artists = list(mains)
    seen = {name.casefold() for name, role in artists if role == "guest"}
    for guest in guests:
        if guest.casefold() not in seen:
            seen.add(guest.casefold())
            artists.append((guest, "guest"))
    return artists


def _decide_artists(
    rel_names: list[str], artist_name: str, title_guests: list[str]
) -> tuple[list[tuple[str, str]], bool, str]:
    """Decide a track's artist credits, whether its main credits are explicit, and why.

    Apple leaves artists without an artist page out of ``relationships.artists``. Use the relationship
    only when its names account for the whole ``artistName`` display string; otherwise keep the display
    string whole so an unlinked name is neither dropped nor mis-split. Relationship artists after a
    featuring separator in ``artistName`` become guest credits alongside any guests from the title.
    """
    if not artist_name:
        return _with_guests([], title_guests), False, "no display artist"
    if not rel_names:
        return _with_guests([(artist_name, "main")], title_guests), False, "no relationship artists"
    matched = _match_artist_name(rel_names, artist_name)
    if matched is None:
        return _with_guests([(artist_name, "main")], title_guests), False, "relationship incomplete for display artist"

    guests = [*title_guests]
    guest_keys = {guest.casefold() for guest in guests}
    for guest in _display_guests(artist_name, matched):
        if guest.casefold() not in guest_keys:
            guest_keys.add(guest.casefold())
            guests.append(guest)

    mains: list[tuple[str, str]] = []
    for name in rel_names:
        if name.casefold() not in guest_keys and (name, "main") not in mains:
            mains.append((name, "main"))
    if not mains:
        return _with_guests([(artist_name, "main")], guests), False, "all relationship artists are guests"
    return _with_guests(mains, guests), True, "relationship covers display artist"


_RE_ARTIST_GAP = re.compile(
    r"^(?:\s*(?:,\s*)?[&,;/\\]\s*|(?:,\s*|\s+)(?:and|feat|ft|featuring|with)\.?\s+)$",
    re.IGNORECASE,
)
_RE_FEAT_GAP = re.compile(r"^(?:,\s*|\s+)(?:feat|ft|featuring)\.?\s+$", re.IGNORECASE)


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _is_whole_token(text: str, start: int, end: int) -> bool:
    """Whether ``text[start:end]`` is not embedded inside a larger word."""
    left_ok = start == 0 or not _is_word_char(text[start]) or not _is_word_char(text[start - 1])
    right_ok = end == len(text) or not _is_word_char(text[end - 1]) or not _is_word_char(text[end])
    return left_ok and right_ok


def _match_artist_name(names: list[str], artist_name: str) -> list[tuple[int, int, str]] | None:
    """Return ordered ``(start, end, name)`` spans covering ``artist_name`` with only separators between them.

    Apple's relationship leaves out artists without an artist page. If it only accounts for part of
    ``artistName``, returns ``None`` so the missing name is kept in the whole display string.
    """
    if not names:
        return None
    matched: list[tuple[int, int, str]] = []
    for name in sorted(names, key=len, reverse=True):
        for match in re.finditer(re.escape(name), artist_name, flags=re.IGNORECASE):
            start, end = match.start(), match.end()
            if _is_whole_token(artist_name, start, end) and not any(s < end and start < e for s, e, _ in matched):
                matched.append((start, end, name))
                break
    if not matched:
        return None
    matched.sort()
    if artist_name[: matched[0][0]].strip() or artist_name[matched[-1][1] :].strip():
        return None
    if not all(
        _RE_ARTIST_GAP.match(artist_name[end:next_start]) for (_, end, _), (next_start, _, _) in pairwise(matched)
    ):
        return None
    return matched


def _display_guests(artist_name: str, matched: list[tuple[int, int, str]]) -> list[str]:
    """Return relationship artist names that appear after a featuring separator in ``artist_name``."""
    guests: list[str] = []
    in_feat = False
    for (_, end, _), (next_start, _, next_name) in pairwise(matched):
        if _RE_FEAT_GAP.match(artist_name[end:next_start]):
            in_feat = True
        if in_feat and next_name not in guests:
            guests.append(next_name)
    return guests


_RE_GUEST_SEP_END = re.compile(r"(?:[&,;/\\]|\s(?:and|feat|ft|featuring|with)\.?)\s*$", re.IGNORECASE)
_RE_GUEST_SEP_START = re.compile(r"^\s*(?:[&,;/\\]|(?:and|feat|ft|featuring|with)\.?(?:\s|$))", re.IGNORECASE)


def _is_unspaced_slash(left: str, right: str) -> bool:
    """Whether the characters around a gap (two on the side of the slash) are joined by a slash with no space."""
    if len(left) == 2 and left[1] in "/\\":
        return _is_word_char(left[0]) and _is_word_char(right)
    return bool(left) and _is_word_char(left) and len(right) == 2 and right[0] in "/\\" and _is_word_char(right[1])


def _ends_with_name(text: str, names: list[str]) -> bool:
    """Whether ``text`` ends with one of ``names`` as whole words: "Mac" does not end with the name "AC"."""
    folded = text.casefold()
    return any(
        folded.endswith(name) and not (_is_word_char(name[:1]) and _is_word_char(folded[: -len(name)][-1:]))
        for name in map(str.casefold, filter(None, names))
    )


def _starts_with_name(text: str, names: list[str]) -> bool:
    """Whether ``text`` starts with one of ``names`` as whole words: "DCX" does not start with the name "DC"."""
    folded = text.casefold()
    return any(
        folded.startswith(name) and not (_is_word_char(name[-1:]) and _is_word_char(folded[len(name) :][:1]))
        for name in map(str.casefold, filter(None, names))
    )


def _is_guest_unit(feat_text: str, start: int, end: int, rel_names: list[str]) -> bool:
    """Whether ``feat_text[start:end]`` stands as a complete guest entry rather than words inside another name."""
    before = feat_text[:start]
    after = feat_text[end:]
    if _is_unspaced_slash(before[-2:], feat_text[start : start + 1]) and not _ends_with_name(before[:-1], rel_names):
        return False  # "AC/DC" is one name, not "AC" and "DC"
    if _is_unspaced_slash(feat_text[end - 1 : end], after[:2]) and not _starts_with_name(after[1:], rel_names):
        return False
    left_ok = not before.strip() or bool(_RE_GUEST_SEP_END.search(before))
    right_ok = not after.strip() or bool(_RE_GUEST_SEP_START.match(after))
    return left_ok and right_ok


def _extract_title_guests(feat_text: str, rel_names: list[str]) -> list[str]:
    """Parse guest artists from a title's feat. clause, keeping whole relationship names intact."""
    matched: list[tuple[int, int, str]] = []
    for name in sorted(rel_names, key=len, reverse=True):
        for match in re.finditer(re.escape(name), feat_text, flags=re.IGNORECASE):
            start, end = match.start(), match.end()
            if _is_guest_unit(feat_text, start, end, rel_names) and not any(
                s < end and start < e for s, e, _ in matched
            ):
                matched.append((start, end, name))
                break
    if not matched:
        return _parse_guest_artists(feat_text)

    matched.sort()
    guests: list[str] = []
    seen: set[str] = set()
    pos = 0
    for start, end, name in matched:
        for guest in _parse_unmatched_guests(feat_text[pos:start], after_match=pos > 0, before_match=True):
            guest = guest.strip(" &,;/\\")
            if guest and guest.casefold() not in seen:
                seen.add(guest.casefold())
                guests.append(guest)
        if name.casefold() not in seen:
            seen.add(name.casefold())
            guests.append(name)
        pos = end
    for guest in _parse_unmatched_guests(feat_text[pos:], after_match=True, before_match=False):
        guest = guest.strip(" &,;/\\")
        if guest and guest.casefold() not in seen:
            seen.add(guest.casefold())
            guests.append(guest)
    return guests


def _parse_unmatched_guests(text: str, *, after_match: bool, before_match: bool) -> list[str]:
    """Parse free text beside matched relationship names, consuming only the separators at those boundaries.

    A leading separator is one only when a matched name precedes the text, a trailing one only when a matched
    name follows it: "And One" at the start of the clause is a name.
    """
    if after_match:
        text = _RE_GUEST_SEP_START.sub("", text)
    if before_match:
        text = _RE_GUEST_SEP_END.sub("", text)
    return _parse_guest_artists(text)


def _parse_guest_artists(artist_string: str) -> list[str]:
    """Parse guest artists from a feature string.

    Args:
        artist_string: Raw featured artist string, e.g. "Artist A & Artist B".

    Returns:
        Deduplicated list of artist name strings.
    """
    separators = [" & ", " and ", ", ", " feat. ", " ft. ", " featuring "]
    normalized = artist_string
    for sep in separators:
        normalized = normalized.replace(sep, " | ")

    seen: set[str] = set()
    result: list[str] = []
    for artist in normalized.split(" | "):
        artist = artist.strip()
        if artist and artist not in seen:
            seen.add(artist)
            result.append(artist)
    return result
