"""cross-upload and same-tracker conversions of a hybrid WEB release: OPS's approval report, in the plan and its
request count, and after each upload whose files differ in bit depth or sample rate.

The runs go against the local fake trackers of helpers.cross_upload, never a real one.
"""

import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from helpers.cross_upload import (
    FOLDER,
    TORRENT_ID,
    FakeTracker,
    Run,
    _album,
    _cross_upload,
    _write_flac,
)
from test_cross_upload import (
    _red_album,
    _red_fixture_answer,
    _source_has,
    _within_the_plans_bound,
    settings,  # noqa: F401 (an autouse fixture)
)
from test_cross_upload_same_tracker import _holding, _same_tracker

from salmon import cfg
from salmon.cross_upload import SPECTRALS_COMMENT
from salmon.trackers.ops import OpsApi

HEAD = "Hybrid WEB release: the store delivers it at more than one bit depth or sample rate. This torrent's files:"
RED_WEB = "red-torrent-web-lossy-web-approved.json"
WHY = "(OPS asks for one for every hybrid WEB release; it does not mean the audio is lossy)"
SENT = f"a hybrid WEB release: an approval report goes to OPS after the upload {WHY}"
SENT_ALONE = "Reported upload to OPS as a hybrid WEB release, as its rules ask. This does not mean the audio is lossy."
SENT_LOSSY = "Reported upload for Lossy Master/WEB Approval Request."


@pytest.fixture
def dirs(monkeypatch, tmp_path) -> SimpleNamespace:
    """A download_directory, a dot_torrents_dir and a library, configured."""
    paths = SimpleNamespace(
        downloads=tmp_path / "downloads", torrents=tmp_path / "torrents", library=tmp_path / "library"
    )
    for folder in vars(paths).values():
        folder.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(paths.downloads))
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [str(paths.library)])
    return paths


def _red_hybrid(dirs) -> tuple[Path, str]:
    """RED's WEB FLAC on disk, its first track at 48 kHz, the others at 44.1 kHz. Returns its folder and the note."""
    album = _red_album(RED_WEB, dirs.downloads)
    first, *others = sorted(path.name for path in album.glob("*.flac"))
    _write_flac(album / first, rate=48000, title="One", artist="Artist")
    return album, f"{HEAD}\n16 bit / 48 kHz: {first}\n16 bit / 44.1 kHz: {', '.join(others)}"


def _red_to_ops(monkeypatch, dirs, album: Path, *, approved: bool) -> Run:
    """Cross-upload RED's WEB FLAC at album to OPS, approved as lossy WEB on RED or not."""

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_red_fixture_answer(RED_WEB))(source, target)
        source.torrents[TORRENT_ID]["torrent"].update(lossyWebApproved=approved)

    return _cross_upload(
        monkeypatch, dirs, [str(TORRENT_ID), "-yyy"], input="\n", source="RED", target="OPS", prepare=prepare
    )


def _posts(run: Run) -> list[str]:
    return [sent.step for sent in run.target.posts()]


def test_a_hybrid_web_flac_cross_uploaded_to_ops_is_reported_once_with_its_files(monkeypatch, dirs) -> None:
    album, note = _red_hybrid(dirs)

    run = _red_to_ops(monkeypatch, dirs, album, approved=False)

    assert run.result.exit_code == 0, run.output
    assert f"   {SENT}\n" in run.output
    assert SENT_ALONE in run.output
    assert SENT_LOSSY not in run.output
    assert _posts(run) == ["POST ajax.php?action=upload", "POST reportsv2.php?action=takereport"]
    (report,) = run.target.reports()
    assert report.fields["type"] == ["lossyapproval"]
    assert report.fields["extra"][0].rstrip() == note
    assert "and 2 POST to OPS" in run.output
    assert _within_the_plans_bound(run, "OPS")


def test_a_lossy_approved_hybrid_gets_one_report_with_the_note_first(monkeypatch, dirs) -> None:
    album, note = _red_hybrid(dirs)

    run = _red_to_ops(monkeypatch, dirs, album, approved=True)

    assert run.result.exit_code == 0, run.output
    assert _posts(run) == ["POST ajax.php?action=upload", "POST reportsv2.php?action=takereport"]
    (report,) = run.target.reports()
    assert SENT_LOSSY in run.output
    assert SENT_ALONE not in run.output
    page = f"{run.source.url}/torrents.php?torrentid={TORRENT_ID}"
    assert report.fields["extra"][0].rstrip() == f"{note}\n\n{SPECTRALS_COMMENT}\n\nApproved as lossy on RED: {page}"
    assert _within_the_plans_bound(run, "OPS")


def test_without_a_session_cookie_the_plan_says_the_report_is_printed(monkeypatch, dirs) -> None:
    album, note = _red_hybrid(dirs)
    monkeypatch.setattr(OpsApi, "has_session_cookie", property(lambda _site: False))

    run = _red_to_ops(monkeypatch, dirs, album, approved=False)

    assert run.result.exit_code == 0, run.output
    assert (
        "a hybrid WEB release: with no session cookie, no approval report is sent to OPS: it is printed after the "
        f"upload, to file by hand {WHY}"
    ) in run.output
    assert "No hybrid WEB approval report was sent for " in run.output
    assert SENT not in run.output
    assert _posts(run) == ["POST ajax.php?action=upload"]
    assert "and 1 POST to OPS" in run.output
    assert note in run.output.split("File it by hand with this text:")[1]


