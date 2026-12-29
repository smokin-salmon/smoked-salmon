import asyncio
import math
import re
import socket
import ssl
import sys
import threading
import time
from collections.abc import AsyncIterator, Collection, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from http import HTTPStatus
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import aiohttp
import asyncclick as click
import msgspec
from aiohttp import FormData
from aiohttp.abc import AbstractStreamWriter
from aiohttp.http import StreamWriter
from bs4 import BeautifulSoup, Tag
from humanfriendly import format_size
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential, wait_random
from torf import TorfError, Torrent

from salmon import cfg, dryrun, proxy
from salmon.common import UploadFiles
from salmon.common.redaction import redact_tracker_headers, redact_tracker_text
from salmon.common.strings import numeric_id
from salmon.common.urls import parse_retry_after
from salmon.constants import RELEASE_TYPES
from salmon.errors import (
    LoginError,
    RateLimitedError,
    RequestError,
    RequestFailedError,
    TLSCertificateError,
    UnknownOutcomeError,
)
from salmon.trackers import account as accounts
from salmon.trackers.account import POOL_CONNECTIONS, TrackerAccount, account_for
from salmon.trackers.rip_log_bounds import RipLogBounds


@dataclass(frozen=True, slots=True)
class TagRules:
    """Per-tracker upload rules a release folder is checked against."""

    max_path_length: int = 180
    # What the tracker does with a 16-bit file above 48 kHz: "trumpable", "refused", or "" when not known.
    sixteen_bit_above_48khz: Literal["", "trumpable", "refused"] = ""
    # Whether the tracker takes DSD (.dsf, .dff) as it is, as the format DSD: None when not known, and then refused.
    takes_dsd: bool | None = None
    # Whether the tracker takes a conversion whose files differ in bit depth or sample rate, as a WEB release
    # delivered so gives (#1282): None when not known, and then none is offered.
    hybrid_conversions: bool | None = None
    # Whether an edition holds a 24-bit FLAC at 176.4 or 192 kHz beside one at up to 96 kHz (uploader.rate_places,
    # #1300). False, also when not known: any 24-bit FLAC counts as the same format.
    splits_24bit_by_rate: bool = False
    # What the tracker makes of a FLAC conversion of the uploader's own vinyl or cassette rip whose lineage is not in
    # the description (uploader.lineage, #1300): "discouraged", "refused", or "" when not known.
    own_rip_without_lineage: Literal["", "discouraged", "refused"] = ""
    # Whether an upload may take the place of a torrent flagged trumpable, without its fault, once that torrent is
    # reported (uploader.replacing, #1299). False, also when not known: a held format is a duplicate, flagged or not.
    replaces_trumpable: bool = False


def tag_rules(site: Any) -> TagRules:
    """The tracker's rules: those of a stand-in site that has none are the defaults."""
    return getattr(site, "TAG_RULES", TagRules())


# What _request prints goes here instead while hold_request_messages() is active: a request
# sent in the background must not print over a prompt the user is answering meanwhile.
_held_request_messages: ContextVar[list[tuple[str, dict[str, Any]]] | None] = ContextVar(
    "held_request_messages", default=None
)


# Whether requests sent from this context print their dumps, as `tracker.debug_connection` makes every request do.
# A run's own setting, so that one run (salmon checkconf) can show them without changing the config, which a
# server would share with every job.
_request_dumps: ContextVar[bool] = ContextVar("request_dumps", default=False)


@contextmanager
def request_dumps() -> Iterator[None]:
    """Print the dump of every request sent from this context, and of the tasks it starts, in the block."""
    token = _request_dumps.set(True)
    try:
        yield
    finally:
        _request_dumps.reset(token)


def _dumping() -> bool:
    return cfg.tracker.debug_connection or _request_dumps.get()


def _secho(message: str, **styles: Any) -> None:
    """Print a message about a request, or hold it back while hold_request_messages() is active."""
    held = _held_request_messages.get()
    if held is None:
        click.secho(message, **styles)
    else:
        held.append((message, styles))


@contextmanager
def hold_request_messages() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Hold back what requests sent from this context print, for the caller to show later.

    The context is the running task's, and the tasks it starts inherit it: requests other tasks
    send meanwhile still print as usual.

    Yields:
        The held messages, as (message, click.secho keyword arguments) pairs.
    """
    held: list[tuple[str, dict[str, Any]]] = []
    token = _held_request_messages.set(held)
    try:
        yield held
    finally:
        _held_request_messages.reset(token)


def _normalize_session_cookie(cookie: str) -> str:
    """Percent-encode a session cookie the way browsers send it.

    Some cookie editors show the session in decoded form (`abc/def+ghi:jkl==`). aiohttp
    quotes a value containing `/ + : =`, and PHP url-decodes cookies, so Gazelle would
    read the quotes and a space for every `+` and reject the session. An already
    encoded value is unchanged.

    Args:
        cookie: Session cookie value from config, decoded or encoded.

    Returns:
        The percent-encoded cookie value.
    """
    return quote(unquote(cookie.strip()), safe="")


def session_cookie_forms(cookie: str) -> list[str]:
    """A session cookie as configured, decoded and as sent: what a tracker's answer may repeat."""
    cookie = cookie.strip()
    return [cookie, unquote(cookie), _normalize_session_cookie(cookie)]


# The authkeys, passkeys and image host keys trackers have sent this process: salmon web masks them in all
# it sends out.
_learned_secrets: set[str] = set()
_learned_secrets_lock = threading.Lock()


def learned_secrets() -> list[str]:
    """The authkeys, passkeys and image host keys of the tracker accounts this process has used."""
    with _learned_secrets_lock:
        return list(_learned_secrets)


def _form_parts(files: UploadFiles, data: dict[str, Any]) -> list[tuple[str, Any, str | None]]:
    """Give the parts of an upload form, in the order they are sent.

    aiohttp FormData only accepts str/bytes/IO types, so True is sent as "on" and an int as
    its digits. False and None are not sent. A list sends one part per item.

    Args:
        files: The UploadFiles object containing file uploads.
        data: Dictionary of field names and values to add.

    Returns:
        (name, value, file name) for each part; the file name is None for a part that is not a file.
    """
    parts: list[tuple[str, Any, str | None]] = [("file_input", files.torrent_data, "meowmeow.torrent")]
    parts += [("logfiles[]", log_data, log_name) for log_name, log_data in files.log_files]
    for key, value in data.items():
        for item in value if isinstance(value, list) else [value]:
            if item is True:
                parts.append((key, "on", None))
            elif item is False or item is None:
                continue
            elif isinstance(item, int):
                parts.append((key, str(item), None))
            else:
                parts.append((key, item, None))
    return parts


def _compose_form_data(files: UploadFiles, data: dict[str, Any]) -> FormData:
    """Compose FormData by converting UploadFiles and adding data fields: see _form_parts.

    Args:
        files: The UploadFiles object containing file uploads.
        data: Dictionary of field names and values to add.

    Returns:
        A new FormData object with all files and fields added.
    """
    form = FormData()
    for name, value, filename in _form_parts(files, data):
        if filename is None:
            form.add_field(name, value)
        else:
            form.add_field(name, value, filename=filename, content_type="application/octet-stream")
    return form


# Inputs a browser does not submit as text: a file input sends a file, and a button only
# its own name, when it is the one clicked.
_UNSUBMITTED_INPUT_TYPES = frozenset({"file", "submit", "button", "reset", "image"})


def _submitted_fields(form: Tag) -> list[tuple[str, str]]:
    """Get the fields a browser submits for a form as the page shows it, in page order.

    An unchecked checkbox or radio is not sent, a checked one without a value sends "on".
    A select sends its selected option, or its first one when none is, and an option
    without a value sends its text. Entities are decoded once, as the tracker expects the
    text itself. Disabled fields are sent too: RED's edit form enables them all before it
    submits, and a field sent with the value it shows is left as it is.

    Args:
        form: The form element.

    Returns:
        The (name, value) pairs, in page order.
    """
    fields: list[tuple[str, str]] = []
    for control in form.find_all(["input", "select", "textarea"]):
        if not isinstance(control, Tag) or not control.get("name"):
            continue
        name = str(control["name"])
        if control.name == "input":
            input_type = str(control.get("type", "text")).lower()
            if input_type in _UNSUBMITTED_INPUT_TYPES:
                continue
            if input_type not in ("checkbox", "radio"):
                fields.append((name, str(control.get("value", ""))))
            elif control.has_attr("checked"):
                fields.append((name, str(control.get("value", "on"))))
        elif control.name == "select":
            options = [option for option in control.find_all("option") if isinstance(option, Tag)]
            selected = [option for option in options if option.has_attr("selected")]
            if not control.has_attr("multiple"):
                # The last selected option wins; with none, the first one not disabled.
                selected = selected[-1:] or [option for option in options if not option.has_attr("disabled")][:1]
            for option in selected:
                value = option.get("value")
                fields.append((name, " ".join(option.get_text().split()) if value is None else str(value)))
        else:
            # A newline right after the opening tag is not part of the text.
            fields.append((name, control.get_text().removeprefix("\n")))
    return fields


