"""Comparing the user's CD rip with the group's CD FLACs' logs before an upload (#1228)."""

from pathlib import Path

import pytest
from helpers.rip_logs import eac_log

from salmon.uploader.log_dupe_check import read_album_rip

DISC_1 = [13499, 31499]
DISC_2 = [20000, 41000]


def _flacs(folder: Path, count: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(1, count + 1):
        (folder / f"{number:02} Track.flac").write_bytes(b"")


def test_two_disc_logs_are_two_discs(tmp_path: Path) -> None:
    for disc, ends in (("CD1", DISC_1), ("CD2", DISC_2)):
        _flacs(tmp_path / disc, 2)
        (tmp_path / disc / "rip.log").write_text(eac_log(ends, [0.9, 0.9]))
    read = read_album_rip(str(tmp_path))
    assert read is not None
    rip, flacs = read
    assert sorted([track.end_sector for track in disc.tracks] for disc in rip.discs) == [DISC_1, DISC_2]
    assert flacs == 4


def test_a_log_that_is_not_a_rip_log_is_left_out_with_a_line(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "rip.log").write_text(eac_log(DISC_1, [0.9, 0.9]))
    (tmp_path / "foobar.log").write_text("Playback started.\nPlayback stopped.\n")
    read = read_album_rip(str(tmp_path))
    assert read is not None
    assert len(read[0].discs) == 1
    assert "foobar.log" in capsys.readouterr().out


def test_an_album_without_a_readable_log_reads_to_none(tmp_path: Path) -> None:
    _flacs(tmp_path, 2)
    (tmp_path / "foobar.log").write_text("Playback started.\n")
    assert read_album_rip(str(tmp_path)) is None