def test_a_release_whose_files_cannot_be_read_is_refused_before_anything_is_sent(monkeypatch, dirs) -> None:
    album, _note = _red_hybrid(dirs)
    sorted(album.glob("*.flac"))[1].write_bytes(b"not a FLAC")

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_red_fixture_answer(RED_WEB))(source, target)
        # A 24-bit FLAC: no 16-bit check reads the files first.
        source.torrents[TORRENT_ID]["torrent"].update(lossyWebApproved=False, encoding="24bit Lossless")

    run = _cross_upload(
        monkeypatch, dirs, [str(TORRENT_ID), "-yyy"], input="\n", source="RED", target="OPS", prepare=prepare
    )

    assert "Traceback" not in run.output
    assert f"{TORRENT_ID}: its files could not be read (Could not read audio file: " in run.output
    assert run.target.posts() == []


def test_red_gets_no_report_for_a_hybrid(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER, 44100, 48000)

    run = _cross_upload(
        monkeypatch, dirs, [str(TORRENT_ID), "-yyy"], input="\n", prepare=_source_has(album), red_session=True
    )

    assert run.result.exit_code == 0, run.output
    assert "hybrid" not in run.output.lower()
    assert _posts(run) == ["POST ajax.php?action=upload"]


# Conversions on the same tracker


def _mp3(rate: int) -> bytes:
    """Three silent MPEG-1 Layer III frames at 128 kbps, at 44.1 or 48 kHz."""
    header, size = {44100: (0x90, 417), 48000: (0x94, 384)}[rate]
    return (bytes([0xFF, 0xFB, header, 0x00]) + bytes(size - 4)) * 3


async def _transcode(
    path: str, bitrate: str, *_args: Any, output_dir: str | None = None, made: set[str] | None = None, **_kw: Any
) -> str:
    """Stands in for transcode_folder: MP3s at the rates LAME gives the album's 44.1 and 48 kHz FLACs."""
    new_path = Path(output_dir or os.path.dirname(path), f"{os.path.basename(path)} [{bitrate}]")
    if made is not None and not new_path.exists():
        made.add(str(new_path))
    new_path.mkdir(exist_ok=True)
    for name, rate in (("01. ALFA.mp3", 44100), ("02. BRAVO.mp3", 48000)):
        (new_path / name).write_bytes(_mp3(rate) + bitrate.encode() * 100)
    return str(new_path)


def test_a_hybrid_conversion_on_the_same_tracker_is_planned_counted_and_reported(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER, 44100, 48000)

    run = _same_tracker(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "-yyy", "--conversions", "320"],
        prepare=_holding(album),
        transcode=_transcode,
    )

    assert run.result.exit_code == 0, run.output
    assert (
        "   a hybrid WEB release: an approval report goes to OPS after the upload of each conversion whose files "
        f"differ in bit depth or sample rate {WHY}\n"
    ) in run.output
    assert re.search(r"at most \d+ GET and 2 POST to OPS", run.output), run.output
    (report,) = run.target.reports()
    assert report.fields["extra"][0].startswith(f"{HEAD}\n48 kHz: 02. BRAVO.mp3\n44.1 kHz: 01. ALFA.mp3")


# A conversion is read for its own files: one left by an earlier run, found finished by its names, can differ in rate
# where the FLAC it stands for does not, and then it is reported too.


def test_a_reused_conversion_whose_rates_differ_is_within_the_same_tracker_plans_bound(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER, 44100, 44100)

    run = _same_tracker(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "-yyy", "--conversions", "320"],
        prepare=_holding(album),
        transcode=_transcode,
    )

    assert run.result.exit_code == 0, run.output
    assert len(run.target.reports()) == 1
    # The same-tracker plan counts what is sent after it: the reads before it are not in its GETs.
    assert re.search(r"at most \d+ GET and 2 POST to OPS", run.output), run.output
    assert len(run.target.posts()) == 2


def test_a_reused_conversion_whose_rates_differ_is_within_the_cross_upload_plans_bound(monkeypatch, dirs) -> None:
    album = _red_album(RED_WEB, dirs.downloads)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_red_fixture_answer(RED_WEB))(source, target)
        source.torrents[TORRENT_ID]["torrent"].update(lossyWebApproved=False)

    run = _cross_upload(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "-yyy", "--conversions", "320"],
        input="\n",
        source="RED",
        target="OPS",
        prepare=prepare,
        transcode=_transcode,
    )

    assert run.result.exit_code == 0, run.output
    assert [report.fields["extra"][0].startswith(HEAD) for report in run.target.reports()] == [True]
    assert _within_the_plans_bound(run, "OPS")
