"""salmon web's Settings page: each tracker's session cookie and API key (#1034), and the number of files processed
at once (#1310), in config.toml (ADR 0008).

The GET says whether each is set and, for a long one, its last characters: never a stored value. The POST changes
them in the file (``salmon.config.edit``) for the trackers salmon web started with. Neither sends anything to a
tracker; the page runs the connection check as a job of its own once a save is done. A job reads the file when it
starts, so a save reaches the jobs started after it.
"""

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import msgspec
from aiohttp import web

import salmon.trackers
from salmon import cfg
from salmon.config.edit import (
    ConfigEditError,
    Credentials,
    CredentialsUpdate,
    read_credentials,
    read_files_at_once,
    update_credentials,
    update_files_at_once,
    writable,
)
from salmon.config.validations import Upload
from salmon.trackers.credentials import secrets_of
from salmon.webui.egress import Redactor

# A value shorter than this shows no ending: four characters would be too much of it.
MIN_SHOWN_LENGTH = 16
SHOWN_CHARS = 4
# The trackers that take no API key: no field for one.
NO_API_KEY = frozenset({"DIC"})
# A browser keeps a cookie of at most 4096 bytes (RFC 6265): anything longer was not copied from one.
MAX_VALUE_LENGTH = 4096


@dataclass
class _Settings:
    config_path: Path
    redactor: Redactor
    max_jobs: int
    # The highest number of files at once to be able to go back to: the default, the one salmon started with, or one a
    # save on the page replaced.
    highest_kept: int


SETTINGS = web.AppKey("settings", _Settings)


def _error(status: int, detail: str) -> web.Response:
    return web.json_response({"detail": detail}, status=status)


def _shown(value: str | None) -> dict[str, Any]:
    if not value:
        return {"set": False, "ends_with": None}
    return {"set": True, "ends_with": value[-SHOWN_CHARS:] if len(value) >= MIN_SHOWN_LENGTH else None}


def _answer(settings: _Settings) -> dict[str, Any]:
    """What the page shows, read from the file as it is now."""
    path = settings.config_path
    error = None
    try:
        found = read_credentials(path)
    except ConfigEditError as e:
        found, error = {}, e.format_message()
    trackers = []
    for code in salmon.trackers.tracker_list:
        creds = found.get(code)
        trackers.append(
            {
                "code": code,
                "session": _shown(creds.session if creds else None),
                "api_key": None if code in NO_API_KEY else _shown(creds.api_key if creds else None),
            }
        )
    return {"path": str(path), "writable": writable(path), "error": error, "trackers": trackers}


async def trackers(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    return web.json_response(settings.redactor.value(await asyncio.to_thread(_answer, settings)))


def _header_safe(value: str) -> bool:
    """Whether a request header can carry ``value`` as it is: printable ASCII, with no space."""
    return len(value) <= MAX_VALUE_LENGTH and all("!" <= char <= "~" for char in value)


def _refusal(code: str, update: CredentialsUpdate) -> str | None:
    """Why the update cannot be saved, if it cannot. A blank API key becomes a removal."""
    if code in NO_API_KEY and update.api_key is not msgspec.UNSET:
        return f"{code} takes no API key: salmon uses its session cookie."
    if isinstance(update.api_key, str) and not update.api_key.strip():
        update.api_key = None
    if isinstance(update.session, str):
        if not update.session.strip():
            return "The session cookie cannot be empty."
        if not _header_safe(update.session):
            return f"A session cookie is printable ASCII with no spaces, at most {MAX_VALUE_LENGTH} characters."
    if isinstance(update.api_key, str) and not _header_safe(update.api_key):
        return f"An API key is printable ASCII with no spaces, at most {MAX_VALUE_LENGTH} characters."
    return None


async def save(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    code = request.match_info["code"].upper()
    if code not in salmon.trackers.tracker_list:
        return _error(404, "Not a tracker salmon web started with: adding a tracker needs a restart.")
    try:
        update = msgspec.json.decode(await request.read(), type=CredentialsUpdate)
    except msgspec.MsgspecError:
        return _error(400, 'Send {"session": "...", "api_key": "..." or null}, either one or both.')
    if refusal := _refusal(code, update):
        return _error(422, refusal)
    session = update.session if isinstance(update.session, str) else ""
    api_key = update.api_key if isinstance(update.api_key, str) else None
    sent = secrets_of({code: Credentials(session, api_key)})
    try:
        await asyncio.to_thread(update_credentials, settings.config_path, code, update)
    except ConfigEditError as e:
        # Masked where the refusal could repeat them, and nowhere else: a value never saved masks no later log.
        return _error(422, Redactor(sent).text(settings.redactor.text(e.format_message())))
    # Saved: masked from now on, before the answer or the next job could repeat them.
    settings.redactor.add(sent)
    return web.json_response(settings.redactor.value(await asyncio.to_thread(_answer, settings)))


class _FilesAtOnce(msgspec.Struct, forbid_unknown_fields=True):
    files_at_once: int


def _highest(settings: _Settings, present: int) -> int:
    """The most files at once the page takes: the machine's CPUs, or a higher number that is the present one or one to
    go back to."""
    return max(os.process_cpu_count() or 1, present, settings.highest_kept)


def _processing_answer(settings: _Settings) -> dict[str, Any]:
    path = settings.config_path
    present, error = None, None
    try:
        present = read_files_at_once(path)
    except ConfigEditError as e:
        error = e.format_message()
    return {
        "files_at_once": present,
        "highest": _highest(settings, present or 1),
        "max_jobs": settings.max_jobs,
        "writable": writable(path),
        "error": error,
    }


async def processing(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    return web.json_response(settings.redactor.value(await asyncio.to_thread(_processing_answer, settings)))


def _save_files_at_once(settings: _Settings, count: int) -> int:
    """Save the number, and return the one it replaced."""
    path = settings.config_path
    replaced = read_files_at_once(path)
    highest = _highest(settings, replaced)
    if not 1 <= count <= highest:
        raise ConfigEditError(f"The number of files processed at once is from 1 to {highest}.")
    update_files_at_once(path, count)
    return replaced


async def save_processing(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    try:
        update = msgspec.json.decode(await request.read(), type=_FilesAtOnce)
    except msgspec.MsgspecError:
        return _error(400, 'Send {"files_at_once": 4}, a whole number.')
    try:
        replaced = await asyncio.to_thread(_save_files_at_once, settings, update.files_at_once)
    except ConfigEditError as e:
        return _error(422, settings.redactor.text(e.format_message()))
    # On the server's loop, not in the save's thread: two saves at once would lose one of the two numbers.
    settings.highest_kept = max(settings.highest_kept, replaced)
    return await processing(request)


def add_routes(app: web.Application, *, config_path: Path, redactor: Redactor, max_jobs: int) -> None:
    """Serve the Settings page's routes, editing the config at ``config_path``."""
    highest_kept = max(cfg.upload.simultaneous_threads, Upload().simultaneous_threads)
    app[SETTINGS] = _Settings(config_path, redactor, max_jobs, highest_kept)
    app.router.add_get("/api/settings/trackers", trackers)
    app.router.add_post("/api/settings/trackers/{code}", save)
    app.router.add_get("/api/settings/processing", processing)
    app.router.add_post("/api/settings/processing", save_processing)