def _torrent_edit_fields(page: str, torrent_id: int) -> list[tuple[str, str]]:
    """Read a torrent's edit form, as a browser would submit it.

    The page also holds forms that move the torrent to another group. The edit form is
    the one named "torrent" that posts action=takeedit, and it must be the only one.

    Args:
        page: The HTML of torrents.php?action=edit.
        torrent_id: The torrent the form must edit.

    Returns:
        The form's (name, value) pairs, in page order.

    Raises:
        RequestError: If the page does not hold exactly one edit form for this torrent,
            with a description and an auth field (a login or an error page, say).
    """
    soup = BeautifulSoup(page, "lxml")
    forms = [
        form
        for form in soup.find_all("form", attrs={"name": "torrent"})
        if isinstance(form, Tag) and form.find("input", attrs={"type": "hidden", "name": "action", "value": "takeedit"})
    ]
    if len(forms) != 1:
        raise RequestError(f"expected one edit form on the page, found {len(forms)}")
    fields = _submitted_fields(forms[0])
    descriptions = [name for name, _ in fields].count("release_desc")
    if descriptions != 1:
        raise RequestError(f"expected one description field in the edit form, found {descriptions}")
    if ("torrentid", str(torrent_id)) not in fields:
        raise RequestError(f"the edit form is not for torrent {torrent_id}")
    if not dict(fields).get("auth"):
        raise RequestError("the edit form has no auth field")
    return fields


# Gazelle's own redirects take up to two hops: torrents.php?torrentid= to its group and
# an upload POST to the group it created take one, and an upload that fills a request
# takes two (upload.php to requests.php?action=takefill to requests.php?action=view).
# The third is a margin: running out after a POST leaves its outcome unknown, so an
# upload that went through is only found by looking it up.
_MAX_REDIRECTS = 3
_REDIRECT_STATUSES = frozenset(
    {
        HTTPStatus.MOVED_PERMANENTLY,
        HTTPStatus.FOUND,
        HTTPStatus.SEE_OTHER,
        HTTPStatus.TEMPORARY_REDIRECT,
        HTTPStatus.PERMANENT_REDIRECT,
    }
)


# A connection that was never made carried nothing to the tracker.
_NOT_SENT_ERRORS = (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)


# The server errors an idempotent request is sent again on: the tracker, or a gateway in front
# of it, may answer the next attempt.
_TRANSIENT_5XX = frozenset(
    {
        HTTPStatus.INTERNAL_SERVER_ERROR,
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
        HTTPStatus.GATEWAY_TIMEOUT,
    }
)

# How long to wait, in seconds, before sending again a request the tracker rate limited (a 429, or
# an error naming its rate limit): what its Retry-After asks for, rounded up to whole seconds, or
# the default when it names no valid wait. Never less than 2 s, the average spacing of 5 requests in
# 10 s, so a Retry-After of 0 does not send the retries in a burst. The waits of one
# request add up to the maximum at most, however many times it is retried: a tracker asking for
# more is not waited for, and the request fails with RateLimitedError instead.
_RATE_LIMIT_WAIT = 20
_MIN_RATE_LIMIT_WAIT = 2
_MAX_RATE_LIMIT_WAITS = 60

# How long to wait, in seconds, before looking up an upload whose answer was lost, and before
# looking it up a second and last time if the tracker does not have it yet. When the upload timed
# out (30 s without an answer), the tracker is likely still handling it, and the torrent only
# shows up once it is done. The first wait lets an upload that was nearly done land, and costs
# little when the answer was lost after the tracker was done. The second covers a slow tracker,
# up to about 70 s after the upload was sent. The user waits 40 s at most, on top of the timeout
# they already sat through.
_LOST_UPLOAD_FIRST_WAIT = 10
_LOST_UPLOAD_SECOND_WAIT = 30

# A request body goes out in slices this big, each within the request's timeout. Once more than
# 64 KiB wait to go out, aiohttp holds the next slice until the connection takes most of them, so
# a slice times out only when the connection took next to nothing for that long.
_SEND_SLICE = 64 * 1024

# How much of a body not sent yet the kernel may hold (TCP_NOTSENT_LOWAT), and the option's number
# where the platform has it: Python's socket module does not always export it.
_UNSENT_LIMIT = 128 * 1024
_TCP_NOTSENT_LOWAT = {"linux": 25, "darwin": 0x201}.get(sys.platform)

# The most a binary answer (an image on the tracker's own host) may hold. Reading stops there.
_MAX_BINARY_BODY = 25 * 1024 * 1024
_BINARY_READ_CHUNK = 64 * 1024

# The most of a tracker's answer an error message shows, in characters.
_MAX_EXCERPT = 500

# How long before they expire an image host's credentials are got again, in seconds: longer than fetching a
# release's images takes.
_IMAGE_AUTH_MARGIN = 60
# The ajax.php action giving them.
_IMAGE_AUTH_ACTION = "imgauth"
# A signed image URL's query values: its expiry and user id are numbers that masking by value would miss.
# A page may write the "&" between them as &amp; or as a numeric entity, &#38; or &#x26;.
_SIGNED_IMAGE_QUERY = re.compile(r"((?:[?&]|&amp;|&#0*38;|&#x0*26;)(?:h|e|u)=)[^&#\s\"'<>\[\]]*", re.IGNORECASE)

# A new upload reaches the group search within minutes: the site log is read only until its rows span
# LOG_WINDOW, and never past LOG_MAX_PAGES pages.
LOG_WINDOW = timedelta(minutes=5)
LOG_MAX_PAGES = 3
# How a site log row's time is written, in the title of its span with class "time". strptime alone would read
# "22:5" as 22:05: the title must have every digit.
_LOG_TIME_FORMAT = "%Y-%m-%d %H:%M"
_LOG_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}")


def _keep_little_unsent(writer: AbstractStreamWriter) -> None:
    """Let the kernel hold only a little of the body that is not sent yet.

    sock_read starts once the last of the body is handed to the kernel, whose send buffer grows to
    megabytes. On a slow uplink, sending what it still holds could take longer than the timeout,
    while the tracker can only answer once it has it all. What is in flight is not limited, so a
    fast link keeps its speed. Where the option is missing (Windows), the kernel keeps its buffer.
    """
    transport = writer.transport if isinstance(writer, StreamWriter) else None
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is not None and _TCP_NOTSENT_LOWAT is not None:
        with suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, _TCP_NOTSENT_LOWAT, _UNSENT_LIMIT)


