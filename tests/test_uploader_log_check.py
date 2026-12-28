import os

import anyio
import asyncclick as click
import pytest

import salmon.uploader as uploader
from salmon import interaction
from salmon.errors import LogCheckSkipped, LogParserUnavailable
from salmon.uploader import upload_checks


def _album_with_a_log(tmp_path) -> str:
    (tmp_path / "rip.log").write_text("log")
    return str(tmp_path)


def _check_log_raising(error: BaseException):
    async def check_log_cambia(_logpath: str, _basepath: str) -> None:
        raise error

    return check_log_cambia


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(13, "Permission denied"),
        RuntimeError("Error decoding audio"),
        ExceptionGroup("CRC workers failed", [OSError("read failed")]),
    ],
    ids=["unreadable audio", "undecodable audio", "failed CRC workers"],
)
def test_a_failed_verification_aborts_the_upload(tmp_path, monkeypatch, error) -> None:
    monkeypatch.setattr(upload_checks, "check_log_cambia", _check_log_raising(error))
    with pytest.raises(click.Abort):
        anyio.run(uploader._check_logs, _album_with_a_log(tmp_path))


def test_a_log_that_cannot_be_checked_is_reported_not_fatal(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(upload_checks, "check_log_cambia", _check_log_raising(LogCheckSkipped("No audio files found!")))
    anyio.run(uploader._check_logs, _album_with_a_log(tmp_path))
    out = capsys.readouterr().out
    assert "Log not checked: No audio files found!" in out


def test_a_folder_that_cannot_be_scanned_for_logs_aborts_the_upload(tmp_path, monkeypatch) -> None:
    (tmp_path / "CD2").mkdir()
    real_scandir = os.scandir

    def scandir(path):
        if os.path.basename(path) == "CD2":
            raise PermissionError(13, "Permission denied", path)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(click.Abort):
        anyio.run(uploader._check_logs, _album_with_a_log(tmp_path))


def _answering(monkeypatch, answer: bool) -> list[str]:
    """The questions asked, each answered with `answer`."""
    asked: list[str] = []

    async def confirm(text: str, **kwargs) -> bool:
        assert kwargs["default"] is False
        asked.append(click.unstyle(text))
        return answer

    monkeypatch.setattr(upload_checks.interaction, "confirm", confirm)
    return asked


def _album_with_two_logs_the_parser_cannot_check(tmp_path, monkeypatch) -> str:
    (tmp_path / "CD2.log").write_text("log")
    error = LogParserUnavailable("salmon's log parser could not run")
    monkeypatch.setattr(upload_checks, "check_log_cambia", _check_log_raising(error))
    return _album_with_a_log(tmp_path)


def test_a_parser_that_cannot_run_asks_once_for_all_the_logs(tmp_path, monkeypatch) -> None:
    album = _album_with_two_logs_the_parser_cannot_check(tmp_path, monkeypatch)
    asked = _answering(monkeypatch, True)

    async def check_twice() -> None:
        # As the run checks them again once pre_torrent changed a log.
        await uploader._check_logs(album)
        await uploader._check_logs(album)

    anyio.run(check_twice)

    assert len(asked) == 1
    assert "salmon's log parser could not run" in asked[0]
    assert "without checking" in asked[0]
    assert "any other log" in asked[0]


def test_no_to_a_parser_that_cannot_run_aborts_the_upload(tmp_path, monkeypatch) -> None:
    album = _album_with_two_logs_the_parser_cannot_check(tmp_path, monkeypatch)
    asked = _answering(monkeypatch, False)

    with pytest.raises(click.Abort):
        anyio.run(uploader._check_logs, album)

    assert len(asked) == 1


def test_yyy_stops_at_a_parser_that_cannot_run(tmp_path, monkeypatch, capsys) -> None:
    album = _album_with_two_logs_the_parser_cannot_check(tmp_path, monkeypatch)
    asked = _answering(monkeypatch, True)

    with interaction.assuming_defaults(), pytest.raises(click.Abort):
        anyio.run(uploader._check_logs, album)

    out = capsys.readouterr().out
    assert asked == []
    assert "salmon's log parser could not run" in out
    assert "Without -yyy" in out


def test_a_log_that_crashes_cambia_asks_nothing(tmp_path, monkeypatch, capsys) -> None:
    error = LogCheckSkipped("Could not parse rip.log: cambia crashed on it.")
    monkeypatch.setattr(upload_checks, "check_log_cambia", _check_log_raising(error))
    asked = _answering(monkeypatch, False)

    anyio.run(uploader._check_logs, _album_with_a_log(tmp_path))

    out = capsys.readouterr().out
    assert asked == []
    assert "Log not checked: Could not parse rip.log" in out
