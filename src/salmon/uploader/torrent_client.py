import base64
import os
import re
import xmlrpc.client
from collections.abc import Mapping
from urllib.parse import unquote, urlparse

import asyncclick as click
import qbittorrentapi
import transmission_rpc
from deluge_client import DelugeRPCClient

from salmon import dryrun
from salmon.common.redaction import redact_client_url, redact_secrets, url_secrets

REQUEST_TIMEOUT = 60  # Seconds per socket operation


def split_proxy_auth(proxy_auth: str) -> tuple[str, str] | None:
    """The user and password of a torrent_client_proxy_auth ("user:pass", each percent-decoded), None when unset."""
    if not proxy_auth:
        return None
    user, _, password = proxy_auth.partition(":")
    return unquote(user), unquote(password)


class TorrentClient:
    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        url: str | None = None,
        scheme: str | None = None,
        host: str | None = None,
        port: int | None = None,
        proxy_auth: str = "",
    ):
        self.username = username
        self.password = password
        self.url = url
        self.scheme = scheme
        self.host = host
        self.port = port
        # The login of a proxy in front of the client, "user:pass" as the config has it. Empty: none.
        self.proxy_auth = proxy_auth
        self.proxy_credentials = split_proxy_auth(proxy_auth)

        # Logging in reaches the client: a dry run neither logs in nor adds anything.
        if dryrun.active():
            dryrun.refuse(f"log into the torrent client at {redact_client_url(url) if url else host or ''}")
        click.secho(f"Initializing {self.__class__.__name__} client...", fg="cyan")
        self.client = self.login()

    def _redact(self, text: str) -> str:
        """Mask this client's password and its URL's path wherever an error repeats them, then the usual patterns."""
        proxy_secrets = [
            self.proxy_auth.partition(":")[2],
            *(self.proxy_credentials[1:] if self.proxy_credentials else []),
        ]
        return redact_secrets(text, known=[self.password, *proxy_secrets, *url_secrets(self.url or "")])

    def login(self):
        raise NotImplementedError

    def add_to_downloader(self, remote_folder, torrent, is_paused, label) -> bool:
        raise NotImplementedError


def _qbittorrent_add_succeeded(result: object) -> bool:
    """Whether qBittorrent's torrents_add answer means the torrent was added.

    Web API v2.14.0+ (qBittorrent 5.2+) answers with a JSON object carrying success_count,
    failure_count, pending_count and added_torrent_ids; an older server still answers the plain
    string "Ok." (success) or "Fails." (failure), which qbittorrent-api falls back to whenever the
    body is not JSON.
    """
    if isinstance(result, Mapping):
        success_count = result.get("success_count", 0)
        failure_count = result.get("failure_count", 0)
        pending_count = result.get("pending_count", 0)
        return failure_count == 0 and (success_count + pending_count) >= 1
    return result == "Ok."


# A Basic challenge anywhere in the header: a proxy may list Digest or Bearer before it.
_QUOTED_STRING = re.compile(r'"(?:[^"\\]|\\.)*"?')
_BASIC_CHALLENGE = re.compile(r"(?:^|[\s,])basic(?=[\s,]|$)(?!\s*=)", re.IGNORECASE)


class _ProxyAskedForLogin:
    """A requests response hook noting a 401 with `WWW-Authenticate: Basic`: a proxy's ask, not qBittorrent's.

    qbittorrent-api turns every refused login into a bare LoginFailed, 401 or not, so the answer's headers are
    gone by the time salmon sees the error.
    """

    def __init__(self) -> None:
        self.asked = False

    def __call__(self, response, *_args, **_kwargs):
        if response.status_code == 401 and _BASIC_CHALLENGE.search(
            _QUOTED_STRING.sub('""', response.headers.get("WWW-Authenticate", ""))
        ):
            self.asked = True
        return response


