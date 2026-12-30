"""What the conversions show of their progress (#1310): their label, their format, and how long their audio is.

The encoders are stand-ins on PATH: what they are asked to do is pinned in test_converter_transcode_encoding.py and
test_converter_failed_encoder.py.
"""

import stat
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from helpers.album_files import write_flac

from salmon.common.progress import Report, reporting
from salmon.converter import downconverting, transcoding


@pytest.fixture
def encoders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    for name in ("flac", "lame", "sox"):
        script = folder / name
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(folder))


def _reports(convert) -> list[Report]:
    found: list[Report] = []

    async def run() -> None:
        with reporting(found.append):
            await convert()

    anyio.run(run)
    return found


@pytest.mark.usefixtures("encoders")
def test_a_transcode_reports_its_bitrate_and_the_length_of_its_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stand-in for lame writes no MP3 to tag and rename.
    monkeypatch.setattr(transcoding, "_copy_tags", lambda *_: None)
    monkeypatch.setattr(transcoding.os, "replace", lambda *_: None)
    items = [
        transcoding.TranscodeItem(
            src=str(tmp_path / f"{n}.flac"),
            dst=str(tmp_path / f"{n}.mp3"),
            tags={},
            flac_obj=SimpleNamespace(info=SimpleNamespace(sample_rate=44100, length=length)),  # type: ignore[arg-type]
        )
        for n, length in ((1, 180.5), (2, 60.5))
    ]

    found = _reports(lambda: transcoding._transcode_audio_files(items, "V0"))

    assert found[0].label == "Transcoding to V0"
    finished = found[-1].finished
    assert finished is not None
    assert (finished.format, finished.files, finished.audio) == ("V0", 2, 241)


@pytest.mark.usefixtures("encoders")
@pytest.mark.parametrize(
    ("bit_depth", "rates", "label"),
    [(16, (44100, 44100), "16-bit"), (24, (96000, 96000), "24-bit 96 kHz"), (24, (88200, 96000), "24-bit")],
)
def test_a_downconversion_reports_its_target_and_the_length_of_its_tracks(
    tmp_path: Path, bit_depth: downconverting.BitDepth, rates: tuple[int, ...], label: str
) -> None:
    items = [
        downconverting.ConvertItem(
            src=str(tmp_path / f"{n}.flac"),
            dst=str(tmp_path / "out" / f"{n}.flac"),
            sample_rate=192000,
            target_rate=rate,
            duration=100,
        )
        for n, rate in enumerate(rates)
    ]

    found = _reports(lambda: downconverting._convert_audio_files(items, bit_depth))

    assert found[0].label == f"Converting to {label}"
    finished = found[-1].finished
    assert finished is not None
    assert (finished.format, finished.files, finished.audio) == (label, 2, 200)


def test_a_downconversions_lengths_are_not_rounded(tmp_path: Path) -> None:
    # A hidden track under a second long was 0 s, which is an unknown length: the album then showed no speed at all.
    write_flac(tmp_path / "01.flac", bits=24, rate=96000, samples=67_200)
    write_flac(tmp_path / "02.flac", bits=24, rate=96000, samples=240_000)

    items = downconverting._collect_convert_items(str(tmp_path), str(tmp_path / "out"), None)

    assert [item.duration for item in items] == pytest.approx([0.7, 2.5], abs=0.01)
