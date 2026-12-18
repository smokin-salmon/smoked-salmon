"""torrent_client_proxy_auth (#1279): HTTP basic auth to a torrent client behind a proxy, and ruTorrent's URL login."""

import base64
import threading
import xmlrpc.client
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from salmon.config.validations import Seedbox
from salmon.uploader import seedbox as seedbox_module
from salmon.uploader import torrent_client as tc
from salmon.uploader.torrent_client import RuTorrentClient, TorrentClientGenerator


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


class FakeProxy:
    """A loopback server asking for basic auth `proxy_login`; behind it, qBittorrent or a ruTorrent endpoint."""

    def __init__(self, proxy_login: tuple[str, str]) -> None:
        self.expected = _basic(*proxy_login)
        self.authorizations: list[str | None] = []
        self.paths: list[str] = []
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                proxy.authorizations.append(self.headers.get("Authorization"))
                proxy.paths.append(self.path)
                if self.headers.get("Authorization") != proxy.expected:
                    self._reply(401, b"", {"WWW-Authenticate": 'Basic realm="What is the password?"'})
                elif self.path.endswith("/api/v2/auth/login"):
                    # qBittorrent's own login: its own account, whatever the proxy's.
                    ok = b"username=qbit&password=qbitpass" in body
                    self._reply(200, b"Ok." if ok else b"Fails.", {"Set-Cookie": "SID=abc; path=/"} if ok else None)
                else:
                    payload = xmlrpc.client.dumps(("0.9.8",), methodresponse=True).encode()
                    self._reply(200, payload, {"Content-Type": "text/xml"})

            def log_message(self, format, *args) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host = f"127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    fake = FakeProxy(("proxyuser", "proxy:pass"))
    yield fake
    fake.close()


