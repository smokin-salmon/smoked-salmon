"""The connection check of one tracker: what ``salmon checkconf -t`` and salmon web's connection check both run.

It sends at most two requests, the index call with the session cookie when one is set and then, when an API key
is set and the TLS certificate did not fail, the index call with the API key, through ``BaseGazelleApi._request``
like any other request. The command and the job print from the same functions here; the command adds its CA
certificate hint.

The shape of the check is from the fork's ``checks/connection.py`` (chodeus, 0b29d2d5, 9bfdddc3 and 75e5a3d9).
"""

import os
import ssl
import sys
from collections.abc import Callable, Sequence
from typing import Literal

import asyncclick as click
import msgspec

import salmon.trackers
from salmon.errors import TLSCertificateError
from salmon.trackers.base import BaseGazelleApi, request_dumps

SESSION_COOKIE = "session cookie"
API_KEY = "API key"
TLS_CERTIFICATE = "TLS certificate"


def print_certificate_hint(error: Exception) -> None:
    """After the line giving a failure's reason, where to look if it is a certificate failure. Nothing for any other."""
    if isinstance(error, TLSCertificateError):
        click.secho(
            f"Your session cookie and API key are not the cause. Run salmon checkconf -t {error.tracker} to see where"
            " Python gets its CA certificates.",
            fg="yellow",
        )


class ConnectionResult(msgspec.Struct, kw_only=True):
    """What the check found for one tracker.

    Attributes:
        tracker: The site code.
        cookie: ``ok``, ``failed`` (with ``cookie_error``), ``not_set``, or ``not_checked`` when the TLS
            certificate failed first.
        key: ``ok``, ``failed`` (with ``key_error``), ``not_set``, or ``not_checked`` when the TLS
            certificate failed first.
        tls_error: Why the certificate of the site does not verify, if it does not.

    The fields are not named after the config's (``api_key``): salmon web masks every secret the config holds in
    what it sends, field names included, and a config copied from the default template holds ``api_key`` itself
    as an image host's key.
    """

    tracker: str
    cookie: Literal["ok", "failed", "not_set", "not_checked"]
    cookie_error: str | None = None
    key: Literal["ok", "failed", "not_set", "not_checked"]
    key_error: str | None = None
    tls_error: str | None = None

    @property
    def failed_checks(self) -> list[str]:
        """What failed, in the order it was checked."""
        failed: list[str] = []
        if self.cookie == "failed":
            failed.append(SESSION_COOKIE)
        if self.tls_error is not None:
            failed.append(TLS_CERTIFICATE)
        if self.key == "failed":
            failed.append(API_KEY)
        return failed

    @property
    def ok(self) -> bool:
        return not self.failed_checks


async def check_connection(
    code: str, api: BaseGazelleApi, on_step: Callable[[str, str | None], None] | None = None
) -> ConnectionResult:
    """Check the session cookie and the API key of one tracker.

    Never raises for a failed check: the failure is in the result.

    Args:
        code: The tracker's site code.
        api: The tracker's client.
        on_step: Called with ``SESSION_COOKIE`` or ``API_KEY`` and its error (None: it passed) as each check ends,
            before the next request goes out. Not called for a check that is not made (a certificate that failed
            first, no session cookie, or no API key).
    """
    index = f"{api.base_url}/ajax.php"
    cookie: Literal["ok", "failed", "not_set", "not_checked"] = "ok"
    cookie_error: str | None = None
    tls_error: str | None = None
    if not api.has_session_cookie:
        cookie = "not_set"
    else:
        # The session cookie check is independent of API key authentication.
        try:
            await api._request("GET", index, params={"action": "index"}, prefer_api_key=False)
        except TLSCertificateError as err:
            cookie, tls_error = "not_checked", str(err)
        except Exception as err:
            cookie, cookie_error = "failed", str(err)
        if tls_error is None and on_step is not None:
            on_step(SESSION_COOKIE, cookie_error)

    api_key: Literal["ok", "failed", "not_set", "not_checked"] = "ok"
    key_error: str | None = None
    if not api.api_key:
        api_key = "not_set"
    elif tls_error is not None:
        # The API key check goes to the same host, and would fail the same way.
        api_key = "not_checked"
    else:
        try:
            await api._request("GET", index, params={"action": "index"}, prefer_api_key=True)
        except TLSCertificateError as err:
            if cookie == "not_set":
                # The first request to the host: its certificate, not the key.
                api_key, tls_error = "not_checked", str(err)
            else:
                api_key, key_error = "failed", str(err)
        except Exception as err:
            api_key, key_error = "failed", str(err)
        if tls_error is None and on_step is not None:
            on_step(API_KEY, key_error)
    return ConnectionResult(
        tracker=code,
        cookie=cookie,
        cookie_error=cookie_error,
        key=api_key,
        key_error=key_error,
        tls_error=tls_error,
    )