class _StallBoundBody(aiohttp.payload.Payload):
    """A request body sent in slices, failing once one does not go out within `stall_secs`.

    aiohttp bounds no part of sending a body: sock_read only starts once all of it is sent. A
    tracker that stops reading would hold the request for good, and with it every later request
    to the tracker that is not idempotent, as those go one at a time. A slow but moving upload
    goes through, however long it takes.

    The kernel is also kept from holding much of the body not sent yet (_keep_little_unsent), so
    sock_read starts once little of it is left to send.
    """

    _value: bytes
    _autoclose = True

    def __init__(self, value: bytes, content_type: str, stall_secs: int) -> None:
        super().__init__(value, content_type=content_type)
        self._size = len(value)
        self._stall_secs = stall_secs

    def decode(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._value.decode(encoding, errors)

    async def write(self, writer: AbstractStreamWriter) -> None:
        await self.write_with_length(writer, None)

    async def write_with_length(self, writer: AbstractStreamWriter, content_length: int | None) -> None:
        _keep_little_unsent(writer)
        body = memoryview(self._value)[:content_length]
        for start in range(0, len(body), _SEND_SLICE):
            try:
                async with asyncio.timeout(self._stall_secs):
                    await writer.write(body[start : start + _SEND_SLICE])
            except TimeoutError:
                raise TimeoutError(f"sending the request stalled for {self._stall_secs} s") from None


async def _stall_bound_body(data: Any, stall_secs: int) -> _StallBoundBody:
    """Turn request data into a body sent within a stall bound, as aiohttp would turn it into a payload."""
    if isinstance(data, FormData):
        data = data()
    try:
        body = aiohttp.payload.get_payload(data)
    except aiohttp.payload.LookupError:
        # A dict or a list of fields, sent as a form.
        body = FormData(data)()
    return _StallBoundBody(await body.as_bytes(), body.content_type, stall_secs)


class RetryableError(RequestError):
    """A failed request that may be sent again. Raised as is once the retries run out."""

    pass


def _failed_certificate_check(err: BaseException) -> ssl.SSLCertVerificationError | None:
    """The certificate verification failure behind `err`, if it is one.

    aiohttp raises it as a ClientConnectorCertificateError wrapping the ssl error, as does the proxy
    connector; anything else that failed on it has it as its cause.
    """
    cause: BaseException | None = err
    while cause is not None:
        if isinstance(cause, aiohttp.ClientConnectorCertificateError) and isinstance(
            cause.certificate_error, ssl.SSLCertVerificationError
        ):
            return cause.certificate_error
        # Also aiohttp's wrapper, which is one too, should it wrap anything else.
        if isinstance(cause, ssl.SSLCertVerificationError):
            return cause
        cause = cause.__cause__
    return None


def _rate_limit_wait(retry_after: str | None) -> int:
    """How long to wait, in whole seconds, before sending a rate limited request again.

    Args:
        retry_after: The Retry-After header of the tracker's answer, if any.
    """
    wait = parse_retry_after(retry_after)
    if wait is None:
        return _RATE_LIMIT_WAIT
    return max(math.ceil(wait), _MIN_RATE_LIMIT_WAIT)


def _query_id(query: dict[str, list[str]], name: str) -> int | None:
    """Get an ID from a parsed URL query: None unless the parameter is there and holds a number above 0."""
    value = query.get(name, [""])[0]
    if not (value.isascii() and value.isdecimal()):
        return None
    # No torrent, group or request has the ID 0.
    return int(value) or None


def _cut(text: str) -> str:
    """Cut text to _MAX_EXCERPT characters: a tracker's answer may be a whole page."""
    return text if len(text) <= _MAX_EXCERPT else text[:_MAX_EXCERPT] + " [...]"


class HttpResponse(msgspec.Struct, frozen=True):
    """HTTP response data extracted from aiohttp.ClientResponse."""

    text: str
    url: str
    status: int
    # The body as bytes, for a request made with binary=True (its text is then empty).
    content: bytes = b""


class BaseGazelleApi:
    """Base API client for Gazelle-based trackers."""

    TAG_RULES: TagRules = TagRules()
    # Its upload form has Unknown Initial Year and Unknown Edition Year, for a release that prints no year.
    TAKES_UNKNOWN_YEARS: bool = False
    # Its bounds for reporting a CD rip as the same mastering, from both logs: None compares no logs (#1228).
    RIP_LOG_BOUNDS: RipLogBounds | None = None

    # Subclasses must set these attributes before calling __init__
    cookie: str
    base_url: str
    tracker_url: str
    site_code: str
    site_string: str
    api_key: str = ""  # Optional, only for API key upload

    # Artist roles (from ARTIST_IMPORTANCES) that this tracker's upload form does not offer.
    # Uploads drop artists with these roles rather than send an unrecognised importance value.
    unsupported_artist_roles: frozenset[str] = frozenset()

    # The rate limiter requests go through: None for the tracker account's, shared by every client of the
    # tracker. Tests replace it with one that does not make them wait.
    _rate_limiter: AbstractAsyncContextManager[Any] | None = None

    # Whether this tracker's own image host serves an image only on a URL signed with the credentials its
    # ajax.php?action=imgauth gives (image_auth). False when its images need no more than its pages.
    SIGNED_IMAGES: bool = False

    def __init__(self) -> None:
        """Initialize the API client. Subclasses should call this after setting cookie/base_url."""
        self.headers = {
            "Connection": "keep-alive",
            "Cache-Control": "max-age=0",
            "User-Agent": cfg.upload.user_agent,
        }
        if not hasattr(self, "dot_torrents_dir"):
            self.dot_torrents_dir = cfg.directory.dottorrents_dir

        self.release_types = RELEASE_TYPES
        self.account_id: int | None = None
        self.authkey: str | None = None
        self.passkey: str | None = None
        self._authenticated = False
        # The authentication in progress, shared by the requests waiting for it, and how many they are.
        self._authentication: asyncio.Task[None] | None = None
        self._authentication_waiters = 0
        # The tracker account's pool while this client uses it, and that account.
        self._session: aiohttp.ClientSession | None = None
        self._account_used: TrackerAccount | None = None
        # The image host's credentials image_auth() got, as query parameters, until they expire.
        self._image_auth: dict[str, str] = {}

    def _get_cookies(self) -> dict[str, str]:
        """Get cookies dict for requests."""
        return {"session": _normalize_session_cookie(self.cookie)}

    def _new_session(self, connections: int) -> aiohttp.ClientSession:
        """Make an HTTP session with a pool of at most `connections` connections, through the tracker's proxy if any."""
        # DummyCookieJar keeps nothing between requests, so an api-key request
        # still goes out without a session cookie.
        return aiohttp.ClientSession(
            connector=proxy.connector(self.site_code.lower(), fixed_hosts=True, limit=connections),
            cookie_jar=aiohttp.DummyCookieJar(),
        )

    def _account(self) -> TrackerAccount:
        """This tracker's account on the running event loop: its rate limit, pool and lock."""
        return account_for(self.site_code)

    def _limiter(self) -> AbstractAsyncContextManager[Any]:
        """The rate limiter every request and redirect hop of this client goes through."""
        return self._rate_limiter if self._rate_limiter is not None else self._account().limiter

    @asynccontextmanager
    async def _turn(self, idempotent: bool) -> AsyncIterator[None]:
        """Wait for a request's turn in the rate limit; it goes out right after.

        From then on a request that is not idempotent may reach the tracker, so cancelling the salmon web
        job that sent it waits for the answer instead of stopping it.
        """
        async with self._limiter():
            if not idempotent:
                accounts.commit()
            yield

    def _http_session(self) -> aiohttp.ClientSession:
        """Get the kept-alive pool of this tracker account, shared by all its clients."""
        account = self._account()
        if account.pool is None or account.pool.closed:
            # A small, reused pool, so gathered calls cannot burst one TLS handshake
            # per request from one IP and read as scanner traffic to tracker edges.
            # Two connections keep short batches from queueing behind a single one;
            # long batches are paced by the rate limiter anyway.
            # Per event loop, as a ClientSession binds to the running loop.
            account.pool = self._new_session(connections=POOL_CONNECTIONS)
        if self._account_used is not account:
            if self._account_used is not None:
                # Another loop's: that loop is done with it, or closes it with its own clients.
                self._account_used.clients.discard(self)
            self._account_used = account
        if self not in account.clients:
            account.clients.add(self)
            # salmon web closes the pools of its request loop when it stops: the command running there
            # outlives every client its jobs make.
            if not accounts.on_request_loop():
                with suppress(RuntimeError):
                    click.get_current_context().call_on_close(self.close)
        self._session = account.pool
        return account.pool

    async def close(self) -> None:
        """Stop using the tracker account's pool, and close it unless another client still uses it.

        On salmon web's request loop the pool stays open for the next job, whichever job closes its client
        last: the loop closes it when salmon web stops.
        """
        if accounts.handing_over():
            # The pool belongs to salmon web's request loop: left there, and never only part way.
            return await accounts.run_on_request_loop(self.close, cancellable=False)
        account, self._account_used, self._session = self._account_used, None, None
        if account is None:
            return
        account.clients.discard(self)
        if not account.clients and account.pool is not None and not accounts.on_request_loop():
            pool, account.pool = account.pool, None
            await pool.close()

    @asynccontextmanager
    async def _session_for(self, idempotent: bool) -> AsyncIterator[aiohttp.ClientSession]:
        """Get the HTTP session to send a request and its redirect hops through.

        A pooled connection may be one the tracker is closing as idle, and a request that fails
        on it cannot be told from one the tracker acted on. A request that is not idempotent
        goes out on a new connection instead, in a session of its own, closed once the request
        is done. Closing the shared pool for it would cut off the other requests in flight on
        it (#472). Such requests go one at a time per tracker account: gathered, each would open
        its new connection at once, the burst of handshakes the pool's cap is there to prevent.

        A pooled request holds one of the pool's connections while it is sent, taken before it
        enters the rate limiter.

        Args:
            idempotent: Whether the request is idempotent.

        Yields:
            The shared session, or a session of the request's own.
        """
        account = self._account()
        if idempotent:
            async with account.pool_slots:
                yield self._http_session()
        else:
            async with account.non_idempotent_lock, self._new_session(connections=1) as session:
                yield session

    def login_page_message(self) -> str:
        """What salmon says when the tracker sends a request to its login page: under salmon web, where to fix it."""
        message = (
            f"{self.site_string} sent this request to its login page: your session cookie is missing or expired. "
            f"Check tracker.{self.site_code.lower()}.session in your config"
        )
        if accounts.web_running():
            return f"{message}, or paste a new one on salmon web's Settings page."
        return f"{message}."

    @property
    def has_session_cookie(self) -> bool:
        """Whether a session cookie is configured. Site pages outside the API need one."""
        return bool(self.cookie.strip())

    def _secrets(self) -> list[str | None]:
        """This tracker's secrets, as what it sends back may repeat them.

        The session cookie as configured, decoded and as sent, the api key, the authkey and
        passkey once authenticated, and the image host's key once got.
        """
        return [
            *session_cookie_forms(self.cookie),
            self.api_key,
            self.authkey,
            self.passkey,
            self._image_auth.get("h"),
        ]

    def _redact(self, text: str) -> str:
        """Mask this tracker's secrets in text about to be printed or raised."""
        text = redact_tracker_text(text, self._secrets())
        # Its answers carry image URLs signed for this account, also before image_auth() has learned the key.
        return _SIGNED_IMAGE_QUERY.sub(r"\1[REDACTED]", text) if self.SIGNED_IMAGES else text

    def _excerpt(self, text: str) -> str:
        """Redact text, then cut it to _MAX_EXCERPT characters: a tracker's answer may be a whole page."""
        return _cut(self._redact(text))

    async def _read_capped(self, resp: aiohttp.ClientResponse) -> bytes:
        """Read an answer's body as bytes, as it comes, and stop once it holds more than _MAX_BINARY_BODY.

        Raises:
            RequestFailedError: If the body is larger: the tracker would send the same answer again.
        """
        too_large = RequestFailedError(
            f"{self.site_string} sent more than {_MAX_BINARY_BODY // (1024 * 1024)} MiB: not reading the rest"
        )
        if resp.content_length is not None and resp.content_length > _MAX_BINARY_BODY:
            raise too_large
        body = bytearray()
        async for chunk in resp.content.iter_chunked(_BINARY_READ_CHUNK):
            body += chunk
            if len(body) > _MAX_BINARY_BODY:
                raise too_large
        return bytes(body)

    @property
    def announce(self) -> str:
        """Get the announce URL."""
        return f"{self.tracker_url}/{self.passkey}/announce"

    def request_url(self, id: int) -> str:
        """Get URL for a request page.

        Args:
            id: The request ID.

        Returns:
            The request URL.
        """
        return f"{self.base_url}/requests.php?action=view&id={id}"

    async def authenticate(self) -> None:
        """Authenticate with the tracker API and get authkey/passkey."""
        acctinfo = await self.api_call("index")
        self.account_id = numeric_id(acctinfo.get("id"))
        self.authkey = acctinfo["authkey"]
        self.passkey = acctinfo["passkey"]
        with _learned_secrets_lock:
            _learned_secrets.update(key for key in (self.authkey, self.passkey) if key)
        self._authenticated = True

    async def image_auth(self) -> dict[str, str]:
        """The credentials this tracker's own image host takes, as the query parameters of an image URL.

        One ajax.php?action=imgauth call, with the API key when one is set: no session cookie needed. Kept until a
        minute before they expire, so a run fetching images for several releases calls it once; not sent again but
        as _send retries a GET. No request when SIGNED_IMAGES is False.

        Returns:
            h (the key), e (its expiry) and u (the user id): {} when the image host needs none.

        Raises:
            RequestError: If the call fails, or its answer does not give them all.
        """
        if not self.SIGNED_IMAGES:
            return {}
        if self._image_auth and int(self._image_auth["e"]) - _IMAGE_AUTH_MARGIN > time.time():
            return self._image_auth
        answer = await self._request(
            "GET",
            f"{self.base_url}/ajax.php",
            params={"action": _IMAGE_AUTH_ACTION},
            timeout_secs=10,
            prefer_api_key=True,
            needs_authkey=False,
        )
        try:
            decoded = msgspec.json.decode(answer.text)
            if decoded.get("status") != "success":
                raise RequestFailedError(f"{self.site_string} refused its image host's credentials")
            given = decoded["response"]
            auth = {"h": str(given["h"]), "e": str(int(given["e"])), "u": str(int(given["u"]))}
        except (msgspec.DecodeError, KeyError, TypeError, ValueError, AttributeError) as error:
            raise RequestFailedError(
                f"{self.site_string} gave no usable credentials for its image host: it may have changed how it "
                "serves its images"
            ) from error
        if len(auth["h"]) < 8:
            # Masked by value wherever salmon prints: a shorter one would cut itself out of ordinary text.
            raise RequestFailedError(f"{self.site_string} gave no usable key for its image host")
        # The key is the credential, masked wherever salmon prints. A user id and an expiry are numbers, which
        # masking would cut out of every other number: they are never printed either.
        self._image_auth = auth
        with _learned_secrets_lock:
            _learned_secrets.add(auth["h"])
        return auth

    async def ensure_authenticated(self) -> None:
        """Ensure we are authenticated before making requests.

        Requests that go out together on a fresh client share one authentication attempt,
        so one index call, instead of each sending its own (#468). If it fails, each of them
        gets its error; none tries again for itself. A call made once it is over tries again.
        The attempt runs on its own, so cancelling one request leaves it to the others, and
        is cancelled only when no request waits for it any more.
        """
        if self._authenticated:
            return
        if accounts.handing_over():
            # The attempt in progress is a task of salmon web's request loop.
            return await accounts.run_on_request_loop(self.ensure_authenticated)
        if self._authentication is None or self._authentication.done():
            self._authentication = asyncio.create_task(self.authenticate())
        attempt = self._authentication
        self._authentication_waiters += 1
        try:
            await asyncio.shield(attempt)
        finally:
            self._authentication_waiters -= 1
            if not self._authentication_waiters and not attempt.done():
                attempt.cancel()
                # A request arriving meanwhile must not wait on an attempt being cancelled.
                self._authentication = None

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        data: Any = None,
        timeout_secs: int = 10,
        prefer_api_key: bool = False,
        idempotent: bool | None = None,
        needs_authkey: bool = True,
        expected_error_statuses: Collection[int] = (),
        binary: bool = False,
    ) -> HttpResponse:
        """Authenticated HTTP request, returns response data.

        Args:
            method: HTTP method (e.g. "GET", "POST").
            url: The URL to request.
            params: Query parameters.
            data: POST body data.
            timeout_secs: How long, in seconds, connecting, each read and reading the whole
                answer may take, and how long sending the body may stall.
            prefer_api_key: If True and api_key is set, use Authorization header
                only (no cookie). If False or api_key is empty, use cookie only
                (no Authorization header).
            idempotent: Whether sending the request twice leaves the tracker as sending
                it once. Defaults to False for POST and True otherwise.
            needs_authkey: Whether the request needs the authkey, which a fresh client
                fetches with an index call first. An api key request that sends no auth
                field does not.
            expected_error_statuses: Error statuses the endpoint answers with a body the
                caller reads itself: the response is returned instead of raising. Not on a
                later hop of a request that is not idempotent, which the tracker has acted on.
            binary: Read a successful answer as bytes, into the response's content, streamed and
                stopped once it holds more than 25 MiB. Its text is then empty. Error and redirect
                answers are read as text, as without it.

        Redirects within the site are followed, up to three hops, each one through the
        rate limiter. A redirect to the login page raises LoginError without requesting it.

        Returns:
            HttpResponse with text, url, status, and headers.

        Raises:
            RetryableError: If the request still fails after its retries.
            RateLimitedError: If the tracker rate limits the request and asks to wait
                longer than the request's rate limit waits may add up to.
            UnknownOutcomeError: If a request that is not idempotent fails after it may
                have reached the tracker.
            TLSCertificateError: If the TLS certificate of the host does not verify. Not retried.
            DryRunRefused: If the request is not a GET and a dry run is running. Nothing is sent.
            RequestFailedError: With binary, if the answer holds more than 25 MiB. Not retried.
        """
        if accounts.handing_over():
            # salmon web: the request runs on its request loop, where each tracker account has its one rate
            # limit, lock and pool (ADR 0004), with this context's variables (dry run, held messages, job output).
            action = f"?action={params['action']}" if params and "action" in params else ""
            return await accounts.run_on_request_loop(
                partial(
                    self._request,
                    method,
                    url,
                    params,
                    data,
                    timeout_secs,
                    prefer_api_key,
                    idempotent,
                    needs_authkey,
                    expected_error_statuses,
                    binary,
                ),
                what=f"{method} {urlparse(url).path}{action} to {self.site_string}",
            )
        # A dry run only reads from the tracker. Each step that would send something skips itself; this
        # stops any that was missed, before anything goes out.
        if method != "GET" and dryrun.active():
            dryrun.refuse(f"send {method} {self._redact(url)} to {self.site_string}")
        # Before the retries, not within them: the index call has retries of its own, and
        # authenticating again on each retry would send up to 25 index calls per request.
        if needs_authkey and not (params and params.get("action") == "index"):
            await self.ensure_authenticated()
        # One list for every attempt, so the rate limit waits add up across the retries.
        return await self._send(
            method, url, params, data, timeout_secs, prefer_api_key, idempotent, expected_error_statuses, [], binary
        )

    # The retry policy. A failed request is sent again only when that cannot do more on the
    # tracker than sending it once: the request is idempotent, or the tracker cannot have
    # acted on it (no connection was made, or it answered 429). A state-changing request
    # that fails once it may have reached the tracker (a timeout, a dropped connection, a
    # 5xx, or a failure on a redirect after it) raises UnknownOutcomeError instead, as
    # sending it again could upload or report twice (#446). A TLS certificate that does not
    # verify is never sent again: it would fail the same way (#581). Other failed TLS
    # handshakes are, as any connection that was not made: aiohttp raises the same error
    # for one that cannot work and for the alert a TLS terminator sends under load.
    @retry(
        retry=retry_if_exception_type(RetryableError),
        stop=stop_after_attempt(5),
        # Backing off beats hammering at a fixed 1s, and the random term keeps a
        # batch that fails together from retrying in one synchronized salvo.
        wait=wait_exponential(multiplier=1, min=1, max=30) + wait_random(0, 2),
        reraise=True,
    )
    async def _send(  # noqa: C901
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        data: Any,
        timeout_secs: int,
        prefer_api_key: bool,
        idempotent: bool | None,
        expected_error_statuses: Collection[int],
        rate_limit_waits: list[int],
        binary: bool = False,
    ) -> HttpResponse:
        """Send a request with the retry policy. _request authenticates first; see it for the arguments.

        rate_limit_waits holds the rate limit waits of the attempts before this one, and gets this one's.
        """
        # A salmon web job cancelled since the last attempt sends nothing again.
        accounts.stop_if_cancelled()
        if idempotent is None:
            idempotent = method != "POST"
        # Once the tracker redirects, it has acted on the request, whatever happens next.
        redirected = False

        def failure(message: str, *, not_acted_on: bool = False) -> RequestError:
            if idempotent or (not_acted_on and not redirected):
                return RetryableError(message)
            return UnknownOutcomeError(message)

        if data is not None:
            # Nothing else bounds sending a body.
            data = await _stall_bound_body(data, timeout_secs)

        use_api_key = prefer_api_key and bool(self.api_key)
        headers = {**self.headers, **({"Authorization": self.api_key} if use_api_key else {})}
        cookies = {} if use_api_key else self._get_cookies()

        if _dumping():
            _secho(f"[DEBUG] {method} {self._redact(url)}", fg="cyan")
            shown_params = params
            if params and self._image_auth and params.get("h") == self._image_auth["h"]:
                # A signed image URL: its user id and expiry are numbers _redact cannot mask, shown as no more.
                shown_params = dict.fromkeys(params, "[REDACTED]")
            _secho(f"[DEBUG] params: {self._redact(msgspec.json.encode(shown_params).decode())}", fg="cyan")
            _secho(f"[DEBUG] use_api_key: {use_api_key}", fg="cyan")

        try:
            # No total: it would also count the wait for a free pooled connection,
            # so a request queued behind others could expire, be aborted and retried.
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=timeout_secs, sock_read=timeout_secs)
            async with self._session_for(idempotent) as session:
                # aiohttp would follow redirects within one rate limiter slot, and follow a
                # bounce to the login page up to ten times (#432). Each hop goes out here
                # instead, through the limiter, and the login page is never requested.
                for _ in range(_MAX_REDIRECTS + 1):
                    async with (
                        self._turn(idempotent),
                        session.request(
                            method,
                            url,
                            params=params,
                            data=data,
                            headers=headers,
                            cookies=cookies,
                            timeout=timeout,
                            allow_redirects=False,
                        ) as resp,
                    ):
                        # sock_read restarts on every chunk, so a trickled body needs a bound of its
                        # own. It starts once the answer has come, after any wait for a free pooled
                        # connection, which must still not count.
                        content = b""
                        async with asyncio.timeout(timeout_secs):
                            if binary and resp.ok and resp.status not in _REDIRECT_STATUSES:
                                content = await self._read_capped(resp)
                                text = ""
                            else:
                                text = await resp.text()

                        if _dumping():
                            _secho(f"[DEBUG] status: {resp.status}", fg="cyan")
                            # Through _redact as well: a header may carry an image link signed for this account.
                            headers_shown = {
                                name: self._redact(value)
                                for name, value in redact_tracker_headers(resp.headers.items(), self._secrets()).items()
                            }
                            _secho(
                                f"[DEBUG] response headers: {msgspec.json.encode(headers_shown).decode()}", fg="cyan"
                            )
                            if binary and not text:
                                body_shown = f"<{len(content)} bytes>"
                            elif resp.ok and params and params.get("action") == _IMAGE_AUTH_ACTION:
                                # Its key is not known as a secret until this answer is read.
                                body_shown = "<the image host's credentials>"
                            else:
                                body_shown = self._redact(text)
                            _secho(f"[DEBUG] response body: {body_shown}", fg="green")

                        if not resp.ok:
                            # Checked before any status: the tracker acted on the request when it
                            # redirected it, so a failed later hop leaves its outcome unknown. An
                            # error status the caller expects answers that later hop, not the request.
                            if redirected and not idempotent:
                                raise UnknownOutcomeError(f"{self.site_string} answered {resp.status} on a later hop")

                            error_msg = text
                            with suppress(msgspec.DecodeError, ValueError):
                                decoded = msgspec.json.decode(text)
                                if isinstance(decoded, dict) and "error" in decoded:
                                    error_msg = msgspec.json.encode(decoded["error"]).decode()
                            # Printed and raised: an error page carries the authkey in its links and forms.
                            error_msg = self._redact(error_msg)

                            if resp.status == HTTPStatus.TOO_MANY_REQUESTS or "rate limit" in error_msg.lower():
                                wait = _rate_limit_wait(resp.headers.get(aiohttp.hdrs.RETRY_AFTER))
                                if resp.status != HTTPStatus.TOO_MANY_REQUESTS and not idempotent:
                                    # Only a 429 says the tracker did not act: another error status naming
                                    # the rate limit may come after it did, so the outcome is unknown. The
                                    # tracker still limits the account: what is sent next (the lookup of a lost
                                    # upload) waits, as long as salmon waits for one request at most.
                                    paused = min(wait, _MAX_RATE_LIMIT_WAITS)
                                    self._account().limiter.pause(paused)
                                    _secho(
                                        f"{self.site_string} answered {resp.status} naming its rate limit: the next "
                                        f"request to it waits {paused} seconds.",
                                        fg="yellow",
                                    )
                                    raise failure(f"Rate limit exceeded ({resp.status})")
                                waited = sum(rate_limit_waits)
                                if waited + wait > _MAX_RATE_LIMIT_WAITS:
                                    # Raised as is: tenacity retries only a RetryableError.
                                    already = f" more (after {waited} s already)" if waited else ""
                                    message = (
                                        f"{self.site_string} asks to wait {wait} s{already} before the next "
                                        "request; try again later"
                                    )
                                    _secho(message, fg="red")
                                    raise RateLimitedError(message)
                                rate_limit_waits.append(wait)
                                # The tracker limits the account: every request to it waits, not only this one.
                                self._account().limiter.pause(wait)
                                if _held_request_messages.get() is not None:
                                    # This is only printed after the wait is over (once the held
                                    # messages are flushed), so word it in the past.
                                    _secho(f"Rate limit exceeded, waited {wait} seconds", fg="yellow")
                                else:
                                    _secho(f"Rate limit exceeded, waiting {wait} seconds...", fg="yellow")
                                await asyncio.sleep(wait)
                                raise failure("Rate limit exceeded", not_acted_on=True)

                            # Cut only now: the rate limit check above reads the whole page.
                            error_msg = _cut(error_msg)
                            if resp.status == HTTPStatus.UNAUTHORIZED:
                                _secho(
                                    f"Authentication to {self.site_string} failed: {error_msg}.\n"
                                    "Your API key may be invalid.",
                                    fg="red",
                                )
                                raise LoginError(error_msg)

                            if resp.status in expected_error_statuses:
                                return HttpResponse(text=text, url=str(resp.url), status=resp.status)

                            # Any 5xx may follow the tracker acting on a POST; a GET is resent only on these.
                            if resp.status >= HTTPStatus.INTERNAL_SERVER_ERROR and (
                                not idempotent or resp.status in _TRANSIENT_5XX
                            ):
                                raise failure(f"Server error {resp.status}")

                            _secho(
                                f"Request to {self.site_string} failed ({resp.status}): {error_msg}",
                                fg="red",
                            )
                            raise RequestFailedError(error_msg)

                        location = resp.headers.get(aiohttp.hdrs.LOCATION)
                        if resp.status not in _REDIRECT_STATUSES or not location:
                            return HttpResponse(
                                text=text,
                                url=str(resp.url),
                                status=resp.status,
                                content=content,
                            )

                        current = urlparse(str(resp.url))
                        target = urlparse(urljoin(str(resp.url), location))
                        if target.path.endswith("/login.php"):
                            if redirected and not idempotent:
                                # As for an error status on a later hop: the tracker has acted.
                                raise UnknownOutcomeError(f"{self.site_string} sent a later hop to its login page")
                            if not idempotent and (target.scheme, target.netloc) != (current.scheme, current.netloc):
                                # Another site's login page is no sign the tracker turned the request away.
                                raise UnknownOutcomeError(f"{self.site_string} redirected the request to another site")
                            _secho(self.login_page_message(), fg="red", bold=True)
                            raise LoginError(f"{self.site_string} redirected to its login page")
                        if (target.scheme, target.netloc) != (current.scheme, current.netloc):
                            _secho(
                                f"{self.site_string} redirected to {target.scheme}://{target.netloc}, not following.",
                                fg="red",
                            )
                            if redirected and not idempotent:
                                raise UnknownOutcomeError(f"{self.site_string} redirected a later hop to another site")
                            if not idempotent:
                                # A redirect is an answer: the tracker has acted on the request, whatever it did.
                                raise UnknownOutcomeError(f"{self.site_string} redirected the request to another site")
                            raise RequestFailedError(f"{self.site_string} redirected to another site")

                        if resp.status == HTTPStatus.SEE_OTHER or (
                            resp.status in (HTTPStatus.MOVED_PERMANENTLY, HTTPStatus.FOUND) and method == "POST"
                        ):
                            # As browsers and aiohttp do, the target of a redirected POST is fetched with GET.
                            method, data = "GET", None
                        elif not idempotent and method != "GET":
                            # A 307 or 308 asks for the request to be sent again as it is, body and all.
                            # The tracker may have acted on it already, so it is not sent again.
                            raise UnknownOutcomeError(
                                f"{self.site_string} asked for the request to be sent again to {target.path}"
                            )
                        url, params = target._replace(fragment="").geturl(), None
                        redirected = True

                _secho(f"Too many redirects from {self.site_string}, last to {urlparse(url).path}", fg="red")
                message = f"Too many redirects from {self.site_string}"
                # The tracker redirected at least once, so it has acted on the request.
                raise RequestFailedError(message) if idempotent else UnknownOutcomeError(message)
        except (TimeoutError, aiohttp.ClientError, ssl.SSLCertVerificationError) as err:
            certificate = _failed_certificate_check(err)
            # Not sent again: the certificate is checked against the CA certificates and the clock of this
            # machine, which give the same answer each time. It fails before the request is written, so the
            # tracker has not acted on it, unless it is a later hop of a request that is not idempotent.
            if certificate is not None and (idempotent or not redirected):
                reason = getattr(certificate, "verify_message", None) or str(certificate)
                host = urlparse(url).hostname or url
                raise TLSCertificateError(host, self._redact(reason), self.site_code) from err
            # The body read's own timeout raises a TimeoutError with no message.
            reason = self._redact(str(err)) or f"no full answer within {timeout_secs} s"
            # Not chained: a traceback would print the raw error, whose URL may hold credentials.
            raise failure(f"Network error: {reason}", not_acted_on=isinstance(err, _NOT_SENT_ERRORS)) from None

    async def api_call(self, action: str, params: dict[str, Any] | None = None) -> dict:
        """Make a request to the site API with rate limiting.

        Args:
            action: The API action to perform.
            params: Additional parameters for the request.

        Returns:
            The API response data.

        Raises:
            LoginError: If authentication fails.
            RequestFailedError: If the request fails, or the answer holds no response object.
            RetryableError: If network error persists after retries.
        """
        url = self.base_url + "/ajax.php"
        params = {"action": action, **(params or {})}

        resp = await self._request("GET", url, params=params, timeout_secs=5, prefer_api_key=True)

        try:
            resp_json = msgspec.json.decode(resp.text)
        except (msgspec.DecodeError, ValueError):
            resp_json = None
        # Not JSON, or JSON that is no object (a maintenance answer): its text is the reason.
        if not isinstance(resp_json, dict):
            resp_json = {"status": "error", "error": resp.text}

        if resp_json.get("status") != "success":
            raise RequestFailedError(self._excerpt(str(resp_json.get("error", resp.text))))
        # Every action salmon calls answers with an object: anything else fails here, not in each caller.
        if not isinstance(response := resp_json.get("response"), dict):
            raise RequestFailedError(f"the answer holds no response object: {self._excerpt(resp.text)}")
        return response

    async def torrentgroup(self, group_id: int) -> dict:
        """Get information about a torrent group.

        Args:
            group_id: The torrent group ID.

        Returns:
            The torrent group data.
        """
        return await self.api_call("torrentgroup", params={"id": group_id})

    async def torrent_group_id(self, torrent_id: int) -> int | None:
        """The group of a torrent, from one API lookup; None, having said why, if the tracker refuses or names none.

        Raises:
            RequestError: If the tracker gives no answer, or turns the session away (no connection, login, rate limit).
        """
        try:
            response = await self.api_call("torrent", params={"id": torrent_id})
        except RequestFailedError as err:
            # Kept broad: a missing torrent may come as a failure status or an HTTP error (RED's is not known).
            click.secho(f"Could not look up the group of torrent {torrent_id} on {self.site_string}: {err}", fg="red")
            return None
        group = response.get("group")
        if group_id := numeric_id(group.get("id") if isinstance(group, dict) else None):
            return group_id
        click.secho(f"{self.site_string}'s answer for torrent {torrent_id} names no group.", fg="red")
        return None

    async def fetch_log(self, page: int) -> str:
        """Fetch a page of the site log.

        Args:
            page: The page number.

        Returns:
            The page HTML text.
        """
        url = f"{self.base_url}/log.php"
        resp = await self._request("GET", url, params={"page": page})
        return resp.text

    async def get_uploads_from_log(self) -> list:
        """Read the site log's recent pages and return their uploads.

        Pages are read one after another, from page 1, until the rows read span LOG_WINDOW, and at most
        LOG_MAX_PAGES. A log behind the login page (an expired cookie) costs one request: page 1 raises (#432).

        Returns:
            List of (torrent_id, artist, title) tuples.
        """
        recent_uploads = []
        times: list[datetime] = []
        for page in range(1, LOG_MAX_PAGES + 1):
            page_text = await self.fetch_log(page)
            recent_uploads += self.parse_uploads_from_log_html(page_text)
            times += self.log_times(page_text)
            # No readable time counts as not covering the window.
            if times and max(times) - min(times) >= LOG_WINDOW:
                break
        return recent_uploads

    async def api_key_upload(self, data: dict, files: UploadFiles) -> tuple[int, int]:
        """Upload torrent via API.

        Args:
            data: Upload form data.
            files: UploadFiles containing files to upload.

        Returns:
            Tuple of (torrent_id, group_id). In a dry run, what _dry_run_upload gives.

        Raises:
            RequestError: If upload fails.
        """
        url = self.base_url + "/ajax.php?action=upload"
        data["auth"] = self.authkey
        if dryrun.active():
            return self._dry_run_upload(url, data, files, prefer_api_key=True)

        try:
            response = await self._request(
                "POST", url, data=_compose_form_data(files, data), timeout_secs=30, prefer_api_key=True
            )
        except UnknownOutcomeError as err:
            return await self._find_lost_upload(files, err)
        try:
            resp = msgspec.json.decode(response.text)
        except (msgspec.DecodeError, ValueError):
            # The tracker may have stored the torrent before answering with something else: OPS's Gazelle prints
            # a failed request fill's error ahead of the upload's JSON, for one.
            reason = f"its answer was not JSON ({response.status}): {self._excerpt(response.text)}"
            return await self._find_lost_upload(files, UnknownOutcomeError(reason))

        try:
            if resp["status"] != "success":
                raise RequestError(f"API upload failed: {self._excerpt(str(resp.get('error', resp)))}")
            answer = resp.get("response")
            if not isinstance(answer, dict):
                answer = {}  # Names no torrent: looked up by its infohash below.
            if ("requestid" in answer and answer["requestid"]) or (
                "fillRequest" in answer and answer["fillRequest"] and answer["fillRequest"]["requestId"]
            ):
                requestId = answer["requestid"] if "requestid" in answer else answer["fillRequest"]["requestId"]
                if requestId == -1:
                    click.secho("Request fill failed!", fg="red")
                else:
                    click.secho("Filled request: " + self.request_url(requestId), fg="green")
            torrent_id = 0
            group_id = 0
            if "torrentid" in answer:
                torrent_id = answer["torrentid"]
                group_id = answer.get("groupid")
            elif "torrentId" in answer:
                torrent_id = answer["torrentId"]
                group_id = answer.get("groupId")
        except TypeError as err:
            # Not an answer salmon knows. A refusal says so in its status: here, the tracker may have stored the
            # torrent before it answered.
            raise UnknownOutcomeError(
                f"its answer could not be read: {self._excerpt(str(resp))}. {self._may_be_up()}"
            ) from err
        if not torrent_id:
            # A success naming no torrent: found by its infohash, never taken as torrent 0.
            return await self._find_lost_upload(files, UnknownOutcomeError("its answer named no torrent"))
        # Sent into a known group, the torrent is there whether or not the answer says so.
        return torrent_id, group_id or int(data.get("groupid") or 0)

    async def site_page_upload(self, data: dict, files: UploadFiles) -> tuple[int, int]:
        """Upload torrent via upload.php.

        Args:
            data: Upload form data.
            files: UploadFiles containing files to upload.

        Returns:
            Tuple of (torrent_id, group_id). In a dry run, what _dry_run_upload gives.

        Raises:
            RequestError: If upload fails.
        """
        if "groupid" in data:
            url = self.base_url + f"/upload.php?groupid={data['groupid']}"
        else:
            url = self.base_url + "/upload.php"
        data["auth"] = self.authkey
        if dryrun.active():
            return self._dry_run_upload(url, data, files, prefer_api_key=False)

        try:
            response = await self._request("POST", url, data=_compose_form_data(files, data), timeout_secs=30)
        except UnknownOutcomeError as err:
            return await self._find_lost_upload(files, err)
        resp_text = response.text
        resp_url = response.url

        if self.announce in resp_text:
            match = re.search(r'<p style="color: red; text-align: center;">(.+)<\/p>', resp_text)
            if match:
                raise RequestError(f"Site upload failed: {self._excerpt(match[1])} ({response.status})")
        if "requests.php" in resp_url:
            return await self._request_fill_result(data, files, resp_text, resp_url)
        try:
            return self.parse_most_recent_torrent_and_group_id_from_group_page(resp_text)
        except TypeError:
            # Neither the form's error nor the group page: Gazelle shows other pages once it has stored the
            # torrent (its warnings about the upload, for one), so it is looked up.
            reason = f"its answer was not the group page: {self._excerpt(resp_text)}"
            return await self._find_lost_upload(files, UnknownOutcomeError(reason))

    async def _request_fill_result(
        self, data: dict, files: UploadFiles, resp_text: str, resp_url: str
    ) -> tuple[int, int]:
        """Get the IDs of an upload that went on to fill a request.

        Gazelle stores the torrent before it redirects to the fill, so the upload stands whether or not the
        fill works. A fill it refuses (already filled, the wrong format) leaves an error page at the fill's
        URL, which names the torrent.

        Args:
            data: Upload form data.
            files: UploadFiles that were uploaded.
            resp_text: The page the upload ended on.
            resp_url: That page's URL, on requests.php. It may carry the authkey.

        Returns:
            Tuple of (torrent_id, group_id). The group is 0 if it could not be looked up.

        Raises:
            UnknownOutcomeError: If the page names no torrent and looking it up by its infohash does not find it.
        """
        query = parse_qs(urlparse(resp_url).query)
        try:
            torrent_id = self.parse_torrent_id_from_filled_request_page(resp_text)
        except (TypeError, ValueError):
            reason = self._request_fill_error(resp_text)
            stored = _query_id(query, "torrentid")
            if stored is None:
                return await self._find_lost_upload(files, UnknownOutcomeError(f"filling the request failed: {reason}"))
            torrent_id = stored
            request_id = _query_id(query, "requestid")
            where = self.request_url(request_id) if request_id is not None else "the request"
            click.secho(f"The upload went through, but filling {where} failed: {reason}", fg="red", bold=True)
        else:
            click.secho(f"Filled request: {self._redact(resp_url)}", fg="green")
        if data.get("groupid"):
            # Sent into a known group: no need to ask.
            return torrent_id, int(data["groupid"])
        try:
            group_id = await self.torrent_group_id(torrent_id)
        except RequestError as err:
            # The torrent is up: raising would report it failed, and it would go unseeded.
            click.secho(f"Could not look up the group of torrent {torrent_id}: {self._excerpt(str(err))}", fg="yellow")
            return torrent_id, 0
        return torrent_id, group_id or 0

    def _request_fill_error(self, resp_text: str) -> str:
        """Get the error a request page shows, or the page itself, redacted and cut short."""
        soup = BeautifulSoup(resp_text, "lxml")
        error = soup.find("h2", string="Error")
        if error and error.parent and error.parent.parent:
            p_tag = error.parent.parent.find("p")
            if p_tag:
                return self._excerpt(p_tag.text)
        return self._excerpt(resp_text)

    def _dry_run_upload(self, url: str, data: dict, files: UploadFiles, prefer_api_key: bool) -> tuple[int, int]:
        """Print the upload a dry run does not send, part by part as it would go out, and the torrent it holds.

        Every value is redacted as the debug output is: the form holds the authkey.

        Args:
            url: The URL the upload would be sent to.
            data: Upload form data, complete.
            files: UploadFiles the upload would send.
            prefer_api_key: Whether the upload would authenticate with the API key, as _request takes it.

        Returns:
            The IDs the upload stands in for: NEW_TORRENT_ID, and the group it goes into, or NEW_GROUP_ID
            for a new one.
        """
        auth = "the API key" if prefer_api_key and self.api_key else "the session cookie"
        dryrun.say(f"not uploading to {self.site_string}. It would send POST {self._redact(url)} with {auth}:")
        for name, value, filename in _form_parts(files, data):
            shown = f"{filename} ({format_size(len(value), binary=True)})" if filename else self._redact(str(value))
            first, *more = shown.split("\n")
            click.echo(f"  {name}: {first}")
            for line in more:
                click.echo(f"      {line}")
        torrent = Torrent.read_stream(files.torrent_data)
        click.echo(
            f"  The torrent: {torrent.name}, {len(torrent.files)} file(s), {format_size(torrent.size, binary=True)}, "
            f"piece size {format_size(torrent.piece_size, binary=True)}, source {torrent.source}"
        )
        for file in torrent.files:
            # The first part of a path in a torrent of several files is the torrent's name.
            click.echo(f"    {'/'.join(file.parts[1:]) or file}  ({format_size(file.size, binary=True)})")
        group_id = data.get("groupid")
        return dryrun.NEW_TORRENT_ID, group_id if group_id else dryrun.NEW_GROUP_ID

    def upload_form_fields(self, metadata: dict[str, Any], track_data: dict[str, Any]) -> dict[str, str]:
        """Give the upload form fields only this tracker has, for one torrent.

        Args:
            metadata: Release metadata of the torrent being uploaded.
            track_data: Track information of the files in that torrent.

        Returns:
            Field names and values to add to the upload form data; none by default.

        Raises:
            UploadRefusedError: If the tracker's form has no value that describes the torrent.
        """
        return {}

    def skip_upload_marks(self) -> None:
        """Ask for none of the marks this tracker's upload form has for the uploader's own work, and send none.

        For a re-post, such as a cross-upload. A tracker whose form has no such marks has nothing to skip.
        """

    async def upload(self, data: dict, files: UploadFiles) -> tuple[int, int]:
        """Upload torrent via API or upload.php.

        Args:
            data: Upload form data.
            files: UploadFiles containing files to upload.

        Returns:
            Tuple of (torrent_id, group_id).
        """
        if self.api_key:
            return await self.api_key_upload(data, files)

        return await self.site_page_upload(data, files)

    def _may_be_up(self) -> str:
        """What to tell the user when the outcome of an upload is not known, so that it is not uploaded twice."""
        site = self.site_string
        return f"The upload may still have gone through: check your uploads on {site} before uploading it again."

    async def _find_lost_upload(self, files: UploadFiles, err: UnknownOutcomeError) -> tuple[int, int]:
        """Look up an upload whose answer was lost, by the torrent's infohash.

        The tracker may still be handling the upload, so the lookup waits for it first. If the
        tracker answers that it does not have the torrent, it is looked up once more after a
        second wait, and no more.

        Args:
            files: UploadFiles that were uploaded.
            err: Why the outcome of the upload is unknown.

        Returns:
            Tuple of (torrent_id, group_id) if the tracker has the torrent.

        Raises:
            UnknownOutcomeError: If the torrent is not found: the upload may still have gone through.
        """
        try:
            # Uppercase, as Gazelle's API documentation asks for the hash.
            infohash = Torrent.read_stream(files.torrent_data).infohash.upper()
            click.secho(
                f"Could not tell whether {self.site_string} took the upload ({err}). "
                f"Waiting {_LOST_UPLOAD_FIRST_WAIT} s for {self.site_string} to finish processing it, "
                "then looking it up...",
                fg="yellow",
            )
            await asyncio.sleep(_LOST_UPLOAD_FIRST_WAIT)
            try:
                found = await self.api_call("torrent", params={"hash": infohash})
            except RequestFailedError as not_found:
                # The tracker answered, without the torrent. Any other failure is not worth another request.
                click.secho(
                    f"{self.site_string} does not have it yet ({not_found}). "
                    f"Waiting {_LOST_UPLOAD_SECOND_WAIT} s more, then looking it up one last time...",
                    fg="yellow",
                )
                await asyncio.sleep(_LOST_UPLOAD_SECOND_WAIT)
                found = await self.api_call("torrent", params={"hash": infohash})
            torrent_id, group_id = int(found["torrent"]["id"]), int(found["group"]["id"])
        except (RequestError, TorfError, KeyError, TypeError, ValueError) as lookup_err:
            raise UnknownOutcomeError(
                f"Could not tell whether {self.site_string} took the upload ({self._redact(str(err))}), and looking "
                f"the torrent up by its infohash did not confirm it ({self._redact(str(lookup_err))}). "
                f"{self._may_be_up()}"
            ) from None  # Not chained: the lookup's error may hold a page whose links carry this client's credentials.
        except asyncio.CancelledError:
            # Ctrl-C while waiting: still warn before the user uploads it again.
            click.secho(
                f"Stopped before finding out. {self._may_be_up()}",
                fg="yellow",
            )
            raise
        click.secho(f"Found the upload on {self.site_string}: torrent {torrent_id}.", fg="green")
        return torrent_id, group_id

    async def report_lossy_master(self, torrent_id: int, comment: str, source: str) -> bool:
        """Report torrent for lossy master/web approval.

        Args:
            torrent_id: The torrent ID.
            comment: Report comment.
            source: Media source (e.g., "WEB").

        Returns:
            True if successful.

        Raises:
            RequestError: If report fails.
        """
        url = self.base_url + "/reportsv2.php"
        type_ = "lossywebapproval" if source == "WEB" else "lossyapproval"
        data = {
            "auth": self.authkey,
            "torrentid": torrent_id,
            "categoryid": 1,
            "type": type_,
            "extra": comment,
            "submit": True,
        }
        resp = await self._request("POST", url, params={"action": "takereport"}, data=data)
        if "torrents.php" in resp.url:
            return True
        raise RequestError(f"Failed to report the torrent for lossy master, code {resp.status}.")

    async def append_to_torrent_description(self, torrent_id: int, description_addition: str) -> None:
        """Add text to start of torrent description.

        The edit form sets every field of the torrent, and one it lacks is cleared or unset:
        rebuilt from the API, it lost the edition, flags and marks the API does not give (#357).
        So the tracker's own edit form is read and sent back as a browser would, with only the
        description changed. It also holds the auth, so a fresh client needs no index call.

        Args:
            torrent_id: The torrent ID.
            description_addition: Text to prepend to description.

        Raises:
            RequestError: If the edit form cannot be read, in which case nothing is sent,
                or if the edit fails.
        """
        url = self.base_url + "/torrents.php"
        page = await self._request("GET", url, params={"action": "edit", "id": torrent_id}, needs_authkey=False)
        try:
            fields = _torrent_edit_fields(page.text, torrent_id)
        except RequestError as err:
            raise RequestError(
                f"Could not read the edit form of torrent {torrent_id} on {self.site_string} ({err}). "
                "Nothing was sent: its description is unchanged."
            ) from err
        new_data = [(name, description_addition + value if name == "release_desc" else value) for name, value in fields]
        # Every field is the one the form showed, or the description computed above, so sending
        # it twice leaves the torrent as sending it once.
        resp = await self._request("POST", url, data=new_data, idempotent=True, needs_authkey=False)
        resp_text = resp.text

        soup = BeautifulSoup(resp_text, "lxml")
        edit_error = soup.find("h2", string="Error")
        if edit_error and edit_error.parent and edit_error.parent.parent:
            p_tag = edit_error.parent.parent.find("p")
            error_message = p_tag.text if p_tag else "Unknown error"
            raise RequestError(f"Failed to edit torrent: {error_message}")
        else:
            click.secho("Added spectrals to the torrent description.", fg="green")

    """The following three parsing functions are part of the gazelle class
    in order that they be easily overwritten in the derivative site classes.
    It is not because they depend on anything from the class"""

    def parse_most_recent_torrent_and_group_id_from_group_page(self, text: str) -> tuple[int, int]:
        """
        Given the HTML (ew) response from a successful upload, find the most
        recently uploaded torrent (it better be ours).
        """
        torrent_ids: list[int] = []
        group_ids: list[int] = []
        soup = BeautifulSoup(text, "lxml")
        for pl in soup.find_all("a", class_="tooltip"):
            href = pl.get("href", "")
            torrent_url = re.search(r"torrents.php\?torrentid=(\d+)", str(href))
            if torrent_url:
                torrent_ids.append(int(torrent_url[1]))
        for pl in soup.find_all("a", class_="brackets"):
            href = pl.get("href", "")
            group_url = re.search(r"upload.php\?groupid=(\d+)", str(href))
            if group_url:
                group_ids.append(int(group_url[1]))

        if not torrent_ids or not group_ids:
            raise TypeError("Could not parse torrent/group id from group page")

        return max(torrent_ids), max(group_ids)

    def parse_torrent_id_from_filled_request_page(self, text: str) -> int:
        """
        Given the HTML (ew) response from filling a request,
        find the filling torrent (hopefully our upload)
        """
        torrent_ids: list[int] = []
        soup = BeautifulSoup(text, "lxml")
        for pl in soup.find_all("a"):
            if pl.string == "Yes":
                href = pl.get("href", "")
                torrent_url = re.search(r"torrents.php\?torrentid=(\d+)", str(href))
                if torrent_url:
                    torrent_ids.append(int(torrent_url[1]))
        return max(torrent_ids)

    def log_times(self, text: str) -> list[datetime]:
        """The times of a site log page's rows, all rows not only uploads; those that do not parse are left out."""
        times: list[datetime] = []
        for span in BeautifulSoup(text, "lxml").find_all("span", class_="time"):
            title = str(span.get("title") or "").strip()
            if not _LOG_TIME.fullmatch(title):
                continue
            try:
                times.append(datetime.strptime(title, _LOG_TIME_FORMAT))
            except ValueError:
                continue
        return times

    def parse_uploads_from_log_html(self, text: str) -> list[tuple[str, str, str]]:
        """Parses a log page and returns best guess at
        (torrent id, 'Artist', 'title') tuples for uploads"""
        log_uploads: list[tuple[str, str, str]] = []
        soup = BeautifulSoup(text, "lxml")
        for entry in soup.find_all("span", class_=["log_upload", "log-uploaded"]):
            anchor = entry.find("a")
            if not anchor:
                continue
            href = anchor.get("href", "")
            torrent_id = str(href)[23:]
            try:
                # having one of the upload classes is no guarantee that is what it is. Nice one log.
                next_sib = anchor.next_sibling
                if not next_sib:
                    continue
                names = re.findall(r"\((.*?)\) \(", str(next_sib))[0]
                # OPS writes an en dash between artist and title, RED a hyphen: the first one is the separator.
                dash, hyphen = names.find(" \u2013 "), names.find(" - ")
                if dash != -1 and (hyphen == -1 or dash < hyphen):
                    torrent_string = names.split(" \u2013 ", 1)
                else:
                    torrent_string = names.split(" - ")
            except (IndexError, TypeError):
                continue
            artist = torrent_string[0]
            if len(torrent_string) > 1:
                title = torrent_string[1]
            else:
                artist = ""
                title = torrent_string[0]
            log_uploads.append((torrent_id, artist, title))
        return log_uploads
