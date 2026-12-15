import re
from typing import Any

from bs4 import BeautifulSoup

from salmon.sources import bandcamp_challenge
from salmon.sources.base import PAGE_TIMEOUT, BaseScraper
from salmon.sources.hosts import link_host, on_domain
from salmon.sources.link_only import LINK_ONLY_SOURCES

# Other stores, whose links can have the form of Bandcamp's ("https://open.spotify.com/album/..."): Bandcamp's
# pattern takes any host, for artists' own domains, but not one on these, as link_host reads a link's host.
OTHER_STORE_DOMAINS = (
    *LINK_ONLY_SOURCES.values(),
    # The scraped stores, for their links their own patterns leave out (a Beatport track).
    on_domain(r"apple\.com"),
    on_domain(r"beatport\.com"),
    on_domain(r"deezer\.com"),
    on_domain(r"discogs\.com"),
    on_domain(r"musicbrainz\.org"),
    on_domain(r"qobuz\.com"),
    on_domain(r"(?:tidal|wimpmusic)\.com"),
    # Stores salmon neither reads nor names a link by.
    on_domain(r"napster\.com"),
    on_domain(r"music\.yandex\.(?:ru|com|by|kz|uz)"),
)


class _BandcampLink:
    """Bandcamp's link pattern: re.Pattern's match and search, on any host but another store's.

    Which host a link goes to takes urlsplit and IDNA, which a regex cannot apply (#1260).
    """

    _form = re.compile(r"^https?://([^/]+)/(album|track)/([^/]+)/?")

    def match(self, string: str) -> re.Match[str] | None:
        return _on_bandcamps_host(self._form.match(string), string)

    def search(self, string: str) -> re.Match[str] | None:
        # The form starts at "^": what it finds is the link from its start, whose host link_host reads.
        return _on_bandcamps_host(self._form.search(string), string)


def _on_bandcamps_host(match: re.Match[str] | None, url: str) -> re.Match[str] | None:
    """The match, unless its link goes to another store's host (OTHER_STORE_DOMAINS) or to one no one can reach."""
    host = link_host(url)
    if match is None or host is None or any(domain.fullmatch(host) for domain in OTHER_STORE_DOMAINS):
        return None
    return match


class BandcampBase(BaseScraper):
    store = "Bandcamp"
    proxy_service = "bandcamp"
    is_json_api = False
    search_url = "https://bandcamp.com/search/"
    regex = _BandcampLink()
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