@pytest.fixture
def messages(monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(tc.click, "secho", lambda message, **kwargs: shown.append(str(message)))
    return shown


QBIT_LOGIN = "qbittorrent+http://qbit:qbitpass@{host}/qbittorrent"


def test_qbittorrent_logs_in_behind_a_proxy_with_the_proxy_auth(proxy, messages) -> None:
    client = TorrentClientGenerator.parse_libtc_url(QBIT_LOGIN.format(host=proxy.host), "proxyuser:proxy:pass")

    assert client.client is not None
    assert proxy.authorizations == [_basic("proxyuser", "proxy:pass")]
    assert proxy.paths == ["/qbittorrent/api/v2/auth/login"]


def test_the_proxy_auth_is_percent_decoded(proxy, messages) -> None:
    client = TorrentClientGenerator.parse_libtc_url(QBIT_LOGIN.format(host=proxy.host), "proxyuser:proxy%3Apass")

    assert client.client is not None


def test_a_proxy_asking_for_its_own_login_is_named_not_called_a_wrong_password(proxy, messages) -> None:
    client = TorrentClientGenerator.parse_libtc_url(QBIT_LOGIN.format(host=proxy.host))

    joined = "\n".join(messages)
    assert client.client is None
    assert "torrent_client_proxy_auth" in joined
    assert "INCORRECT QBIT LOGIN CREDENTIALS" not in joined


def test_a_wrong_qbittorrent_password_behind_the_proxy_keeps_its_message(proxy, messages) -> None:
    url = f"qbittorrent+http://qbit:wrong@{proxy.host}/qbittorrent"
    client = TorrentClientGenerator.parse_libtc_url(url, "proxyuser:proxy:pass")

    joined = "\n".join(messages)
    assert client.client is None
    assert "INCORRECT QBIT LOGIN CREDENTIALS" in joined
    assert "torrent_client_proxy_auth" not in joined


def test_a_config_without_the_key_sends_no_authorization_header(monkeypatch, messages) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    open_box = FakeProxy(("anyone", "any"))
    open_box.expected = None  # type: ignore[assignment]  # an unauthenticated server: only a request with no Authorization header matches
    try:
        TorrentClientGenerator.parse_libtc_url(QBIT_LOGIN.format(host=open_box.host))
        assert open_box.authorizations == [None]
    finally:
        open_box.close()


RUTORRENT = "rutorrent+http://{login}{host}/plugins/rpc/rpc.php"


def test_rutorrent_sends_the_urls_login_as_basic_auth(proxy, messages) -> None:
    client = TorrentClientGenerator.parse_libtc_url(RUTORRENT.format(login="proxyuser:proxy%3Apass@", host=proxy.host))

    assert client.client is not None
    assert proxy.authorizations == [_basic("proxyuser", "proxy:pass")]


def test_rutorrent_proxy_auth_wins_over_the_urls_login(proxy, messages) -> None:
    client = TorrentClientGenerator.parse_libtc_url(
        RUTORRENT.format(login="rtuser:rtpass@", host=proxy.host), "proxyuser:proxy:pass"
    )

    assert client.client is not None
    assert proxy.authorizations == [_basic("proxyuser", "proxy:pass")]


def test_rutorrent_without_any_login_sends_no_authorization_header(proxy, messages) -> None:
    client = TorrentClientGenerator.parse_libtc_url(RUTORRENT.format(login="", host=proxy.host))

    assert client.client is None
    assert proxy.authorizations == [None]


def test_the_proxy_password_never_shows_in_an_error(monkeypatch, messages) -> None:
    monkeypatch.setattr(RuTorrentClient, "login", lambda self: None)
    client = TorrentClientGenerator.parse_libtc_url(RUTORRENT.format(login="", host="h"), "u:SECRET%21pw")

    shown = client._redact("failed: SECRET!pw and SECRET%21pw")
    assert "SECRET" not in shown


def test_the_seedbox_secrets_hold_the_proxy_password_as_written_and_decoded() -> None:
    box = Seedbox(torrent_client="qbittorrent+http://h:1", torrent_client_proxy_auth="u:SECRET%21pw")

    secrets = seedbox_module.seedbox_secrets(box)
    assert "SECRET%21pw" in secrets
    assert "SECRET!pw" in secrets
    assert "u" not in secrets


def test_a_proxy_auth_without_a_colon_is_refused_without_quoting_it() -> None:
    with pytest.raises(ValueError, match="seedbox 'box'") as refused:
        Seedbox(name="box", torrent_client_proxy_auth="JUSTATOKEN")

    assert "JUSTATOKEN" not in str(refused.value)


def test_two_seedboxes_with_one_url_and_different_proxy_auth_get_two_clients(monkeypatch) -> None:
    built: list[tuple[str, str]] = []

    def fake_parse(url: str, proxy_auth: str = ""):
        built.append((url, proxy_auth))
        return object()

    boxes = [
        Seedbox(name="a", torrent_client="qbittorrent+http://h:1", torrent_client_proxy_auth="a:1"),
        Seedbox(name="b", torrent_client="qbittorrent+http://h:1", torrent_client_proxy_auth="b:2"),
    ]
    monkeypatch.setattr(seedbox_module.TorrentClientGenerator, "parse_libtc_url", staticmethod(fake_parse))
    monkeypatch.setattr(seedbox_module, "_enabled_seedboxes", lambda: boxes)
    monkeypatch.setattr(seedbox_module.dryrun, "active", lambda: False)

    manager = seedbox_module.UploadManager()

    assert built == [("qbittorrent+http://h:1", "a:1"), ("qbittorrent+http://h:1", "b:2")]
    assert manager._client(boxes[0]) is not manager._client(boxes[1])


def test_a_proxy_refusing_the_configured_proxy_auth_says_so(proxy, messages) -> None:
    client = TorrentClientGenerator.parse_libtc_url(QBIT_LOGIN.format(host=proxy.host), "proxyuser:wrong")

    joined = "\n".join(messages)
    assert client.client is None
    assert "refused torrent_client_proxy_auth" in joined
    assert "INCORRECT QBIT LOGIN CREDENTIALS" not in joined


def test_a_basic_challenge_listed_after_another_is_still_a_proxys_ask() -> None:
    hook = tc._ProxyAskedForLogin()

    class Response:
        status_code = 401
        headers = {"WWW-Authenticate": 'Digest realm="a", Basic realm="b"'}

    hook(Response())
    assert hook.asked is True


def test_rutorrent_sends_a_url_password_with_an_empty_user(proxy, messages) -> None:
    TorrentClientGenerator.parse_libtc_url(RUTORRENT.format(login=":proxy%3Apass@", host=proxy.host))

    # The fake wants another login and refuses, but what arrived is the URL's password with an empty user.
    assert proxy.authorizations == [_basic("", "proxy:pass")]


def test_qbittorrent_never_falls_back_from_https_to_http(monkeypatch, messages) -> None:
    seen: dict = {}

    class FakeQbt:
        def __init__(self, **kwargs):
            seen.update(kwargs)
            raise tc.qbittorrentapi.APIConnectionError("down")

    monkeypatch.setattr(tc.qbittorrentapi, "Client", FakeQbt)
    TorrentClientGenerator.parse_libtc_url("qbittorrent+https://q:p@h.example/qbittorrent", "u:p")

    assert seen["FORCE_SCHEME_FROM_HOST"] is True


def test_the_word_basic_inside_a_quoted_parameter_is_not_a_basic_challenge() -> None:
    hook = tc._ProxyAskedForLogin()

    class Response:
        status_code = 401
        headers = {"WWW-Authenticate": 'Digest realm="a basic realm", nonce="n"'}

    hook(Response())
    assert hook.asked is False


def _asked(header: str) -> bool:
    hook = tc._ProxyAskedForLogin()

    class Response:
        status_code = 401
        headers = {"WWW-Authenticate": header}

    hook(Response())
    return hook.asked


@pytest.mark.parametrize(
    ("header", "asked"),
    [
        ('Basic realm="x"', True),
        ("Basic", True),
        ('Digest realm="a", Basic realm="b"', True),
        ('Digest realm="a", basic = token', False),
        ('Digest realm="a", basic=token', False),
        ('Digest realm="a basic realm", nonce="n"', False),
    ],
)
def test_only_a_basic_scheme_counts_as_a_basic_challenge(header, asked) -> None:
    assert _asked(header) is asked


def test_a_long_unterminated_quote_is_handled_in_one_pass() -> None:
    import time

    header = 'Digest realm="' + '"a\\' * 20000
    started = time.monotonic()

    assert _asked(header) is False
    assert time.monotonic() - started < 5


def test_without_the_key_qbittorrent_api_still_detects_the_scheme(monkeypatch, messages) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    plain = FakeProxy(("anyone", "any"))
    plain.expected = None  # type: ignore[assignment]  # a server asking for no login
    try:
        # An https URL in front of a plain-http qBittorrent: the library's probe falls back to http, as before.
        client = TorrentClientGenerator.parse_libtc_url(f"qbittorrent+https://qbit:qbitpass@{plain.host}/qbittorrent")

        assert client.client is not None
    finally:
        plain.close()


def test_a_proxy_login_outside_latin_1_is_sent_in_utf_8(monkeypatch, messages) -> None:
    monkeypatch.setenv("NO_PROXY", "*")
    fake = FakeProxy(("u", "p"))
    fake.expected = "Basic " + base64.b64encode("u:p\u0101ss".encode()).decode()
    try:
        client = TorrentClientGenerator.parse_libtc_url(QBIT_LOGIN.format(host=fake.host), "u:p%C4%81ss")

        assert client.client is not None
        assert "p\u0101ss" not in "\n".join(messages)
    finally:
        fake.close()