class QBittorrentClient(TorrentClient):
    def login(self):
        proxy_asked = _ProxyAskedForLogin()
        try:
            click.secho("Attempting to connect to qBittorrent...", fg="yellow")
            url = str(self.url) if self.url else ""
            # A proxy in front of the client asks for its own login, as HTTP basic auth on every request.
            requests_args: dict = {"hooks": {"response": [proxy_asked]}}
            if self.proxy_credentials:
                # requests encodes str credentials as Latin-1; bytes go out as they are, in UTF-8 like ruTorrent's.
                requests_args["auth"] = tuple(part.encode("utf-8") for part in self.proxy_credentials)
            qbt_client = qbittorrentapi.Client(
                host=url,
                username=self.username,
                password=self.password,
                REQUESTS_ARGS=requests_args,
                # With a proxy login, an https URL stays https: a failed probe must not retry over http with it.
                # Without one, qbittorrent-api keeps detecting the scheme, as it always has.
                FORCE_SCHEME_FROM_HOST=bool(self.proxy_credentials) and url.lower().startswith("https"),
            )
            qbt_client.auth_log_in()

            click.secho("Successfully connected to qBittorrent", fg="green")
            return qbt_client

        except qbittorrentapi.LoginFailed:
            if proxy_asked.asked and self.proxy_credentials:
                click.secho(
                    "The proxy in front of qBittorrent refused torrent_client_proxy_auth (HTTP basic auth): "
                    "check its user and password.",
                    fg="red",
                    bold=True,
                )
            elif proxy_asked.asked:
                click.secho(
                    "A proxy in front of qBittorrent asked for its own login (HTTP basic auth): set "
                    'torrent_client_proxy_auth = "user:pass" on this [[seedbox]].',
                    fg="red",
                    bold=True,
                )
            else:
                click.secho("INCORRECT QBIT LOGIN CREDENTIALS", fg="red", bold=True)
            return None
        except qbittorrentapi.APIConnectionError as e:
            click.secho(f"APIConnectionError: {self._redact(str(e))}", fg="red", bold=True)
            return None

    def add_to_downloader(self, remote_folder, torrent, is_paused, label) -> bool:
        if not self.client:
            return False

        try:
            click.secho("Adding torrent to qBittorrent...", fg="yellow")
            result = self.client.torrents_add(
                torrent_files=torrent, save_path=remote_folder, is_paused=is_paused, category=label
            )
            if not _qbittorrent_add_succeeded(result):
                click.secho(
                    f"Failed to add torrent: qBittorrent returned {self._redact(repr(result))}", fg="red", bold=True
                )
                return False
            click.secho("Torrent added successfully", fg="green")
            return True
        except Exception as e:
            click.secho(f"Failed to add torrent: {self._redact(str(e))}", fg="red", bold=True)
            return False


class TransmissionClient(TorrentClient):
    def login(self) -> transmission_rpc.Client | None:
        try:
            click.secho("Attempting to connect to Transmission...", fg="yellow")
            # Cast to expected types for transmission_rpc.Client
            protocol = "https" if self.scheme == "https" else "http"
            host = str(self.host) if self.host else "localhost"
            port = int(self.port) if self.port else 9091
            trt = transmission_rpc.Client(
                protocol=protocol,
                host=host,
                port=port,
                username=self.username,
                password=self.password,
                timeout=REQUEST_TIMEOUT,
            )
            click.secho("Successfully connected to Transmission", fg="green")
            return trt
        except Exception as e:
            click.secho(f"Connect to Transmission failed: {self._redact(str(e))}", fg="red", bold=True)
            return None

    def add_to_downloader(self, remote_folder, torrent, is_paused, label) -> bool:
        if not self.client:
            return False

        try:
            click.secho("Adding torrent to Transmission...", fg="yellow")
            # transmission-rpc's add_torrent returns next(iter(response.values())): a duplicate
            # torrent already in the client comes back as a Torrent object too, the same as a
            # fresh add, so it cannot be told apart here without reaching into its private
            # _request. Reported as success either way.
            result = self.client.add_torrent(
                torrent=torrent,
                download_dir=remote_folder,
                paused=is_paused,
                labels=([label] if label else None),
            )
            if not result:
                click.secho("Failed to add torrent: Transmission returned no torrent", fg="red", bold=True)
                return False
            click.secho("Torrent added successfully", fg="green")
            return True
        except Exception as e:
            click.secho(f"Failed to add torrent: {self._redact(str(e))}", fg="red", bold=True)
            return False


