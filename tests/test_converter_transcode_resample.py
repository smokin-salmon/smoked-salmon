"""An MP3 from 88.2, 176.4 or 352.8 kHz comes out at 44.1 kHz, and its description says so (#1319)."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import asyncclick as click
import pytest
from helpers.uploader_shortened_conversions import _write_flac

from salmon import cfg, interaction
from salmon.converter import conversions, transcoding
from salmon.errors import UploadError
from salmon.uploader import conversion_upload, tracker_run

MP3_44K = bytes([0xFF, 0xFB, 0x90, 0x00]) + bytes(413)
MP3_48K = bytes([0xFF, 0xFB, 0x94, 0x00]) + bytes(380)
V0 = ["-V", "0", "--vbr-new"]
CBR = ["-h", "-b", "320"]
TAIL = ["--quiet", "--add-id3v2", "--ignore-tag-errors", "-"]
PIPE_START = "flac -Vdsc -- input.flac | lame -S "
PIPE_END = " --ignore-tag-errors - output.mp3"


@pytest.fixture
def lame(monkeypatch) -> list[list[str]]:
    """flac and lame faked at the process: what lame was given, one list of arguments per track, without the output."""
    given: list[list[str]] = []

    class Encoder:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def spawn(program: str, *args: str, **_kwargs: Any) -> Encoder:
        if program == "lame":
            given.append(list(args[:-1]))
            Path(args[-1]).write_bytes(MP3_44K * 3)
        return Encoder()

    monkeypatch.setattr(transcoding.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(cfg.upload, "simultaneous_threads", 1)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    return given


def _album(tmp_path: Path, *rates: int) -> Path:
    album = tmp_path / "source" / "Album [WEB FLAC]"
    album.mkdir(parents=True)
    for number, rate in enumerate(rates, 1):
        _write_flac(album / f"{number:02}.flac", rate, 24, title=str(number))
    return album


def _transcode(album: Path, tmp_path: Path, bitrate: transcoding.Bitrate = "V0") -> Path:
    return Path(anyio.run(lambda: transcoding.transcode_folder(str(album), bitrate, output_dir=str(tmp_path))))


@pytest.mark.parametrize("bitrate, quality", [("V0", V0), ("320", CBR)])
@pytest.mark.parametrize(
    "rate, resampled",
    [
        (44100, False),
        (48000, False),
        (88200, True),
        (96000, False),
        (176400, True),
        (192000, False),
        (352800, True),
    ],
)
def test_lame_is_told_to_resample_only_a_multiple_of_44_1_khz_above_48(
    lame, tmp_path, rate: int, resampled: bool, bitrate: transcoding.Bitrate, quality: list[str]
) -> None:
    _transcode(_album(tmp_path, rate), tmp_path, bitrate)

    assert lame == [[*quality, *(["--resample", "44.1"] if resampled else []), *TAIL]]


def test_a_release_of_both_kinds_gets_a_command_per_track_and_describes_both(lame, tmp_path) -> None:
    out = _transcode(_album(tmp_path, 44100, 88200), tmp_path)

    assert lame == [[*V0, *TAIL], [*V0, "--resample", "44.1", *TAIL]]
    conversion = tracker_run.converted_from(conversions.conversion_of(str(out)), "https://tracker.test/t")
    assert conversion is not None
    assert conversion.commands == (
        f"{PIPE_START}-V 0 --vbr-new{PIPE_END}",
        f"{PIPE_START}-V 0 --vbr-new --resample 44.1{PIPE_END}",
    )


@pytest.mark.parametrize(
    "rates, options",
    [
        ((44100, 96000), [""]),
        ((88200, 176400), [" --resample 44.1"]),
        ((88200, 44100), ["", " --resample 44.1"]),
    ],
)
def test_the_run_that_made_the_transcode_describes_what_ran(monkeypatch, tmp_path, rates, options) -> None:
    sent: list[dict[str, Any]] = []
    made = tmp_path / "Album [V0]"

    async def upload(*_args: Any, **kwargs: Any) -> tuple[int, int, str, None, str]:
        sent.append(kwargs)
        return 1, 5, "", None, "https://tracker.test/torrents.php?torrentid=1"

    async def made_folder(*_args: Any, **_kwargs: Any) -> str:
        return str(made)

    monkeypatch.setattr(conversion_upload, "transcode_folder", made_folder)
    monkeypatch.setattr(conversion_upload, "_placed_conversion", made_folder)
    monkeypatch.setattr(conversion_upload, "_output_dir", lambda *_a: str(tmp_path))
    monkeypatch.setattr(conversion_upload, "upload_and_report", upload)
    monkeypatch.setattr(conversion_upload, "generate_t_description", lambda *_a, **_k: "desc")
    nothing: Any = None
    track_data = {f"{number}.flac": {"sample rate": rate} for number, rate in enumerate(rates)}

    anyio.run(
        lambda: conversion_upload.execute_downconversion_tasks(
            [{"name": "MP3 V0", "action": "transcode", "encoding": "V0"}],
            str(tmp_path / "Album"),
            SimpleNamespace(site_code="RED", site_string="RED"),  # type: ignore[arg-type]
            5,
            {"format": "FLAC", "encoding": "Lossless"},
            nothing,
            track_data,
            False,
            False,
            nothing,
            nothing,
            nothing,
            nothing,
            nothing,
            nothing,
            "WEB",
            "https://tracker.test/t",
            max_path_length=255,
        )
    )

    [kwargs] = sent
    assert kwargs["conversion"].commands == tuple(f"{PIPE_START}-V 0 --vbr-new{option}{PIPE_END}" for option in options)


def _forget_what_ran(out: Path) -> None:
    """Make the record one from before salmon noted the resampling."""
    sidecar = Path(conversions._sidecar(str(out)))
    record = json.loads(sidecar.read_text())
    record.pop("lame_resample", None)
    sidecar.write_text(json.dumps(record))


def test_an_older_record_is_described_as_before(lame, tmp_path) -> None:
    out = _transcode(_album(tmp_path, 96000), tmp_path)
    _forget_what_ran(out)

    conversion = tracker_run.converted_from(conversions.conversion_of(str(out)), None)

    assert conversion is not None
    assert conversion.commands == (f"{PIPE_START}-V 0 --vbr-new{PIPE_END}",)


@pytest.mark.parametrize("rates", [(88200,), (44100, 176400)])
def test_a_48_khz_transcode_from_before_the_fix_is_refused_and_kept(lame, tmp_path, rates) -> None:
    album = _album(tmp_path, *rates)
    out = _transcode(album, tmp_path)
    _forget_what_ran(out)
    lame.clear()

    with pytest.raises(UploadError) as refused:
        _transcode(album, tmp_path)

    assert "transcode of this album at 48 kHz, from before salmon resampled it to 44.1 kHz" in str(refused.value)
    assert "if you are seeding it, removing it stops that torrent" in str(refused.value)
    assert out.is_dir()
    assert lame == []


@pytest.mark.parametrize("rate, older", [(96000, True), (44100, True), (88200, False)])
def test_a_transcode_at_the_right_rate_is_reused(lame, tmp_path, rate: int, older: bool) -> None:
    album = _album(tmp_path, rate)
    out = _transcode(album, tmp_path)
    if older:
        _forget_what_ran(out)
    lame.clear()

    assert _transcode(album, tmp_path) == out
    assert lame == []


def _without_record(tmp_path: Path, mp3_frame: bytes) -> tuple[Path, Path]:
    album = _album(tmp_path, 88200)
    out = Path(transcoding._build_output_path(str(album), "V0", str(tmp_path)))
    out.mkdir()
    (out / "01.mp3").write_bytes(mp3_frame * 3)
    return album, out


def test_a_folder_with_no_record_and_44_1_khz_mp3s_is_reused(lame, tmp_path) -> None:
    album, out = _without_record(tmp_path, MP3_44K)

    assert _transcode(album, tmp_path) == out
    assert lame == []


@pytest.mark.parametrize("frame", [MP3_48K, b"not an mp3"], ids=["48kHz", "unreadable"])
def test_a_folder_with_no_record_and_other_mp3s_is_asked_about(lame, monkeypatch, tmp_path, frame: bytes) -> None:
    album, out = _without_record(tmp_path, frame)
    asked: list[str] = []
    monkeypatch.setattr(click, "confirm", lambda text, **kwargs: asked.append(text) or kwargs["default"])

    with pytest.raises(UploadError, match="Not overwriting existing folder"):
        _transcode(album, tmp_path)

    assert len(asked) == 1
    assert os.listdir(out) == ["01.mp3"]
    assert lame == []


def test_a_folder_with_no_record_and_48_khz_mp3s_is_refused_with_yyy(lame, tmp_path) -> None:
    album, out = _without_record(tmp_path, MP3_48K)

    async def run() -> str:
        with interaction.assuming_defaults(True):
            return await transcoding.transcode_folder(str(album), "V0", output_dir=str(tmp_path))

    with pytest.raises(UploadError, match="with -yyy"):
        anyio.run(run)

    assert (out / "01.mp3").read_bytes() == MP3_48K * 3
