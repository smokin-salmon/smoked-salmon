import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from random import choice
from string import Formatter
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

import aiohttp
import msgspec
from bs4 import BeautifulSoup

from salmon import ssrf
from salmon.constants import UAGENTS
from salmon.errors import ScrapeError
from salmon.proxy import session_kwargs

if TYPE_CHECKING:
    from yarl import URL

HEADERS = {"User-Agent": choice(UAGENTS)}
# Seconds a fetch_page request may take in all.
PAGE_TIMEOUT = 7


# The longest page title an error message quotes.
TITLE_CAP = 80
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


class Answer(NamedTuple):
    """What a store answered: its HTTP status, and the page's <title> when it sent an HTML page that has one."""

    status: int
    title: str | None = None


def _tidy_title(title: str | None) -> str | None:
    """A <title> on one line, at most TITLE_CAP characters, without control characters; None if it has no text."""
    printable = "".join(c for c in title or "" if c.isprintable() or c.isspace())
    return " ".join(printable.split())[:TITLE_CAP] or None


class IdentData(msgspec.Struct, frozen=True):
    """Data structure for release identification."""

    artist: str
    album: str
    year: int | str | None
    track_count: int | None
    source: str


class LinkPattern(Protocol):
    """A store's link pattern, as callers use it: a compiled pattern, or one that also reads the host (Bandcamp's)."""

    def match(self, string: str, /) -> re.Match[str] | None: ...

    def search(self, string: str, /) -> re.Match[str] | None: ...


