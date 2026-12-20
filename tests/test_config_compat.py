"""Old config keys and old template values (salmon.config.compat, ADR 0005).

Each test writes a config in its tmp dir and loads it through ``salmon.config._parse_config``, the path a user's
config goes through.
"""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import msgspec
import pytest
from aiohttp import web
from aiolimiter import AsyncLimiter
from helpers.config_compat import _base, _load

import salmon.release_notification
import salmon.trackers.credentials
import salmon.trackers.ops
import salmon.trackers.red
from salmon.common import UploadFiles
from salmon.config import compat
from salmon.config.validations import Cfg
from salmon.trackers.base import BaseGazelleApi
from salmon.uploader import dupe_checker

UPGRADE_PAGE = "https://github.com/smokin-salmon/smoked-salmon/wiki/Upgrading-to-0.21"

# Each old key with a value that is not its default, and where the value now lands.
MOVES = [
    ("upload.web_interface.host", "upload.spectrals_viewer.host", "127.0.0.2"),
    ("upload.web_interface.port", "upload.spectrals_viewer.port", 55111),
    ("upload.web_interface.display_host", "upload.spectrals_viewer.display_host", "spectrals.lan"),
    ("upload.debug_tracker_connection", "tracker.debug_connection", True),
    ("upload.description.review_as_comment_tag", "upload.formatting.review_as_comment_tag", False),
    ("upload.description.fullwidth_replacements", "upload.formatting.fullwidth_replacements", True),
    ("upload.description.empty_track_comment_tag", "upload.formatting.empty_track_comment_tag", False),
    ("upload.compression.lma_comment_in_t_desc", "upload.description.lma_comment_in_t_desc", True),
    ("image.auto_compress_cover", "image.embed_missing_cover", True),
]
MOVE_IDS = [old for old, _, _ in MOVES]


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The collected list starts empty: other tests' configs add to it too."""
    monkeypatch.setattr(compat, "config_warnings", [])


