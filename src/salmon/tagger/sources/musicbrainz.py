import re
from collections import defaultdict
from typing import Any

import asyncclick as click

from salmon.common.credits import claimed, set_claims
from salmon.errors import ScrapeError
from salmon.sources import MusicBrainzBase, is_placeholder_catno
from salmon.sources.musicbrainz import NotFoundError
from salmon.tagger.sources.base import MetadataMixin, add_track
from salmon.tagger.sources.musicbrainz_credits import (
    composer_names,
    release_is_classical,
    track_credits,
    unaliased_composers,
    unnamed_composers,
)

RELEASE_TYPES = {
    "Album": "Album",
    "Single": "Single",
    "EP": "EP",
    "Compilation": "Compilation",
    "Soundtrack": "Soundtrack",
    "Interview": "Interview",
    "Live": "Live album",
    "Remix": "Remix",
    "DJ-mix": "DJ Mix",
    "Mixtape/Street": "Mixtape",
}


# The key fetch_data keeps the release's front cover under, fetched there so the synchronous parse asks nothing.
FRONT_COVER = "salmon-front-cover"
# The key fetch_data keeps the aliases of a classical release's composers under, looked up there for the same reason:
# MusicBrainz sends aliases on an artist's credits only, and the work relations carry none.
ALIASES = "salmon-composer-aliases"


# The secondary types MusicBrainz's XML serializer gave in place of Album, the first the group has in this order.
_ALBUM_FALLBACK_TYPES = ("Compilation", "Remix", "Soundtrack", "Live", "Spokenword", "Interview")


def release_group_type(group: dict[str, Any]) -> str | None:
    """The release group's type as MusicBrainz's XML gave it, in its one `type` attribute."""
    primary = group.get("primary-type")
    secondaries = group.get("secondary-types") or []
    if primary == "Album":
        return next((kind for kind in _ALBUM_FALLBACK_TYPES if kind in secondaries), primary)
    if primary:
        return primary
    return secondaries[0] if secondaries else None


class Scraper(MusicBrainzBase, MetadataMixin):
    states_credits = True

    async def fetch_data(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        follow_redirects: bool = True,
        rls_id: Any = None,
    ) -> dict[str, Any]:
        release = await super().fetch_data(url, params, headers, follow_redirects, rls_id)
        release_answer = self.last_answer
        try:
            release[FRONT_COVER] = await self.front_cover(release)
            release[ALIASES] = await self.composer_aliases(release)
        finally:
            # A later error is the release's, not the Cover Art Archive's (#980).
            self.last_answer = release_answer
        return release

    async def composer_aliases(self, release: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        """The aliases of the composers a classical release's works name that the release gives none for, from a
        bounded lookup (`fetch_artist_aliases`); none, and no request, for a release that is not classical."""
        if not release_is_classical(release):
            return {}
        ids = unaliased_composers(release)
        return await self.fetch_artist_aliases(ids) if ids else {}

    async def front_cover(self, release: dict[str, Any]) -> str | None:
        """The release's approved front image in the Cover Art Archive; None, and no request, if it has none."""
        if not (release.get("cover-art-archive") or {}).get("front"):
            return None
        try:
            images = await self.fetch_cover_art(release["id"])
        except NotFoundError:
            return None
        except ScrapeError:
            images = None
        entries = images.get("images") if images is not None else None
        if not isinstance(entries, list) or not all(isinstance(image, dict) for image in entries):
            # No cover rather than no release.
            click.secho("Cover Art Archive request failed: no cover.", fg="yellow")
            return None
        for image in entries:
            if image.get("approved") and image.get("front"):
                return image.get("image")
        return None

    def parse_release_title(self, soup):
        return soup["title"]

    def parse_cover_url(self, soup):
        return soup.get(FRONT_COVER)

    def parse_release_year(self, soup):
        date = self.parse_release_date(soup)
        try:
            match = re.search(r"(\d{4})", date) if date else None
            return int(match[1]) if match else None
        except (TypeError, IndexError):
            return None

    def parse_release_date(self, soup):
        # The JSON gives "" for an event with no date, where the XML had no date.
        try:
            return soup["release-events"][0]["date"] or None
        except (KeyError, IndexError):
            return None

    def parse_release_group_year(self, soup) -> int | None:
        try:
            first_release_date = soup["release-group"]["first-release-date"]
            match = re.search(r"(\d{4})", first_release_date) if first_release_date else None
            return int(match[1]) if match else self.parse_release_year(soup)
        except (KeyError, IndexError, TypeError):
            return self.parse_release_year(soup)

    def parse_release_label(self, soup):
        try:
            return soup["label-info"][0]["label"]["name"]
        except (KeyError, IndexError, TypeError):  # TypeError: a label-info with a null label
            return None

    def parse_release_catno(self, soup):
        try:
            catno = soup["label-info"][0]["catalog-number"]
            if not catno:
                return None

            # Convert to string and clean whitespace
            catno = str(catno).strip()

            # Exact matches of none variants only (case insensitive)
            if is_placeholder_catno(catno):
                return None

            # Don't match "non" or "NON" as they're often part of valid catalog numbers
            # Don't match if "none" is part of a longer string (e.g. "none33", "ONONE", "None Audio")
            return catno

        except (KeyError, IndexError):
            return None

    def parse_upc(self, soup):
        return soup.get("barcode") or None

    def parse_release_type(self, soup):
        try:
            kind = release_group_type(soup["release-group"])
        except KeyError:
            return None
        return RELEASE_TYPES.get(kind) if kind else None

    async def parse_tracks(self, soup):
        tracks = defaultdict(dict)
        classical = release_is_classical(soup)
        looked_up = soup.get(ALIASES) or {}
        named = composer_names(soup, looked_up) if classical else {}
        for name, has_aliases in unnamed_composers(soup, named, looked_up) if classical else []:
            why = "in no Latin-alphabet form" if has_aliases else "with no aliases found (the lookup may have failed)"
            click.secho(f"MusicBrainz names the composer {name} {why}: not credited.", fg="yellow")
        for disc in soup["media"]:
            # MusicBrainz leaves out the tracks of a disc with data tracks only.
            for track in disc.get("tracks", []):
                try:
                    artists, variations = track_credits(track["recording"], classical=classical, named=named)
                    new_track = self.generate_track(
                        trackno=track["number"],
                        discno=disc["position"],
                        artists=[],
                        title=track["title"] if "title" in track else track["recording"]["title"],
                    )
                    credited_as = {(v["name"], v["role"]): v["anv"] for v in variations}
                    set_claims(
                        new_track,
                        [claimed(n, r, credited_as=credited_as.get((n, r))) for n, r in artists],
                    )
                    add_track(tracks, str(disc["position"]), str(track["number"]), new_track)
                except (ValueError, IndexError) as e:
                    raise ScrapeError("Could not parse tracks.") from e
        return dict(tracks)
