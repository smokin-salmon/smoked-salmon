"""A real RED or OPS client of a local fake tracker, with or without a session cookie (#692)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aiohttp import web
from aiolimiter import AsyncLimiter

import salmon.trackers
from salmon.trackers.base import BaseGazelleApi

EDIT_PAGE = (
    '<form name="torrent" method="post"><input type="hidden" name="action" value="takeedit" />'
    '<input type="hidden" name="auth" value="auth" /><input type="hidden" name="torrentid" value="1" />'
    '<textarea name="release_desc">Old description</textarea></form>'
)


class SiteTracker:
    """A local tracker's site pages and API, recording each request's method, path and whether it had a cookie."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    async def _handle(self, request: web.Request) -> web.Response:
        await request.read()
        self.sent.append((request.method, request.path, "Cookie" in request.headers))
        if request.path == "/ajax.php":
            return web.json_response({"status": "success", "response": {"authkey": "auth", "passkey": "pass", "id": 7}})
        if request.path == "/reportsv2.php":
            raise web.HTTPFound("/torrents.php?torrentid=1")
        return web.Response(text=EDIT_PAGE, content_type="text/html")

    @asynccontextmanager
    async def client(self, code: str, cookie: str) -> AsyncIterator[BaseGazelleApi]:
        """A client of ``code`` with this session cookie ("" for none) and an API key, of this tracker."""
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        api = salmon.trackers.get_class(code)()
        api.cookie, api.api_key = cookie, "an-api-key"
        api.base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        api._rate_limiter = AsyncLimiter(1000, 1)
        try:
            yield api
        finally:
            await api.close()
            await runner.cleanup()