def print_tracker_header(code: str) -> None:
    click.secho(f"\n[ Testing Tracker: {code} ]", fg="cyan", bold=True)


def print_session_cookie_header(api: BaseGazelleApi) -> None:
    """The header over a tracker's checks, and what is off when it has no session cookie to check."""
    click.secho("\n[ Testing Session Cookie ]", fg="cyan", bold=True)
    if not api.has_session_cookie:
        click.secho("  - Session cookie: not set", fg="yellow")
        click.secho(
            "    Without it, salmon skips the recent-uploads check in the site log, and leaves the lossy master/WEB"
            " report and adding spectrals to a description after the upload for you to do by hand.",
            fg="yellow",
        )


def print_step(step: str, error: str | None) -> None:
    """The line for one check that ended (see ``check_connection``'s ``on_step``)."""
    if step == SESSION_COOKIE:
        if error is None:
            click.secho("  ✔ Session cookie OK", fg="green")
        else:
            click.secho(f"  ✖ Session cookie check failed: {error}", fg="red", bold=True)
    elif error is None:
        click.secho("  ✔ API authentication OK", fg="green")
    else:
        click.secho(f"  ✖ API authentication failed: {error}", fg="red", bold=True)


def print_certificate_failure(result: ConnectionResult) -> None:
    """Why nothing was checked, for a result with a ``tls_error``."""
    click.secho(f"  ✖ {result.tls_error}", fg="red", bold=True)
    click.secho(
        "    This fails before anything is sent: your session cookie and API key are not the cause,"
        " and were not checked.",
        fg="red",
    )


def print_verdict(result: ConnectionResult) -> None:
    failed = result.failed_checks
    if failed:
        click.secho(f"\n✖ Error testing {result.tracker} ({', '.join(failed)})", fg="red", bold=True)
    else:
        click.secho(f"\n✔ Successfully checked {result.tracker}", fg="green", bold=True)


def print_ca_certificates_hint() -> None:
    """Print where Python gets the CA certificates it verifies certificates with, and to check the clock.

    Nothing else from the environment: only SSL_CERT_FILE and SSL_CERT_DIR, and what
    ssl.get_default_verify_paths() makes of them.
    """
    paths = ssl.get_default_verify_paths()
    click.secho(
        "\n  Where Python gets its CA certificates (browsers ignore SSL_CERT_FILE and SSL_CERT_DIR):", fg="yellow"
    )
    for env in (paths.openssl_cafile_env, paths.openssl_capath_env):
        value = os.environ.get(env)
        click.secho(f"    {env}: {'not set' if value is None else value or 'set, but empty'}", fg="yellow")
    # Either one is None when what OpenSSL would load is missing: the variable's path, else the default.
    for label, found, env, default in (
        ("CA file", paths.cafile, paths.openssl_cafile_env, paths.openssl_cafile),
        ("CA directory", paths.capath, paths.openssl_capath_env, paths.openssl_capath),
    ):
        looked_at = os.environ.get(env, default) or "an empty path"
        click.secho(f"    {label}: {found or f'none, nothing at {looked_at}'}", fg="yellow")
    if sys.platform == "win32":
        click.secho("    and the Windows certificate store", fg="yellow")
    click.secho(
        "  Check the system clock and time zone too: a clock that is off makes a valid certificate look expired or"
        " not yet valid. It happens in Docker, WSL, on a NAS or a seedbox.",
        fg="yellow",
    )


async def check_trackers(codes: Sequence[str]) -> list[ConnectionResult]:
    """``salmon checkconf -t`` for each tracker, one after the other, with what it prints and the request dumps.

    At most two requests per tracker (see ``check_connection``). The dumps are this run's own: the config is not
    changed (a server shares it with its jobs).
    """
    results: list[ConnectionResult] = []
    with request_dumps():
        for code in codes:
            print_tracker_header(code)
            api = salmon.trackers.get_class(code)()
            try:
                print_session_cookie_header(api)
                found = await check_connection(code, api, print_step)
            finally:
                await api.close()
            if found.tls_error is not None:
                print_certificate_failure(found)
                print_ca_certificates_hint()
            print_verdict(found)
            click.secho("-" * 50, fg="yellow")  # Separator for readability
            results.append(found)
    return results
