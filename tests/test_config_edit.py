"""salmon web's Settings page edits each tracker's session and API key in config.toml (#1034).

The tests write config files built from the shipped template into a temporary folder and edit them through
``salmon.config.edit``, as the page's route does. The config the test run loaded is never touched.
"""

import errno
import os
import stat
import tempfile
import threading
import tomllib
from pathlib import Path

import pytest
from helpers.shipped_config import shipped_config

from salmon.config import _parse_text, compat, edit
from salmon.config.edit import (
    ConfigEditError,
    CredentialsUpdate,
    read_credentials,
    read_job_config,
    update_credentials,
    update_files_at_once,
    writable,
)

RED_TABLE = "\n[tracker.red]\nsession = 'test-session-red'\n"


def _config(tmp_path: Path, text: str | None = None) -> Path:
    """A config file in tmp_path: the shipped template, or `text` made from it."""
    music, torrents = tmp_path / "music", tmp_path / "torrents"
    music.mkdir(exist_ok=True)
    torrents.mkdir(exist_ok=True)
    path = tmp_path / "config.toml"
    path.write_text(text if text is not None else shipped_config(music, torrents), encoding="utf-8")
    return path


def _template(tmp_path: Path) -> str:
    return _config(tmp_path).read_text(encoding="utf-8")


def _with_red(tmp_path: Path, *lines: str) -> Path:
    """The template with these lines added to its [tracker.red] table."""
    text = _template(tmp_path)
    assert text.count(RED_TABLE) == 1
    return _config(tmp_path, text.replace(RED_TABLE, RED_TABLE + "".join(f"{line}\n" for line in lines)))


def _leftovers(tmp_path: Path) -> list[str]:
    return [p.name for p in tmp_path.iterdir() if p.name.startswith(".config.toml.")]


def test_update_keeps_comments_and_layout(tmp_path: Path) -> None:
    text = _template(tmp_path).replace(RED_TABLE, "\n# my note\n" + RED_TABLE.lstrip("\n"))
    path = _config(tmp_path, text)

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert path.read_text(encoding="utf-8") == text.replace("'test-session-red'", "'new-cookie'")


@pytest.mark.parametrize(
    "table",
    ["[tracker]\nred.session = 'x'\n", "[tracker]\nred = { session = 'x' }\n"],
    ids=["dotted", "inline"],
)
def test_update_in_dotted_and_inline_forms(tmp_path: Path, table: str) -> None:
    text = _template(tmp_path).replace(RED_TABLE, "\n").replace("[tracker]\n", table, 1)
    path = _config(tmp_path, text)
    assert read_credentials(path)["RED"].session == "x"

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert read_credentials(path)["RED"].session == "new-cookie"
    written = path.read_text(encoding="utf-8")
    # Written where it was, in the same form: only the value differs.
    assert written.replace("new-cookie", "x").replace('"x"', "'x'") == text
    assert "\n[tracker.red]\n" not in written


def test_update_adds_and_clears_api_key(tmp_path: Path) -> None:
    path = _config(tmp_path)

    update_credentials(path, "RED", CredentialsUpdate(api_key="a-key"))
    assert read_credentials(path)["RED"].api_key == "a-key"

    update_credentials(path, "RED", CredentialsUpdate(api_key=None))
    assert read_credentials(path)["RED"].api_key is None
    assert "a-key" not in path.read_text(encoding="utf-8")


def test_invalid_result_is_refused_and_file_untouched(tmp_path: Path) -> None:
    path = _with_red(tmp_path, "api_key = 'a-key'")
    path.write_text(path.read_text(encoding="utf-8") + "\n[image.red]\ncover_uploader = 'red'\n")
    before = path.read_bytes()

    with pytest.raises(ConfigEditError, match=r"needs tracker\.red\.api_key"):
        update_credentials(path, "RED", CredentialsUpdate(api_key=None))

    assert path.read_bytes() == before
    assert _leftovers(tmp_path) == []


def test_missing_tracker_table_is_refused(tmp_path: Path) -> None:
    path = _config(tmp_path, _template(tmp_path).replace("\n[tracker.ops]\nsession = 'test-session-ops'\n", "\n"))

    with pytest.raises(ConfigEditError, match="OPS"):
        update_credentials(path, "OPS", CredentialsUpdate(session="new-cookie"))