class BaseScraper:
    """Base class for metadata scrapers."""

    url: str = ""
    site_url: str = ""
    regex: LinkPattern
    release_format: str = ""
    get_params: dict[str, Any] | None = None
    is_json_api: bool = True
    # The store's key in [proxy.services], whose proxy its sessions go through. None for no proxy.
    proxy_service: str | None = None
    # Seconds each request made through _session may take in all, unless the caller of _session passes its own.
    timeout: float = 10
    # The store's name in error messages ("Apple Music"), so a multi-store search says which one failed; None: the
    # class's name.
    store: str | None = None
    # The last answer this scraper instance received, status checked or not: what a failed scrape reports. An
    # instance serves one scrape, so it is safe state; None until a store answers, and again as each request is sent
    # (see _session), so a request that gets no answer never reports the one before.
    last_answer: Answer | None = None

    def record_answer(self, status: int, title: str | None = None) -> None:
        """Remember the answer just received (see last_answer)."""
        self.last_answer = Answer(status, _tidy_title(title))

    @asynccontextmanager
    async def _session(self, timeout: float | None = None) -> AsyncIterator[aiohttp.ClientSession]:
        """_class_session for this scraper's own requests: each one it sends first forgets last_answer.

        So a request that fails before any answer (a dropped connection, a timeout) never shows the status of the
        request before it (#980). The requests that do not go through here clear last_answer themselves: Tidal's
        token and Apple Music's bootstrap (classmethods, on _class_session) and Bandcamp's retry as a browser (curl).
        """

        async def forget(*_: object) -> None:
            self.last_answer = None

        trace = aiohttp.TraceConfig()
        trace.on_request_start.append(forget)
        async with self._class_session(timeout, trace_configs=[trace]) as session:
            yield session

    @classmethod
    @asynccontextmanager
    async def _class_session(
        cls, timeout: float | None = None, trace_configs: list[aiohttp.TraceConfig] | None = None
    ) -> AsyncIterator[aiohttp.ClientSession]:
        """An aiohttp session with the store's timeout and proxy; its aiohttp errors and timeouts become ScrapeError.

        It adds no headers, parameters or status checks: each caller keeps its own. A ScrapeError raised inside
        passes through. aiohttp puts the request URL, query included, in some of its error texts, so a message
        names the error type, except a refused internal address, which names the host. A scraper instance uses
        _session; this is for a classmethod, which has no last_answer to forget.

        Args:
            timeout: Seconds for each request in all; ``timeout`` (10) when None.
            trace_configs: aiohttp's request hooks for the session.

        Raises:
            ScrapeError: If a request in the session fails or times out.
        """
        total = cls.timeout if timeout is None else timeout
        name = cls.store or cls.__name__
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=total),
                trace_configs=trace_configs,
                **session_kwargs(cls.proxy_service),
            ) as session:
                yield session
        except ssrf.NonPublicAddressError as e:
            # Names the host it refused, never the URL.
            raise ScrapeError(f"{name}: {e}") from e
        except (TimeoutError, aiohttp.ClientError) as e:
            raise ScrapeError(f"{name}: Request failed ({type(e).__name__}).") from e

    @classmethod
    def format_url(cls, rls_id: Any, rls_name: str | None = None, url: str | None = None) -> str:
        """Format the URL for a scraped release.

        Args:
            rls_id: The release ID.
            rls_name: Optional release name for URL formatting.
            url: Optional pre-formatted URL to return directly.

        Returns:
            The formatted URL string.
        """
        if url:
            return url
        keys = [fn for _, fn, _, _ in Formatter().parse(cls.release_format) if fn]
        if "rls_name" in keys:
            rls_name = rls_name or "a"
            return cls.site_url + cls.release_format.format(rls_id=rls_id, rls_name=cls.url_format_rls_name(rls_name))
        # Handle tuple rls_id (e.g., from Tidal)
        rls_id_str = rls_id[1] if isinstance(rls_id, tuple) else rls_id
        return cls.site_url + cls.release_format.format(rls_id=rls_id_str)

    def record_text_answer(self, status: int, text: str | None) -> None:
        """Remember the answer just received, with the <title> of `text` if it holds one (see last_answer)."""
        match = _TITLE.search(text or "")
        self.record_answer(status, match[1] if match else None)

    async def handle_json_response(self, resp: aiohttp.ClientResponse) -> dict:
        self.record_answer(resp.status)
        if resp.status != 200:
            try:
                error_data = await resp.text()
            except Exception:
                error_data = None
            self.record_text_answer(resp.status, error_data)
            raise ScrapeError(f"{self.store or self.__class__.__name__}: HTTP {resp.status}.", error_data)
        body = await resp.read()
        try:
            return msgspec.json.decode(body)
        except msgspec.DecodeError as e:
            # A check page answered with 200: its title says so.
            self.record_text_answer(resp.status, body.decode("utf-8", errors="ignore"))
            raise ScrapeError(f"{self.store or self.__class__.__name__}: Did not receive JSON from API.") from e

    async def get_json(self, url: str, params: dict | None = None, headers: dict | None = None) -> dict:
        """Make async GET request to JSON API.

        Args:
            url: Full URL or a path that will be appended to ``self.url``.
                 If the value starts with ``http://`` or ``https://`` it is
                 used as-is; otherwise ``self.url`` is prepended.
            params: Optional query parameters.
            headers: Optional HTTP headers.

        Returns:
            The JSON response as a dict.

        Raises:
            ScrapeError: If request fails or response is not JSON.
        """
        params = {**(params or {}), **(self.get_params or {})}
        params = {k: v for k, v in params.items() if v is not None}  # remove None values before serializing
        headers = {**(headers or {}), **HEADERS}
        full_url = url if url.startswith(("http://", "https://")) else self.url + url
        async with self._session() as session, session.get(full_url, params=params, headers=headers) as resp:
            return await self.handle_json_response(resp)

    async def fetch_page(
        self, url: str, params: dict | None = None, headers: dict | None = None, follow_redirects: bool = True
    ) -> BeautifulSoup:
        """Scrape webpage and return BeautifulSoup object.

        Args:
            url: The URL to scrape.
            params: Optional query parameters.
            headers: Optional HTTP headers.
            follow_redirects: Whether to follow redirects. Defaults to True.

        Returns:
            BeautifulSoup object of the scraped page.

        Raises:
            ScrapeError: If scraping fails.
        """
        soup, _ = await self._fetch_page_at(url, params, headers, follow_redirects)
        return soup

    async def _fetch_page_at(
        self, url: str, params: dict | None = None, headers: dict | None = None, follow_redirects: bool = True
    ) -> "tuple[BeautifulSoup, URL]":
        """fetch_page, also returning the URL the page came from: after any redirect, with its query."""
        params = params or {}
        async with (
            self._session(timeout=PAGE_TIMEOUT) as session,
            session.get(url, params=params, headers=headers or HEADERS, allow_redirects=follow_redirects) as r,
        ):
            self.record_answer(r.status)
            data = await r.read()
            soup = BeautifulSoup(data, "lxml")
            self.record_answer(r.status, soup.title.get_text() if soup.title else None)
            if r.status != 200:
                raise ScrapeError(f"{self.store or self.__class__.__name__}: HTTP {r.status}.")
            return soup, r.url

    async def fetch_data(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        follow_redirects: bool = True,
        rls_id: Any = None,
    ) -> dict[str, Any]:
        """Fetch release data from a source.

        Subclasses that use JSON APIs should override this method to return
        parsed release data.  The default implementation raises
        ``NotImplementedError``.

        Args:
            :param url: The release URL.
            :param params: Optional query parameters.
            :param headers: Optional HTTP headers.
            :param follow_redirects: Whether to follow redirects.
            :param rls_id: The Release ID.

        Returns:
            Release data dict.

        Raises:
            NotImplementedError: Always, unless overridden.
        """
        raise NotImplementedError

    @staticmethod
    def url_format_rls_name(rls_name: str) -> str:
        """Format release name for URL.

        Args:
            rls_name: The release name.

        Returns:
            URL-formatted release name.
        """
        url = re.sub(r"[^\-a-z\d]", "", rls_name.lower().replace(" ", "-"))
        return re.sub("-+", "-", url)