class DelugeClient(TorrentClient):
    def login(self):
        try:
            click.secho("Attempting to connect to Deluge...", fg="yellow")
            # Cast to expected types for DelugeRPCClient
            host = str(self.host) if self.host else "localhost"
            port = int(self.port) if self.port else 58846
            de_client = DelugeRPCClient(host=host, port=port, username=self.username, password=self.password)
            de_client.connect()
            if de_client.connected is True:
                click.secho("Successfully connected to Deluge", fg="green")
                return de_client
            else:
                click.secho("Deluge connection failed: Not connected", fg="red", bold=True)
                return None
        except Exception as e:
            click.secho(f"Connect to Deluge failed: {self._redact(str(e))}", fg="red", bold=True)
            return None

    def add_to_downloader(self, remote_folder, torrent, is_paused, label) -> bool:
        if not self.client:
            return False

        try:
            click.secho("Adding torrent to Deluge...", fg="yellow")
            torrent_id = os.urandom(16).hex()
            result = self.client.call(
                "core.add_torrent_file",
                f"{torrent_id}.torrent",
                base64.b64encode(torrent),
                {"download_location": remote_folder, "add_paused": is_paused},
            )

            if not result:
                click.secho("Failed to add torrent: Deluge refused it (already present?)", fg="red", bold=True)
                return False

            # Set label if provided
            if label:
                try:
                    click.secho(f"Setting label '{label}' for torrent...", fg="yellow")
                    self.client.call("label.set_torrent", result, label)
                except Exception as label_error:
                    # If setting label failed, try to add the label first
                    if "Unknown Label" in str(label_error) or "label does not exist" in str(label_error).lower():
                        try:
                            click.secho(f"Creating label '{label}'...", fg="yellow")
                            self.client.call("label.add", label)
                            # Try setting the label again
                            self.client.call("label.set_torrent", result, label)
                            click.secho(f"Label '{label}' set successfully", fg="green")
                        except Exception as add_label_error:
                            click.secho(f"Failed to create/set label: {self._redact(str(add_label_error))}", fg="red")
                    else:
                        click.secho(f"Failed to set label: {self._redact(str(label_error))}", fg="red")
                else:
                    click.secho(f"Label '{label}' set successfully", fg="green")

            click.secho("Torrent added successfully", fg="green")
            return True
        except Exception as e:
            click.secho(f"Failed to add torrent: {self._redact(str(e))}", fg="red", bold=True)
            return False


# xmlrpc.client has no timeout, so a server that accepts the connection and never answers would hang the run. It's
# the connection that is bounded, before it connects.
class _BasicAuthMixin:
    """Sends HTTP basic auth on every request of an XML-RPC transport, as a proxy or ruTorrent's web server asks."""

    auth: tuple[str, str] | None = None

    def get_host_info(self, host):
        host, extra_headers, x509 = super().get_host_info(host)  # type: ignore[misc]
        if self.auth:
            token = base64.b64encode(f"{self.auth[0]}:{self.auth[1]}".encode()).decode("ascii")
            extra_headers = [*(extra_headers or []), ("Authorization", f"Basic {token}")]
        return host, extra_headers, x509


class _TimeoutTransport(_BasicAuthMixin, xmlrpc.client.Transport):
    """An XML-RPC transport whose connections time out after REQUEST_TIMEOUT seconds."""

    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = REQUEST_TIMEOUT
        return connection


class _TimeoutSafeTransport(_BasicAuthMixin, xmlrpc.client.SafeTransport):
    """_TimeoutTransport for https."""

    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = REQUEST_TIMEOUT
        return connection


def _rutorrent_transport(url: str, auth: tuple[str, str] | None = None) -> xmlrpc.client.Transport:
    transport = _TimeoutSafeTransport() if urlparse(url).scheme == "https" else _TimeoutTransport()
    transport.auth = auth
    return transport


