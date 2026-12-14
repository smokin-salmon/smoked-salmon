import re
from typing import Any

from bs4 import BeautifulSoup

from salmon.sources import bandcamp_challenge
from salmon.sources.base import PAGE_TIMEOUT, BaseScraper

# Other stores, whose links can have the form of Bandcamp's ("https://open.spotify.com/album/..."): Bandcamp's
# pattern takes any host, for artists' own domains, but not theirs or their subdomains', with or without the root's
# dot ("open.spotify.com."), and with or without a "userinfo@" before the host. The scraped stores are here for their
# links their own patterns leave out (a Beatport track).
OTHER_STORE_DOMAINS = (
    "spotify.com",
    "apple.com",
    "beatport.com",
    "deezer.com",
    "discogs.com",
    "musicbrainz.org",
    "qobuz.com",
    "tidal.com",
)
_STORES = "|".join(map(re.escape, OTHER_STORE_DOMAINS))
_NOT_ANOTHER_STORE = rf"(?!(?i:(?:[^/?#]*@)?(?:[^/@?#]*\.)?(?:{_STORES})\.?(?::\d+)?[/?#]))"


class BandcampBase(BaseScraper):
    store = "Bandcamp"
    proxy_service = "bandcamp"
    is_json_api = False
    search_url = "https://bandcamp.com/search/"
    regex = re.compile(rf"^https?://{_NOT_ANOTHER_STORE}([^/]+)/(album|track)/([^/]+)/?")
    release_format = "https://{rls_url}/{type}/{rls_id}"

    @classmethod
    def format_url(cls, rls_id: Any, rls_name: str | None = None, url: str | None = None) -> str:
        if url:
            return url
        # rls_id is expected to be a tuple of (domain, type, id)
        return cls.release_format.format(rls_url=rls_id[0], type=rls_id[1], rls_id=rls_id[2])

    async def fetch_page(
        self, url: str, params: dict | None = None, headers: dict | None = None, follow_redirects: bool = True
    ) -> BeautifulSoup:
        """BaseScraper.fetch_page, asking once more as a browser for a page that got Bandcamp's check page (#985).

        Raises:
            ScrapeError: If scraping fails, or the check page stays (see bandcamp_challenge.retry_as_browser).
        """
        soup, final = await self._fetch_page_at(url, params, headers, follow_redirects)
        if not bandcamp_challenge.is_challenge(soup):
            return soup
        # The retry asks for the page the check page came from, after any redirect. That URL carries the query asked
        # for, unless a redirect dropped it: only the params it lacks are passed again, so none is doubled.
        missing = {key: value for key, value in (params or {}).items() if key not in final.query}
        # What the line shows is the retry's answer, not the check page's; a page that is not asked for again keeps it.
        if bandcamp_challenge.asks_again(str(final)):
            self.last_answer = None
        return await bandcamp_challenge.retry_as_browser(
            str(final), missing or None, PAGE_TIMEOUT, self.record_text_answer
        )