def _put(raw: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    *tables, key = path.split(".")
    node = raw
    for table in tables:
        node = node.setdefault(table, {})
    node[key] = value
    return raw


def _read(cfg: Cfg, path: str) -> Any:
    node: Any = cfg
    for key in path.split("."):
        node = getattr(node, key)
    return node


def _version(monkeypatch: pytest.MonkeyPatch, version: str | None) -> None:
    monkeypatch.setattr(salmon.release_notification, "get_version", lambda: version)


@pytest.mark.parametrize(("old", "new", "value"), MOVES, ids=MOVE_IDS)
def test_an_old_name_sets_the_new_key_and_warns(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, old: str, new: str, value: Any
) -> None:
    _version(monkeypatch, "0.24.0")
    cfg, warnings = _load(tmp_path, _put(_base(tmp_path), old, value), capsys)
    assert _read(cfg, new) == value
    section = new.rpartition(".")[0]
    assert warnings == [
        f"{old} is now {new} (under [{section}]): it still works in 0.24, and stops salmon from 0.25.0. "
        f"See {UPGRADE_PAGE}"
    ]


def test_the_warning_reads_as_the_brief_gives_it(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    _version(monkeypatch, "0.24.0")
    _, warnings = _load(tmp_path, _put(_base(tmp_path), "upload.debug_tracker_connection", True), capsys)
    assert warnings == [
        "upload.debug_tracker_connection is now tracker.debug_connection (under [tracker]): it still works in "
        "0.24, and stops salmon from 0.25.0. See https://github.com/smokin-salmon/smoked-salmon/wiki/Upgrading-to-0.21"
    ]


@pytest.mark.parametrize(("old", "new", "value"), MOVES, ids=MOVE_IDS)
def test_the_old_and_the_new_name_together_are_refused(tmp_path: Path, capsys, old: str, new: str, value: Any) -> None:
    raw = _put(_put(_base(tmp_path), old, value), new, value)
    with pytest.raises(ValueError, match=f"{old} and {new} are both set"):
        _load(tmp_path, raw, capsys)


@pytest.mark.parametrize(("old", "new", "value"), MOVES, ids=MOVE_IDS)
def test_an_old_name_is_refused_from_0_25_0(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, old: str, new: str, value: Any
) -> None:
    _version(monkeypatch, "0.25.0")
    with pytest.raises(ValueError, match=f"{old} is now {new} .*stops salmon from 0.25.0"):
        _load(tmp_path, _put(_base(tmp_path), old, value), capsys)


def test_a_master_build_counts_as_its_release(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    """A master build's version carries its commit (#1294): 0.25.0+alpha.<sha> refuses what 0.25.0 refuses."""
    _version(monkeypatch, "0.25.0+alpha.dfff99a")
    with pytest.raises(ValueError, match="upload.debug_tracker_connection is now tracker.debug_connection"):
        _load(tmp_path, _put(_base(tmp_path), "upload.debug_tracker_connection", True), capsys)


@pytest.mark.parametrize(
    "version",
    ["0.22.0", "0.23.0", "0.24.9", "0.24.9+alpha.dfff99a", None],
    ids=["0.22.0", "0.23.0", "0.24.9", "master build of 0.24.9", "unknown version"],
)
def test_an_old_name_still_works_before_0_25_0(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, version: str | None
) -> None:
    _version(monkeypatch, version)
    cfg, _ = _load(tmp_path, _put(_base(tmp_path), "upload.debug_tracker_connection", True), capsys)
    assert cfg.tracker.debug_connection is True


def test_an_old_table_emptied_by_its_moves_is_no_unknown_key(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version(monkeypatch, "0.24.0")
    raw = _base(tmp_path)
    raw["upload"] = {"web_interface": {"host": "127.0.0.2", "port": 55111, "static_root_url": "/static"}}
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert (cfg.upload.spectrals_viewer.host, cfg.upload.spectrals_viewer.port) == ("127.0.0.2", 55111)
    assert not [line for line in warnings if line.startswith("Unknown config key")]


@pytest.mark.parametrize("version", ["0.20.0", "0.22.0", "1.0.0"])
def test_static_root_url_at_its_old_default_is_warned_about_whatever_the_version(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    _version(monkeypatch, version)
    raw = _put(_base(tmp_path), "upload.web_interface.static_root_url", "/static")
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.upload.spectrals_viewer.port == 55110
    assert warnings == [
        "upload.web_interface.static_root_url is no longer used, remove it: the spectrals viewer now always serves "
        f"its files at /static. See {UPGRADE_PAGE}"
    ]


def test_static_root_url_set_to_anything_else_is_refused(tmp_path: Path, capsys) -> None:
    raw = _put(_base(tmp_path), "upload.web_interface.static_root_url", "/salmon/static")
    with pytest.raises(
        ValueError, match=r"static_root_url is no longer used: .* always serves its files at /static\. Remove it"
    ):
        _load(tmp_path, raw, capsys)


@pytest.mark.parametrize("version", ["0.20.0", "0.22.0", "1.0.0"])
@pytest.mark.parametrize("value", ["your-token", "a-token-from-the-web-player"])
def test_tidal_token_is_warned_about_whatever_its_value_and_version(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, value: str, version: str
) -> None:
    _version(monkeypatch, version)
    cfg, warnings = _load(tmp_path, _put(_base(tmp_path), "metadata.tidal.token", value), capsys)
    assert not hasattr(cfg.metadata.tidal, "token")
    assert len(warnings) == 1
    assert warnings[0].startswith("metadata.tidal.token is no longer used, remove it")
    assert "client_id" in warnings[0] and "client_secret" in warnings[0]


def test_a_placeholder_session_leaves_that_tracker_out(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["dic"] = {"session": "get-from-site-cookie", "api_key": "x"}
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.tracker.dic is None
    assert cfg.tracker.red is not None and cfg.tracker.red.session == "a-real-cookie"
    assert len(warnings) == 1
    assert "DIC is left out: set its cookie or remove [tracker.dic]" in warnings[0]


@pytest.mark.parametrize("code", ["red", "ops"])
def test_a_placeholder_session_with_an_api_key_keeps_that_tracker_without_a_cookie(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    raw = _base(tmp_path)
    raw["tracker"][code] = {"session": "get-from-site-cookie", "api_key": "a-real-key"}
    cfg, warnings = _load(tmp_path, raw, capsys)
    kept = getattr(cfg.tracker, code)
    assert kept is not None and (kept.session, kept.api_key) == ("", "a-real-key")
    assert warnings == [
        f"tracker.{code}.session is still the old template's placeholder 'get-from-site-cookie': "
        f"salmon treats it as unset, so {code.upper()} uses only its API key."
    ]
    monkeypatch.setattr(salmon.trackers.red, "cfg", cfg)
    monkeypatch.setattr(salmon.trackers.ops, "cfg", cfg)
    monkeypatch.setattr(salmon.trackers.credentials, "cfg", cfg)
    api = salmon.trackers.red.RedApi() if code == "red" else salmon.trackers.ops.OpsApi()
    assert api.api_key == "a-real-key"
    assert api.has_session_cookie is False


@pytest.mark.parametrize("api_key", [None, "", "  "], ids=["no key", "empty key", "blank key"])
def test_a_placeholder_session_without_an_api_key_still_leaves_that_tracker_out(
    tmp_path: Path, capsys, api_key: str | None
) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["ops"] = {"session": "get-from-site-cookie", **({} if api_key is None else {"api_key": api_key})}
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.tracker.ops is None
    assert "OPS is left out" in warnings[0]


class _LogTracker:
    """A local tracker: the API answers, and log.php (a site page, which needs a cookie) bounces to login.php."""

    def __init__(self) -> None:
        self.hits: list[str] = []

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get("/ajax.php", self.answer)
        app.router.add_get("/log.php", self.bounce)
        app.router.add_get("/login.php", self.bounce)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0).start()
        return f"http://127.0.0.1:{self.runner.addresses[0][1]}"

    async def answer(self, request: web.Request) -> web.Response:
        self.hits.append(request.path)
        return web.json_response({"status": "success", "response": {"results": []}})

    async def bounce(self, request: web.Request) -> web.Response:
        self.hits.append(request.path)
        raise web.HTTPFound("/login.php" if request.path == "/log.php" else "/log.php")


async def _a_kept_tracker_without_a_cookie_sends_no_cookie_only_request(api: BaseGazelleApi) -> None:
    tracker = _LogTracker()
    api.base_url = await tracker.start()
    api._rate_limiter = AsyncLimiter(100, 1)
    api._authenticated = True
    try:
        assert dupe_checker.can_check_site_log(api) is False
        await dupe_checker.check_existing_group(api, ["artist title"])
        assert tracker.hits == ["/ajax.php"]
    finally:
        await api.close()
        await tracker.runner.cleanup()


def test_a_kept_tracker_without_a_cookie_skips_cookie_only_requests(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["red"] = {"session": "get-from-site-cookie", "api_key": "a-real-key"}
    cfg, _ = _load(tmp_path, raw, capsys)
    monkeypatch.setattr(salmon.trackers.red, "cfg", cfg)
    monkeypatch.setattr(salmon.trackers.credentials, "cfg", cfg)

    async def new_group(*args, **kwargs) -> str:
        return "n"

    monkeypatch.setattr(dupe_checker.click, "prompt", new_group)
    anyio.run(_a_kept_tracker_without_a_cookie_sends_no_cookie_only_request, salmon.trackers.red.RedApi())
    assert "needs a session cookie" in capsys.readouterr().out


def test_a_placeholder_tracker_is_not_offered(tmp_path: Path) -> None:
    """salmon.trackers.tracker_list, the trackers a run offers, as a fresh salmon builds it from the config."""
    raw = _base(tmp_path)
    raw["tracker"]["ops"] = {"session": "get-from-site-cookie"}
    raw["tracker"]["dic"] = {"session": "another-real-cookie"}
    (tmp_path / "config.toml").write_bytes(msgspec.toml.encode(raw))
    env = {**os.environ, "SALMON_CONFIG_DIR": str(tmp_path)}
    script = "import salmon.trackers; print(salmon.trackers.tracker_list)"
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60, check=True
    )
    assert result.stdout.strip() == "['RED', 'DIC']"
    assert "OPS is left out" in result.stderr


def test_every_tracker_a_placeholder_is_no_tracker(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["tracker"] = {code: {"session": "get-from-site-cookie"} for code in ("red", "ops", "dic")}
    with pytest.raises(msgspec.ValidationError, match="You need a tracker session cookie or API key"):
        _load(tmp_path, raw, capsys)


def test_the_old_default_tracker_is_a_list_of_one_with_a_warning(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version(monkeypatch, "0.24.0")
    raw = _base(tmp_path)
    raw["tracker"]["default_tracker"] = "RED"
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.tracker.default_trackers == ["RED"]
    assert warnings == [
        "tracker.default_tracker is now tracker.default_trackers (under [tracker]): it still works in 0.24, and "
        f"stops salmon from 0.25.0. See {UPGRADE_PAGE}"
    ]


def test_the_old_and_the_new_default_trackers_together_are_refused(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["tracker"].update(default_tracker="RED", default_trackers=["RED"])
    with pytest.raises(ValueError, match="tracker.default_tracker and tracker.default_trackers are both set"):
        _load(tmp_path, raw, capsys)


def test_the_old_default_tracker_is_refused_from_0_25_0(tmp_path: Path, capsys, monkeypatch) -> None:
    _version(monkeypatch, "0.25.0")
    raw = _base(tmp_path)
    raw["tracker"]["default_tracker"] = "RED"
    with pytest.raises(ValueError, match="tracker.default_tracker is now tracker.default_trackers"):
        _load(tmp_path, raw, capsys)


def test_an_old_default_tracker_left_out_is_dropped_with_a_warning(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version(monkeypatch, "0.24.0")
    raw = _base(tmp_path)
    raw["tracker"]["ops"] = {"session": "get-from-site-cookie"}
    raw["tracker"]["default_tracker"] = "OPS"
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.tracker.default_trackers == []
    assert (
        "tracker.default_trackers names OPS, which is left out: it is ignored, so salmon asks which tracker to "
        "upload to." in warnings
    )


def test_a_default_tracker_left_out_leaves_the_others(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["ops"] = {"session": "get-from-site-cookie"}
    raw["tracker"]["default_trackers"] = ["OPS", "RED"]
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.tracker.default_trackers == ["RED"]
    assert (
        "tracker.default_trackers names OPS, which is left out: it is ignored, so the run uploads to the others it "
        "names." in warnings
    )


def test_a_default_tracker_kept_stays(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    _version(monkeypatch, "0.24.0")
    raw = _base(tmp_path)
    raw["tracker"]["ops"] = {"session": "get-from-site-cookie"}
    raw["tracker"]["default_tracker"] = "RED"
    cfg, _ = _load(tmp_path, raw, capsys)
    assert cfg.tracker.default_trackers == ["RED"]


def test_default_trackers_are_upper_cased_each_once_in_order(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["ops"] = {"session": "another-real-cookie"}
    raw["tracker"]["default_trackers"] = ["ops", "RED", "Ops"]
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.tracker.default_trackers == ["OPS", "RED"]
    assert warnings == []


@pytest.mark.parametrize(
    ("codes", "message"),
    [
        (["RED", "OPS"], "tracker.default_trackers names OPS, which has no \\[tracker.ops\\] in your config"),
        (["XYZ"], "tracker.default_trackers names XYZ, which is not RED, OPS or DIC"),
    ],
    ids=["not configured", "not a tracker"],
)
def test_a_default_tracker_salmon_cannot_upload_to_is_refused(
    tmp_path: Path, capsys, codes: list[str], message: str
) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["default_trackers"] = codes
    with pytest.raises(msgspec.ValidationError, match=message):
        _load(tmp_path, raw, capsys)


def test_a_chosen_image_host_with_the_placeholder_key_is_refused(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["image"] = {"image_uploader": "imgbb", "imgbb_key": "api_key"}
    with pytest.raises(msgspec.ValidationError, match="imgbb key not specified"):
        _load(tmp_path, raw, capsys)


def test_an_unchosen_image_host_with_the_placeholder_key_loads(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["image"] = {"image_uploader": "catbox", "imgbb_key": "api_key"}
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.image.imgbb_key is None
    assert len(warnings) == 1
    assert "image.imgbb_key is still the old template's placeholder 'api_key'" in warnings[0]


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("metadata.discogs_token", "discogs-token"),
        ("metadata.beatport.username", "username"),
        ("metadata.beatport.password", "password"),
        ("metadata.qobuz.app_id", "app-id"),
        ("metadata.qobuz.user_auth_token", "user_auth_token"),
        ("image.ptscreens_key", "api_key"),
        ("image.oeimg_key", "api_key"),
        ("image.ra_key", "api_key"),
    ],
)
def test_an_old_placeholder_is_unset_with_a_warning(tmp_path: Path, capsys, path: str, value: str) -> None:
    cfg, warnings = _load(tmp_path, _put(_base(tmp_path), path, value), capsys)
    assert _read(cfg, path) is None
    assert len(warnings) == 1
    assert warnings[0].startswith(f"{path} is still the old template's placeholder '{value}'")


def test_a_real_value_is_kept(tmp_path: Path, capsys) -> None:
    cfg, warnings = _load(tmp_path, _put(_base(tmp_path), "metadata.discogs_token", "a-real-token"), capsys)
    assert cfg.metadata.discogs_token == "a-real-token"
    assert warnings == []


def test_the_collected_warnings_hold_the_unknown_keys_too(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version(monkeypatch, "0.24.0")
    raw = _put(_put(_base(tmp_path), "upload.qwertyuiop", True), "upload.debug_tracker_connection", True)
    _, warnings = _load(tmp_path, raw, capsys)
    assert len(warnings) == 2
    assert sorted(compat.config_warnings) == sorted(warnings)
    assert any(line.startswith("Unknown config key upload.qwertyuiop") for line in compat.config_warnings)


def test_a_warning_is_printed_once_per_config_path(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    _version(monkeypatch, "0.24.0")
    raw = _put(_base(tmp_path), "upload.debug_tracker_connection", True)
    _, first = _load(tmp_path, raw, capsys)
    _, second = _load(tmp_path, raw, capsys)
    assert len(first) == 1
    assert second == []
    assert compat.config_warnings == first


# --- A tracker with nothing to log in with (#692) -----------------------------------------


@pytest.mark.parametrize("code", ["red", "ops"])
def test_a_tracker_with_only_an_api_key_loads_without_a_session_line(tmp_path: Path, capsys, code: str) -> None:
    raw = _base(tmp_path)
    raw["tracker"][code] = {"api_key": "a-real-key"}
    cfg, warnings = _load(tmp_path, raw, capsys)
    kept = getattr(cfg.tracker, code)
    assert kept is not None and (kept.session, kept.api_key) == ("", "a-real-key")
    assert warnings == []


@pytest.mark.parametrize(
    "table",
    [{}, {"session": ""}, {"session": "  "}, {"session": "", "api_key": "  "}, {"dottorrents_dir": "x"}],
    ids=["empty table", "empty cookie", "blank cookie", "blank key too", "other keys only"],
)
@pytest.mark.parametrize("code", ["red", "ops"])
def test_a_tracker_with_nothing_to_log_in_with_is_left_out(
    tmp_path: Path, capsys, code: str, table: dict[str, str]
) -> None:
    raw = _base(tmp_path)
    other = "ops" if code == "red" else "red"
    raw["tracker"] = {other: {"session": "a-real-cookie"}, code: table, "default_trackers": [code.upper()]}
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert getattr(cfg.tracker, code) is None
    assert cfg.tracker.default_trackers == []
    assert warnings == [
        f"tracker.{code} has no session cookie and no API key: {code.upper()} is left out. "
        f"Set tracker.{code}.session or tracker.{code}.api_key, or remove [tracker.{code}].",
        f"tracker.default_trackers names {code.upper()}, which is left out: it is ignored, so salmon asks which "
        "tracker to upload to.",
    ]


@pytest.mark.parametrize("session", [None, "", " "], ids=["no cookie line", "empty", "blank"])
def test_dic_with_only_an_api_key_is_left_out(tmp_path: Path, capsys, session: str | None) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["dic"] = {"api_key": "a-real-key", **({} if session is None else {"session": session})}
    cfg, warnings = _load(tmp_path, raw, capsys)
    assert cfg.tracker.dic is None
    assert warnings == [
        "tracker.dic has no session cookie: DIC is left out. Set tracker.dic.session or remove [tracker.dic]."
    ]


def test_a_cookie_without_an_api_key_is_unchanged(tmp_path: Path, capsys) -> None:
    cfg, warnings = _load(tmp_path, _base(tmp_path), capsys)
    assert cfg.tracker.red is not None
    assert (cfg.tracker.red.session, cfg.tracker.red.api_key) == ("a-real-cookie", None)
    assert warnings == []


def test_a_config_whose_only_tracker_has_nothing_to_log_in_with_does_not_load(tmp_path: Path, capsys) -> None:
    raw = _base(tmp_path)
    raw["tracker"] = {"red": {"session": ""}}
    with pytest.raises(msgspec.ValidationError, match="You need a tracker session cookie or API key"):
        _load(tmp_path, raw, capsys)


@pytest.mark.parametrize("table", [{"session": 5}, {"api_key": 5}], ids=["cookie", "key"])
def test_a_value_of_the_wrong_type_is_refused_not_left_out(tmp_path: Path, capsys, table: dict[str, int]) -> None:
    raw = _base(tmp_path)
    raw["tracker"]["ops"] = table
    with pytest.raises(msgspec.ValidationError, match="tracker.ops"):
        _load(tmp_path, raw, capsys)


class _KeyOnlyTracker:
    """A local tracker taking the index call and an API upload, which records each request's credentials."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None, str | None]] = []

    async def handle(self, request: web.Request) -> web.Response:
        await request.read()
        action = request.query.get("action", "")
        headers = request.headers
        self.sent.append((request.method, action, headers.get("Authorization"), headers.get("Cookie")))
        if action == "upload":
            return web.json_response({"status": "success", "response": {"torrentid": 11, "groupid": 22}})
        return web.json_response({"status": "success", "response": {"authkey": "auth", "passkey": "pass", "id": 7}})


async def _upload_with_only_a_key(api: BaseGazelleApi, tracker: _KeyOnlyTracker) -> tuple[int, int]:
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", tracker.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    api.base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    api._rate_limiter = AsyncLimiter(100, 1)
    try:
        await api.ensure_authenticated()
        return await api.upload({}, UploadFiles(torrent_data=b"torrent", log_files=[]))
    finally:
        await api.close()
        await runner.cleanup()


@pytest.mark.parametrize("code", ["red", "ops"])
def test_an_upload_with_only_an_api_key_sends_no_cookie(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    raw = _base(tmp_path)
    raw["tracker"] = {code: {"api_key": "a-real-key"}}
    cfg, _ = _load(tmp_path, raw, capsys)
    for module in (salmon.trackers.red, salmon.trackers.ops, salmon.trackers.credentials):
        monkeypatch.setattr(module, "cfg", cfg)
    api = salmon.trackers.red.RedApi() if code == "red" else salmon.trackers.ops.OpsApi()
    tracker = _KeyOnlyTracker()

    assert anyio.run(_upload_with_only_a_key, api, tracker) == (11, 22)

    assert tracker.sent == [("GET", "index", "a-real-key", None), ("POST", "upload", "a-real-key", None)]