def test_unwritable_file_raises_with_path(tmp_path: Path) -> None:
    # The folder stays writable: a rename there would replace a read-only file without a word.
    path = _config(tmp_path)
    path.chmod(0o444)

    assert writable(path) is False
    with pytest.raises(ConfigEditError, match=str(path)):
        update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert "new-cookie" not in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o444


def test_read_credentials_reports_an_invalid_file(tmp_path: Path) -> None:
    path = _config(tmp_path, "[tracker")

    with pytest.raises(ConfigEditError, match=str(path)):
        read_credentials(path)


def test_read_credentials_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigEditError, match="config.toml"):
        read_credentials(tmp_path / "config.toml")


def test_hand_edit_between_reads_is_kept(tmp_path: Path) -> None:
    path = _config(tmp_path)
    read_credentials(path)
    with path.open("a", encoding="utf-8") as f:
        f.write("# hand edit\n")

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert "# hand edit" in path.read_text(encoding="utf-8")


def test_update_replaces_atomically_and_keeps_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    path.chmod(0o640)
    targets: list[str] = []
    real_replace = os.replace

    def spy(src: str, dst: str) -> None:
        targets.append(str(dst))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert targets == [str(path.resolve())]
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert read_credentials(path)["RED"].session == "new-cookie"
    assert _leftovers(tmp_path) == []


def test_update_falls_back_to_in_place_when_rename_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    path.chmod(0o640)

    def busy(src: str, dst: str) -> None:
        raise OSError(errno.EBUSY, "Device or resource busy", dst)

    monkeypatch.setattr(os, "replace", busy)

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert read_credentials(path)["RED"].session == "new-cookie"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert _leftovers(tmp_path) == []


def test_update_through_a_symlink_keeps_the_link(tmp_path: Path) -> None:
    path = _config(tmp_path)
    link = tmp_path / "link.toml"
    link.symlink_to(path)

    update_credentials(link, "RED", CredentialsUpdate(session="new-cookie"))

    assert link.is_symlink()
    assert read_credentials(path)["RED"].session == "new-cookie"


def test_reading_prints_no_config_warnings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = _template(tmp_path).replace(RED_TABLE, RED_TABLE + "bogus = 1\n") + "\n[metadata.tidal]\ntoken = 'a-token'\n"
    path = _config(tmp_path, text)
    warnings_before = list(compat.config_warnings)
    capsys.readouterr()

    read_credentials(path)
    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert capsys.readouterr() == ("", "")
    assert compat.config_warnings == warnings_before


# --- From the branch review --------------------------------------------------------------


def test_read_credentials_ignores_missing_folders(tmp_path: Path) -> None:
    """A job's start reads the trackers only: a library or download folder that is offline fails no job."""
    path = _config(tmp_path)
    (tmp_path / "music").rmdir()

    assert read_credentials(path)["RED"].session == "test-session-red"


def test_read_credentials_refuses_a_bad_tracker_table(tmp_path: Path) -> None:
    path = _config(tmp_path, _template(tmp_path).replace("session = 'test-session-red'", "session = 5"))

    with pytest.raises(ConfigEditError, match=str(path)):
        read_credentials(path)


def test_update_keeps_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    st = path.stat()
    owners: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "fchown", lambda _fd, uid, gid: owners.append((uid, gid)))

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert owners == [(st.st_uid, st.st_gid)]


def test_update_writes_in_place_when_owner_cannot_be_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    replaced: list[str] = []

    def refuse(_fd: int, _uid: int, _gid: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "fchown", refuse)
    monkeypatch.setattr(os, "replace", lambda src, dst: replaced.append(dst))

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert replaced == []
    assert read_credentials(path)["RED"].session == "new-cookie"
    assert _leftovers(tmp_path) == []


def test_failed_temp_write_leaves_file_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    before = path.read_bytes()

    def full(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)

    with pytest.raises(ConfigEditError, match=str(path)):
        update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert path.read_bytes() == before
    assert _leftovers(tmp_path) == []


def test_update_of_an_unparsable_file_names_it(tmp_path: Path) -> None:
    path = _config(tmp_path, "[tracker")

    with pytest.raises(ConfigEditError, match=str(path)):
        update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))