class RuTorrentClient(TorrentClient):
    def login(self):
        try:
            url = str(self.url) if self.url else ""
            # The proxy's login wins; else the URL's own, which ruTorrent's web server usually asks for.
            url_login = (self.username or "", self.password or "") if self.username or self.password else None
            auth = self.proxy_credentials or url_login
            rt_client = xmlrpc.client.Server(url, transport=_rutorrent_transport(url, auth))
            version = rt_client.system.client_version()
            click.secho(f"Successfully connected to ruTorrent, version: {version}", fg="green")
            return rt_client
        except Exception as e:
            click.secho(f"Connect to ruTorrent failed: {self._redact(str(e))}", fg="red", bold=True)
            return None

    def add_to_downloader(self, remote_folder, torrent, is_paused, label) -> bool:
        # rtorrent's load.raw_start_verbose/load.raw_verbose XML-RPC calls do not return a result
        # that signals success or failure: they answer 0 whether or not the torrent was actually
        # queued. Reaching here without an exception is the only signal available, so success here
        # means the call went through, not that rtorrent necessarily accepted the torrent.
        if not self.client:
            return False

        try:
            click.secho("Adding torrent to ruTorrent...", fg="yellow")
            torrent_bin = xmlrpc.client.Binary(torrent)
            commands = [
                "print=d.hash=",
                f"d.directory.set={remote_folder}",
                *([f"d.custom1.set={label}"] if label else []),
            ]

            if is_paused:
                self.client.load.raw_verbose("", torrent_bin, *commands)
            else:
                self.client.load.raw_start_verbose("", torrent_bin, *commands)

            click.secho("Torrent added successfully", fg="green")
            return True
        except Exception as e:
            click.secho(f"Failed to add torrent: {self._redact(str(e))}", fg="red", bold=True)
            return False


TORRENT_CLIENT_MAPPING = {
    "deluge": DelugeClient,
    "transmission": TransmissionClient,
    "qbittorrent": QBittorrentClient,
    "rutorrent": RuTorrentClient,
}


class TorrentClientGenerator:
    @staticmethod
    def parse_libtc_url(url: str, proxy_auth: str = "") -> TorrentClient:
        """Parse a libtc-style URL and return the appropriate torrent client instance.

        Args:
            url: The torrent client URL in libtc format.
                Examples:
                - transmission+http://127.0.0.1:9091
                - rutorrent+http://RUTORRENT_ADDRESS:9380/plugins/rpc/rpc.php
                - deluge://username:password@127.0.0.1:58664
                - qbittorrent+http://username:password@127.0.0.1:8080
            proxy_auth: "user:pass" of a proxy in front of the client (HTTP basic auth), or "".

        Returns:
            An instance of the appropriate TorrentClient subclass.
        """
        click.secho(f"\nParsing torrent client URL: {redact_client_url(url)}", fg="cyan")
        try:
            parsed = urlparse(url)
        except ValueError:
            # urlparse's own message quotes the URL's user:password.
            raise ValueError("The torrent client URL does not parse: check torrent_client in the config.") from None

        username: str | None = None
        password: str | None = None
        client_url: str | None = None
        scheme: str | None = None
        host: str | None = None
        port: int | None = None

        scheme_parts = parsed.scheme.split("+")
        netloc = parsed.netloc
        if "@" in netloc:
            auth, netloc = netloc.rsplit("@", 1)
            username, password = auth.split(":", 1)
            username = unquote(username)
            password = unquote(password)

        client = scheme_parts[0]
        if client in ["qbittorrent", "rutorrent"]:
            client_url = f"{scheme_parts[1]}://{netloc}{parsed.path}"
        else:
            scheme = scheme_parts[-1]  # Use last element of scheme to support deluge and transmission
            if ":" in netloc:
                host, port_str = netloc.split(":", 1)
                port = int(port_str)
            else:
                host = netloc

        return TORRENT_CLIENT_MAPPING[client](
            username=username,
            password=password,
            url=client_url,
            scheme=scheme,
            host=host,
            port=port,
            proxy_auth=proxy_auth,
        )