def test_control_characters_are_written_escaped(tmp_path: Path) -> None:
    path = _config(tmp_path)
    value = "cookie\r-12\x7f-3456789"

    update_credentials(path, "RED", CredentialsUpdate(session=value))

    assert read_credentials(path)["RED"].session == value


# --- From the PR review (#1180) -----------------------------------------------------------

LONG_COOKIE = "new-cookie-" + "x" * 200


def test_full_disk_for_the_temp_file_leaves_file_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    before = path.read_bytes()

    def full(**_kwargs: object) -> tuple[int, str]:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(tempfile, "mkstemp", full)

    with pytest.raises(ConfigEditError, match=str(path)):
        update_credentials(path, "RED", CredentialsUpdate(session=LONG_COOKIE))

    assert path.read_bytes() == before


def test_update_writes_in_place_when_folder_takes_no_new_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)

    def refuse(**_kwargs: object) -> tuple[int, str]:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(tempfile, "mkstemp", refuse)

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert read_credentials(path)["RED"].session == "new-cookie"


def _refuse_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the save write in place: the owner cannot be kept."""

    def refuse(_fd: int, _uid: int, _gid: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "fchown", refuse)


def _in_place_fsync_fails_on(monkeypatch: pytest.MonkeyPatch, call: int) -> None:
    """Make the save write in place, and its `call`th fsync fail on a full disk."""
    _refuse_owner(monkeypatch)
    calls: list[int] = []

    def fsync(_fd: int) -> None:
        calls.append(_fd)
        if len(calls) == call:
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", fsync)


def test_in_place_write_on_a_full_disk_leaves_file_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The file grows to the new text's length before the old text is written over: a full disk fails first."""
    path = _config(tmp_path)
    before = path.read_bytes()
    _in_place_fsync_fails_on(monkeypatch, 1)

    with pytest.raises(ConfigEditError, match=str(path)):
        update_credentials(path, "RED", CredentialsUpdate(session=LONG_COOKIE))

    assert path.read_bytes() == before


def test_failed_in_place_write_puts_the_old_text_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path)
    before = path.read_bytes()
    _in_place_fsync_fails_on(monkeypatch, 2)

    with pytest.raises(ConfigEditError, match=str(path)):
        update_credentials(path, "RED", CredentialsUpdate(session=LONG_COOKIE))

    assert path.read_bytes() == before


def test_file_with_no_write_bit_is_read_only_even_for_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`chmod a-w config.toml` turns saving off, also in the Docker image, where salmon runs as root."""
    path = _config(tmp_path)
    path.chmod(0o444)
    before = path.read_bytes()
    monkeypatch.setattr(os, "access", lambda _path, _mode: True)

    assert writable(path) is False
    with pytest.raises(ConfigEditError, match=str(path)):
        update_credentials(path, "RED", CredentialsUpdate(session="new-cookie"))

    assert path.read_bytes() == before


def test_read_credentials_refuses_a_tracker_that_is_not_a_table(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("tracker = 5\n", encoding="utf-8")

    with pytest.raises(ConfigEditError, match=str(path)):
        read_credentials(path)


def test_read_credentials_of_a_file_with_no_tracker_finds_none(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("", encoding="utf-8")

    assert read_credentials(path) == {}


def test_failed_restore_says_the_file_may_be_cut_short(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A copy-on-write filesystem can fill up part way through the overwrite, and again putting the old text back."""
    path = _config(tmp_path)
    _refuse_owner(monkeypatch)
    write_at = edit._write_at

    def full_part_way(fd: int, offset: int, data: bytes) -> None:
        if offset == 0:
            write_at(fd, 0, data[: len(data) // 2])
            raise OSError(errno.ENOSPC, "No space left on device")
        write_at(fd, offset, data)

    monkeypatch.setattr(edit, "_write_at", full_part_way)

    with pytest.raises(ConfigEditError, match="may now be cut short") as raised:
        update_credentials(path, "RED", CredentialsUpdate(session=LONG_COOKIE))

    assert str(path.resolve()) in str(raised.value)


def test_job_start_waits_for_an_in_place_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A job starting while the file is written over reads it before or after, never half of each."""
    path = _config(tmp_path)
    _refuse_owner(monkeypatch)
    write_at = edit._write_at
    found: list[str] = []
    reader = threading.Thread(target=lambda: found.append(read_credentials(path)["RED"].session))

    def overwrite(fd: int, offset: int, data: bytes) -> None:
        if offset == 0 and not reader.is_alive():
            reader.start()
            reader.join(timeout=0.5)
            assert reader.is_alive(), "the job's read did not wait for the write"
        write_at(fd, offset, data)

    monkeypatch.setattr(edit, "_write_at", overwrite)

    update_credentials(path, "RED", CredentialsUpdate(session=LONG_COOKIE))
    reader.join()

    assert found == [LONG_COOKIE]


# --- A table with no session line, and the last credential (#692) -------------------------


def _red_table(tmp_path: Path, *lines: str) -> Path:
    """The template with these lines as its whole [tracker.red] table."""
    text = _template(tmp_path)
    assert text.count(RED_TABLE) == 1
    table = "\n[tracker.red]\n" + "".join(f"{line}\n" for line in lines)
    return _config(tmp_path, text.replace(RED_TABLE, table))


def test_a_table_with_no_session_line_is_read(tmp_path: Path) -> None:
    path = _red_table(tmp_path, "api_key = 'a-key'")
    assert read_credentials(path)["RED"] == edit.Credentials("", "a-key")


@pytest.mark.parametrize(
    ("update", "saved"),
    [
        (CredentialsUpdate(session="new-cookie"), edit.Credentials("new-cookie", "a-key")),
        (CredentialsUpdate(api_key="another-key"), edit.Credentials("", "another-key")),
    ],
    ids=["cookie", "key"],
)
def test_saving_on_a_table_with_no_session_line_works(
    tmp_path: Path, update: CredentialsUpdate, saved: edit.Credentials
) -> None:
    path = _red_table(tmp_path, "api_key = 'a-key'")

    update_credentials(path, "RED", update)

    assert read_credentials(path)["RED"] == saved


@pytest.mark.parametrize(
    "session",
    [None, "''", "'  '", "'get-from-site-cookie'"],
    ids=["no cookie line", "empty", "blank", "the old placeholder"],
)
@pytest.mark.parametrize("removal", [None, ""], ids=["null", "empty"])
def test_removing_the_key_of_a_tracker_with_no_cookie_is_refused(
    tmp_path: Path, session: str | None, removal: str | None
) -> None:
    lines = ["api_key = 'a-key'"] + ([] if session is None else [f"session = {session}"])
    path = _red_table(tmp_path, *lines)
    before = path.read_bytes()

    with pytest.raises(ConfigEditError, match="RED would have no session cookie and no API key"):
        update_credentials(path, "RED", CredentialsUpdate(api_key=removal))

    assert path.read_bytes() == before
    assert _leftovers(tmp_path) == []


def test_removing_the_key_of_the_only_tracker_with_no_cookie_says_the_same(tmp_path: Path) -> None:
    text = _template(tmp_path).split("\n[tracker.red]\n")[0] + "\n[tracker.red]\napi_key = 'a-key'\n"
    path = _config(tmp_path, text)

    with pytest.raises(ConfigEditError, match="RED would have no session cookie and no API key"):
        update_credentials(path, "RED", CredentialsUpdate(api_key=None))

    assert path.read_text(encoding="utf-8") == text


def test_removing_the_key_while_setting_a_cookie_works(tmp_path: Path) -> None:
    path = _red_table(tmp_path, "api_key = 'a-key'")

    update_credentials(path, "RED", CredentialsUpdate(session="new-cookie", api_key=None))

    assert read_credentials(path)["RED"] == edit.Credentials("new-cookie", None)


# The number of files processed at once (#1310)


def _with_upload(tmp_path: Path, lines: str) -> Path:
    """The template with these lines for its [upload] table's header and body."""
    text = _template(tmp_path)
    assert text.count("\n[upload]\n") == 1
    return _config(tmp_path, text.replace("\n[upload]\n", f"\n{lines}"))


def test_a_job_reads_its_credentials_and_its_files_at_once_together(tmp_path: Path) -> None:
    found = read_job_config(_with_upload(tmp_path, "[upload]\nsimultaneous_threads = 7\n"))

    assert found.files_at_once == 7
    assert found.credentials["RED"].session == "test-session-red"


def test_a_config_that_does_not_say_gives_the_default(tmp_path: Path) -> None:
    assert read_job_config(_config(tmp_path)).files_at_once == 3


@pytest.mark.parametrize("value", ["0", "-1", "'4'", "true", "2.5"])
def test_a_number_of_files_no_step_can_run_with_is_refused_with_the_file(tmp_path: Path, value: str) -> None:
    path = _with_upload(tmp_path, f"[upload]\nsimultaneous_threads = {value}\n")

    with pytest.raises(ConfigEditError, match="simultaneous_threads") as refused:
        read_job_config(path)

    assert str(path) in refused.value.message


@pytest.mark.parametrize("value", [0, -1])
def test_salmon_does_not_start_with_a_number_of_files_no_step_can_run_with(tmp_path: Path, value: int) -> None:
    # 0 made every step wait for ever.
    path = _with_upload(tmp_path, f"[upload]\nsimultaneous_threads = {value}\n")

    with pytest.raises(ValueError, match="upload.simultaneous_threads must be at least 1"):
        _parse_text(path.read_text(encoding="utf-8"), path)


def test_changing_the_number_keeps_everything_else(tmp_path: Path) -> None:
    path = _with_upload(tmp_path, "[upload]\nsimultaneous_threads = 2  # my NAS is slow\n")
    before = path.read_text(encoding="utf-8")

    update_files_at_once(path, 12)

    assert path.read_text(encoding="utf-8") == before.replace("simultaneous_threads = 2 ", "simultaneous_threads = 12 ")


def test_a_number_not_set_yet_goes_right_under_its_table(tmp_path: Path) -> None:
    # Not at the end of the table, where the next section's heading comment already is.
    commented = "[upload]\n# simultaneous_threads = 3\n\n# ======\n# IMAGES\n# ======\n"
    path = _with_upload(tmp_path, commented)
    before = path.read_text(encoding="utf-8")

    update_files_at_once(path, 5)

    assert path.read_text(encoding="utf-8") == before.replace("[upload]\n", "[upload]\nsimultaneous_threads = 5\n")


@pytest.mark.parametrize(
    "lines",
    [
        "",
        "[upload.description]\ncopy_uploaded_url_to_clipboard = false\n",
        "[ upload ]  # mine\nyes_all = false\n",
        "[upload]\nyes_all = false\n\n[upload.description]\ncopy_uploaded_url_to_clipboard = false\n",
        "['upload']\nyes_all = false\n",
    ],
    ids=["no table", "sub-table only", "spaced header", "sub-table after", "quoted header"],
)
def test_a_number_not_set_yet_is_added_in_any_form_of_the_table(tmp_path: Path, lines: str) -> None:
    path = _with_upload(tmp_path, lines)
    before = tomllib.loads(path.read_text(encoding="utf-8"))

    update_files_at_once(path, 5)

    after = tomllib.loads(path.read_text(encoding="utf-8"))
    assert after["upload"].pop("simultaneous_threads") == 5
    assert {**before, "upload": before.get("upload", {})} == after
    assert read_job_config(path).files_at_once == 5


def test_a_header_in_a_string_is_not_taken_for_the_table(tmp_path: Path) -> None:
    path = _with_upload(tmp_path, '[mine]\nnote = """\n[upload]\n"""\n\n[upload]\nyes_all = false\n')
    before = path.read_text(encoding="utf-8")

    update_files_at_once(path, 5)

    assert path.read_text(encoding="utf-8") == before.replace(
        "[upload]\nyes_all", "[upload]\nsimultaneous_threads = 5\nyes_all"
    )


@pytest.mark.parametrize("table", ["upload = { yes_all = false }\n", "upload.yes_all = false\n"])
def test_a_number_is_added_to_a_table_without_a_header(tmp_path: Path, table: str) -> None:
    path = _config(tmp_path, table + _template(tmp_path).replace("\n[upload]\n", "\n"))

    update_files_at_once(path, 5)

    assert tomllib.loads(path.read_text(encoding="utf-8"))["upload"] == {"yes_all": False, "simultaneous_threads": 5}


def test_a_number_of_files_is_not_saved_to_a_file_salmon_may_not_write_or_would_refuse(tmp_path: Path) -> None:
    path = _config(tmp_path)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ConfigEditError, match="at least 1"):
        update_files_at_once(path, 0)
    assert path.read_text(encoding="utf-8") == before

    path.chmod(0o444)
    with pytest.raises(ConfigEditError, match="cannot write"):
        update_files_at_once(path, 4)
    assert path.read_text(encoding="utf-8") == before
