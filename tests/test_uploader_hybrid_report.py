"""The approval report OPS gets for a hybrid WEB torrent: one whose files differ in bit depth or sample rate.

Decided from each uploaded folder's own files, so an MP3 transcode of a hybrid FLAC is reported only when its own
files differ. The runs go against the local fake tracker of helpers.uploader_dry_run, never a real one.
"""

import importlib
import os
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import asyncclick as click
import pytest
from helpers.album_files import write_flac
from helpers.uploader_dry_run import (
    FIRST_TORRENT_ID,
    METADATA,
    RLS_DATA,
    _lossy_with_spectrals,
    _returning,
    _returning_async,
    _run_up,
    _track,
)
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from torf import Torrent

import salmon.trackers
from salmon import cfg, dryrun
from salmon.converter import downconverting
from salmon.errors import RequestError, UnknownOutcomeError, UploadError
from salmon.placement import PlacedFolders
from salmon.tagger import audio_info
from salmon.trackers.base import BaseGazelleApi, TagRules
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader import conversion_upload, hybrid_report, spectrals
from salmon.uploader.hybrid_report import approval_comment, hybrid_web_note
from salmon.uploader.seedbox import UploadManager

# Not `from salmon.uploader import upload`: that is the function salmon.uploader defines, which hides the module.
upload = importlib.import_module("salmon.uploader.upload")

# Covers and spectrals go to the fake image host.
pytestmark = pytest.mark.usefixtures("image_uploads")

HEAD = "Hybrid WEB release: the store delivers it at more than one bit depth or sample rate. This torrent's files:"


def _info(*files: tuple[str, int | None, int]) -> dict[str, dict[str, Any]]:
    """Audio info as gather_audio_info gives it: (file, bit depth, sample rate) each."""
    return {
        name: {"precision": bits, "sample rate": rate, "channels": 2, "bit rate": 1_000_000, "duration": 60}
        for name, bits, rate in files
    }


HYBRID = _info(("01 - one.flac", 24, 48000), ("02 - two.flac", 24, 96000), ("03 - three.flac", 24, 48000))


def test_a_hybrid_web_release_gets_the_note_on_ops() -> None:
    assert hybrid_web_note(OpsApi.TAG_RULES, "WEB", HYBRID) == (
        f"{HEAD}\n24 bit / 96 kHz: 02 - two.flac\n24 bit / 48 kHz: 01 - one.flac, 03 - three.flac"
    )


@pytest.mark.parametrize(
    ("rules", "source", "info"),
    [
        (RedApi.TAG_RULES, "WEB", HYBRID),
        (TagRules(), "WEB", HYBRID),
        (OpsApi.TAG_RULES, "CD", HYBRID),
        (OpsApi.TAG_RULES, None, HYBRID),
        (OpsApi.TAG_RULES, "WEB", _info(("01 - one.flac", 24, 96000), ("02 - two.flac", 24, 96000))),
        (OpsApi.TAG_RULES, "WEB", {}),
    ],
    ids=["red", "rules-not-known", "cd", "no-source", "one-resolution", "no-files"],
)
def test_no_note(rules: TagRules, source: str | None, info: dict[str, dict[str, Any]]) -> None:
    assert hybrid_web_note(rules, source, info) is None


def test_bit_depths_alone_make_a_hybrid() -> None:
    info = _info(("01 - one.flac", 16, 44100), ("02 - two.flac", 24, 44100))

    assert hybrid_web_note(OpsApi.TAG_RULES, "WEB", info) == (
        f"{HEAD}\n24 bit / 44.1 kHz: 02 - two.flac\n16 bit / 44.1 kHz: 01 - one.flac"
    )


def test_an_mp3_hybrid_lists_rates_alone() -> None:
    info = _info(("01 - one.mp3", None, 44100), ("02 - two.mp3", None, 48000))

    assert hybrid_web_note(OpsApi.TAG_RULES, "WEB", info) == f"{HEAD}\n48 kHz: 02 - two.mp3\n44.1 kHz: 01 - one.mp3"


def test_the_note_comes_before_the_lossy_comment() -> None:
    assert approval_comment("note", "lossy") == "note\n\nlossy"
    assert approval_comment("note", None) == "note"
    assert approval_comment(None, "lossy") == "lossy"
    assert approval_comment(None, None) == ""


def _upload_and_report(monkeypatch, *, hybrid_note: str | None, lossy_master: bool, lossy_comment: str | None = None):
    """upload_and_report with the upload and the seeding stubbed. Returns each report it filed: its comment, and
    whether it was for a hybrid alone."""
    reports: list[tuple[str | None, bool]] = []

    async def report_lossy_master(
        _site, _torrent_id, _urls, _ids, _source, comment, source_url=None, *, hybrid_alone=False
    ) -> None:
        reports.append((comment, hybrid_alone))

    monkeypatch.setattr(upload, "report_lossy_master", report_lossy_master)
    anyio.run(_call(monkeypatch, hybrid_note=hybrid_note, lossy_master=lossy_master, lossy_comment=lossy_comment))
    return reports


def _call(monkeypatch, *, hybrid_note: str | None, lossy_master: bool, lossy_comment: str | None = None):
    """upload_and_report on OPS, its upload and seeding stubbed, ready to run."""
    monkeypatch.setattr(upload, "prepare_and_upload", _returning_async((7, 5, "x.torrent", None)))
    monkeypatch.setattr(upload, "finish_upload", lambda *_args, **_kwargs: "url")
    return partial(
        upload.upload_and_report,
        # No report_lossy_master on it: a report sent to it would fail the test.
        SimpleNamespace(site_string="OPS"),
        "Album",
        5,
        {"format": "FLAC"},
        None,
        {},
        False,
        lossy_master,
        None,
        None,
        lossy_comment,
        None,
        None,
        UploadManager(),
        source="WEB",
        hybrid_note=hybrid_note,
    )


NOTE = f"{HEAD}\n24 bit / 96 kHz: 02.flac\n24 bit / 48 kHz: 01.flac"


@pytest.mark.parametrize(
    ("hybrid_note", "lossy_master", "reports"),
    [
        (NOTE, False, [(NOTE, True)]),
        (NOTE, True, [(f"{NOTE}\n\nlossy", False)]),
        (None, True, [("lossy", False)]),
        (None, False, []),
    ],
    ids=["hybrid", "hybrid-lossy", "lossy", "neither"],
)
def test_upload_and_report_files_one_report_for_both_reasons(
    monkeypatch, hybrid_note: str | None, lossy_master: bool, reports: list[tuple[str, bool]]
) -> None:
    filed = _upload_and_report(monkeypatch, hybrid_note=hybrid_note, lossy_master=lossy_master, lossy_comment="lossy")

    assert filed == reports


@pytest.mark.parametrize("hybrid_note", [NOTE, None], ids=["hybrid-lossy", "lossy"])
def test_a_lossy_master_without_a_comment_is_not_a_hybrid_alone(monkeypatch, hybrid_note: str | None) -> None:
    filed = _upload_and_report(monkeypatch, hybrid_note=hybrid_note, lossy_master=True, lossy_comment="")

    assert [alone for _comment, alone in filed] == [False]


PERMALINK = "https://tracker.test/torrents.php?torrentid=7"
SENT_ALONE = (
    "\nReported upload to OPS as a hybrid WEB release, as its rules ask. This does not mean the audio is lossy.\n"
)


def _outcome(capsys, outcome: str, **kwargs: Any) -> str:
    """What report_lossy_master prints for this outcome of a report, on a fake OPS."""

    async def send(_torrent_id: int, _comment: str, _source: str) -> bool:
        if outcome == "refused":
            raise RequestError("no")
        if outcome == "unknown":
            raise UnknownOutcomeError("no answer")
        return True

    site = SimpleNamespace(
        site_string="OPS",
        site_code="OPS",
        base_url="https://tracker.test",
        has_session_cookie=outcome != "no-cookie",
        report_lossy_master=send,
    )
    report = partial(
        spectrals.report_lossy_master,
        cast("BaseGazelleApi", cast("object", site)),
        7,
        None,
        None,
        "WEB",
        NOTE,
        **kwargs,
    )
    if outcome == "dry-run":
        with dryrun.mode():
            anyio.run(report)
    else:
        anyio.run(report)
    return click.unstyle(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("outcome", "line"),
    [
        ("sent", SENT_ALONE),
        ("dry-run", "not reporting the torrent to OPS as a hybrid WEB release. The report:\n"),
        ("no-cookie", f"\nNo hybrid WEB approval report was sent for {PERMALINK}: "),
        ("refused", f"\nOPS did not take the hybrid WEB approval report for {PERMALINK} (no). Report it by hand"),
        ("unknown", "\nCould not tell whether OPS took the hybrid WEB approval report (no answer): it may have"),
    ],
)
def test_the_lines_about_a_report_for_a_hybrid_alone(capsys, outcome: str, line: str) -> None:
    printed = _outcome(capsys, outcome, hybrid_alone=True)

    assert line in printed
    assert "lossy master" not in printed.lower()


@pytest.mark.parametrize(
    ("outcome", "line"),
    [
        ("sent", "\nReported upload for Lossy Master/WEB Approval Request.\n"),
        ("dry-run", "not reporting the torrent to OPS for lossy master approval. The report:\n"),
        ("no-cookie", f"\nNo lossy master report was sent for {PERMALINK}: "),
        ("refused", f"\nOPS did not take the lossy master report for {PERMALINK} (no). Report it by hand"),
        ("unknown", "\nCould not tell whether OPS took the lossy master report (no answer): it may have"),
    ],
)
def test_the_lines_about_a_lossy_masters_report_are_unchanged(capsys, outcome: str, line: str) -> None:
    printed = _outcome(capsys, outcome)

    assert line in printed
    assert "hybrid WEB release." not in printed and "hybrid WEB approval" not in printed


def test_a_dry_run_prints_the_note_and_sends_nothing(monkeypatch, capsys) -> None:
    with dryrun.mode():
        anyio.run(_call(monkeypatch, hybrid_note=NOTE, lossy_master=False))

    printed = capsys.readouterr().out
    assert "not reporting the torrent to OPS" in printed
    assert "  24 bit / 96 kHz: 02.flac" in printed


# A whole run, RED then OPS


@pytest.fixture
def dirs(monkeypatch, tmp_path) -> tuple[Path, Path]:
    """A download_directory and a dot_torrents_dir, configured."""
    downloads, torrents = tmp_path / "downloads", tmp_path / "torrents"
    downloads.mkdir()
    torrents.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(downloads))
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    return downloads, torrents


def _album(folder: Path, *formats: tuple[int, int]) -> Path:
    """The album of helpers.uploader_dry_run (two tracks and a cover), its FLACs at these (bit depth, sample rate)."""
    for (bits, rate), name, title in zip(formats, ("01 - one.flac", "02 - two.flac"), ("One", "Two"), strict=True):
        write_flac(folder / name, bits=bits, rate=rate, title=title, artist="Artist", year="2020")
    (folder / "cover.jpg").write_bytes(b"jpeg")
    return folder


def _reading(mp3_rates: tuple[int, int]):
    """gather_audio_info for the run: a FLAC folder's real files; the fake transcodes' MP3s (made-up bytes, which
    mutagen cannot read) at the rates LAME gives these FLACs."""

    def gather_audio_info(path: str) -> dict[str, dict[str, Any]]:
        mp3s = sorted(name for name in os.listdir(path) if name.endswith(".mp3"))
        if mp3s:
            return _info(*((name, None, rate) for name, rate in zip(mp3s, mp3_rates, strict=True)))
        return audio_info.gather_audio_info(path)

    return gather_audio_info


def _reports(run) -> list[tuple[str, str, str, str]]:
    """Each report the run filed: its torrent's tracker, format and bitrate, as uploaded, and the report's text."""
    uploads = [dict(sent.fields) for sent in run.tracker.sent if sent.query.get("action") == "upload"]
    reports = []
    for sent in run.tracker.sent:
        if sent.path == "/reportsv2.php":
            fields = uploads[int(dict(sent.fields)["torrentid"]) - FIRST_TORRENT_ID]
            tracker = str(Torrent.read_stream(fields["file_input"][1]).source)
            reports.append((tracker, fields["format"], fields["bitrate"], dict(sent.fields)["extra"]))
    return reports


def _uploaded(run) -> list[tuple[str, str, str]]:
    """Each torrent the run uploaded: its tracker, format and bitrate."""
    uploads = [dict(sent.fields) for sent in run.tracker.sent if sent.query.get("action") == "upload"]
    return [
        (str(Torrent.read_stream(fields["file_input"][1]).source), fields["format"], fields["bitrate"])
        for fields in uploads
    ]


@pytest.mark.parametrize(
    ("formats", "mp3_rates", "reported"),
    [
        # LAME brings 96 kHz down to 48: the MP3s are all at 48 kHz, so only the FLAC is a hybrid. (Its bitrate is
        # the harness's release data, which says Lossless whatever the files.)
        (((24, 48000), (24, 96000)), (48000, 48000), [("OPS", "FLAC", "Lossless")]),
        # 16-bit at two rates: no lossless conversion, and the MP3s keep both rates.
        (
            ((16, 44100), (16, 48000)),
            (44100, 48000),
            [("OPS", "FLAC", "Lossless"), ("OPS", "MP3", "320"), ("OPS", "MP3", "V0 (VBR)")],
        ),
    ],
    ids=["24-48-96", "16-44.1-48"],
)
def test_each_hybrid_torrent_up_on_ops_is_reported_with_its_files(
    monkeypatch, tmp_path, dirs, formats, mp3_rates, reported
) -> None:
    _downloads, torrents = dirs

    run = _run_up(
        monkeypatch,
        _album(tmp_path / "Album", *formats),
        torrents,
        check_spectrals=_returning_async((False, None)),
        gather_audio_info=_reading(mp3_rates),
    )

    assert run.result.exit_code == 0, run.result.output
    reports = _reports(run)
    assert [report[:3] for report in reports] == reported
    assert all(text.startswith(f"{HEAD}\n") for *_torrent, text in reports)


async def _spectrals_not_lossy(path: str, *args: Any, **kwargs: Any) -> tuple[bool, dict[int, str]]:
    """Stands in for check_spectrals: track 1's spectrals go in, and the release is not a lossy master."""
    _lossy, ids = await _lossy_with_spectrals(path, *args, **kwargs)
    return False, ids


@pytest.mark.parametrize(
    ("check", "answers", "reported", "said_alone"),
    [
        # A lossy master: the FLAC's one report carries the note, then the lossy report. Its MP3s, all at 48 kHz,
        # are reported as lossy masters only.
        (_lossy_with_spectrals, "\n\n", [("FLAC", True), ("MP3", False), ("MP3", False)], 0),
        # Not a lossy master: the note goes alone, once.
        (_returning_async((False, None)), "\n", [("FLAC", True)], 1),
        # The same, with spectrals for its description: the report goes at the check's end.
        (_spectrals_not_lossy, "\n", [("FLAC", True)], 1),
    ],
    ids=["lossy-master", "not-lossy", "not-lossy-with-spectrals"],
)
def test_with_the_spectrals_checked_after_the_upload_the_torrent_gets_one_report(
    monkeypatch, tmp_path, dirs, check, answers, reported, said_alone: int
) -> None:
    _downloads, torrents = dirs
    monkeypatch.setattr(salmon.trackers, "tracker_list", ["OPS"])
    monkeypatch.setattr(spectrals, "check_spectrals", check)
    monkeypatch.setattr(BaseGazelleApi, "append_to_torrent_description", _returning_async())

    async def urls_for(_uploads, _tracker: str, _ids: object) -> dict[int, list[str]]:
        return {1: ["https://images.test/1.png", "https://images.test/1z.png"]}

    monkeypatch.setattr(spectrals.SpectralUploads, "urls_for", urls_for)

    # A new group on OPS, then no comment for the lossy master report.
    run = _run_up(
        monkeypatch,
        _album(tmp_path / "Album", (24, 48000), (24, 96000)),
        torrents,
        args=("-a",),
        input=answers,
        trackers=("OPS",),
        gather_audio_info=_reading((48000, 48000)),
    )

    assert run.result.exit_code == 0, run.result.output
    assert [(format, text.startswith(f"{HEAD}\n")) for _site, format, _bitrate, text in _reports(run)] == reported
    output = click.unstyle(run.result.output)
    assert output.count(SENT_ALONE) == said_alone
    assert output.count("Reported upload for Lossy Master/WEB Approval Request.") == len(reported) - said_alone


@pytest.mark.parametrize(
    ("check", "reports", "printed"),
    [
        # The user files the lossy report by hand once the spectrals are up: the notes go in it, not in reports now.
        (_lossy_with_spectrals, 0, 3),
        # No lossy report is wanted: each note goes in a report of its own, which needs no spectrals.
        (_spectrals_not_lossy, 3, 0),
    ],
    ids=["lossy-master", "not-lossy"],
)
def test_when_the_spectrals_fail_after_the_upload_a_lossy_masters_notes_wait_for_the_report_by_hand(
    monkeypatch, tmp_path, dirs, check, reports: int, printed: int
) -> None:
    _downloads, torrents = dirs
    monkeypatch.setattr(salmon.trackers, "tracker_list", ["OPS"])
    monkeypatch.setattr(spectrals, "check_spectrals", check)

    async def host_down(_uploads, _tracker: str, _ids: object) -> None:
        raise spectrals.SpectralsNotUploaded("the host")

    monkeypatch.setattr(spectrals.SpectralUploads, "urls_for", host_down)

    # A new group on OPS, no comment for a lossy master report, then no to sending it without spectrals.
    run = _run_up(
        monkeypatch,
        _album(tmp_path / "Album", (16, 44100), (16, 48000)),
        torrents,
        args=("-a",),
        input="\n\n\n",
        trackers=("OPS",),
        gather_audio_info=_reading((44100, 48000)),
    )

    assert run.result.exit_code == 0, run.result.output
    assert _uploaded(run) == [("OPS", "FLAC", "Lossless"), ("OPS", "MP3", "320"), ("OPS", "MP3", "V0 (VBR)")]
    assert [text.startswith(f"{HEAD}\n") for *_torrent, text in _reports(run)] == [True] * reports
    output = click.unstyle(run.result.output)
    assert output.count(f"put this in the report you file by hand:\n{HEAD}\n") == printed
    assert output.count(SENT_ALONE) == reports


def test_a_conversion_whose_files_cannot_be_read_is_not_uploaded_and_the_others_go_up(
    monkeypatch, tmp_path, dirs
) -> None:
    _downloads, torrents = dirs
    reading = _reading((44100, 48000))

    def gather_audio_info(path: str) -> dict[str, dict[str, Any]]:
        if path.endswith("[320]"):
            raise UploadError("Could not read audio file: 01. one.mp3")
        return reading(path)

    run = _run_up(
        monkeypatch,
        _album(tmp_path / "Album", (16, 44100), (16, 48000)),
        torrents,
        input="\n",
        trackers=("OPS",),
        check_spectrals=_returning_async((False, None)),
        gather_audio_info=gather_audio_info,
    )

    assert "Traceback" not in run.result.output
    assert "(Could not read audio file: 01. one.mp3): not uploading it." in run.result.output
    assert _uploaded(run) == [("OPS", "FLAC", "Lossless"), ("OPS", "MP3", "V0 (VBR)")]
    assert [report[:3] for report in _reports(run)] == _uploaded(run)


@pytest.mark.parametrize("fails", [False, True], ids=["up", "upload-fails"])
def test_a_held_note_is_printed_only_once_its_conversion_is_up(monkeypatch, capsys, tmp_path, fails: bool) -> None:
    async def transcode_folder(path: str, bitrate: str, *_args: Any, **_kwargs: Any) -> str:
        folder = tmp_path / f"Album [{bitrate}]"
        folder.mkdir()
        for name in ("01.mp3", "02.mp3"):
            (folder / name).write_bytes(b"mp3")
        return str(folder)

    async def upload_and_report(*_args: Any, hybrid_note: str | None, **_kwargs: Any):
        assert hybrid_note is None  # Held: no report goes with the upload.
        if fails:
            raise RequestError("the tracker refused the upload")
        return 2, 5, "", None, "https://tracker.test/torrents.php?torrentid=2"

    monkeypatch.setattr(conversion_upload, "transcode_folder", transcode_folder)
    monkeypatch.setattr(conversion_upload, "upload_and_report", upload_and_report)
    monkeypatch.setattr(conversion_upload, "check_folder_structure", _returning_async())
    monkeypatch.setattr(conversion_upload, "generate_t_description", lambda *_args, **_kwargs: "desc")
    monkeypatch.setattr(
        hybrid_report, "gather_audio_info", lambda _path: _info(("01.mp3", None, 44100), ("02.mp3", None, 48000))
    )
    run = conversion_upload.execute_downconversion_tasks(
        [{"name": "MP3 320", "action": "transcode", "encoding": "320"}],
        str(tmp_path / "Album"),
        OpsApi(),
        5,
        {"scene": False},
        None,
        {},
        True,
        True,
        None,
        None,
        None,
        None,
        None,
        cast("UploadManager", cast("object", None)),
        "WEB",
        "https://tracker.test/torrents.php?torrentid=1",
        placed=PlacedFolders(),
        reports_held=True,
    )

    if fails:
        with pytest.raises(RequestError):
            anyio.run(lambda: run)
    else:
        anyio.run(lambda: run)
    printed = click.unstyle(capsys.readouterr().out)
    assert printed.count(f"put this in the report you file by hand:\n{HEAD}\n") == (0 if fails else 1)


# Conversions by tier (#1282)


def test_on_ops_a_hybrid_web_release_and_its_hybrid_conversion_are_each_reported(monkeypatch, tmp_path, dirs) -> None:
    _downloads, torrents = dirs
    album = tmp_path / "Album"
    formats = {"one": 88200, "two": 96000, "three": 192000}
    for number, (title, rate) in enumerate(formats.items(), 1):
        write_flac(album / f"0{number} - {title}.flac", bits=24, rate=rate, title=title, artist="Artist", year="2020")
    (album / "cover.jpg").write_bytes(b"jpeg")
    tracks = {
        f"0{number}. {title}.flac": {**_track(number, title), "precision": 24, "sample rate": rate}
        for number, (title, rate) in enumerate(formats.items(), 1)
    }

    async def sox(items: list[Any], bit_depth: int) -> None:
        for item in items:
            write_flac(Path(item.dst), bits=bit_depth, rate=item.target_rate, title="t", artist="Artist")

    metadata = {**METADATA, "encoding": "24bit Lossless"}
    monkeypatch.setattr(salmon.trackers, "tracker_list", ["OPS"])
    monkeypatch.setattr(cfg.upload, "conversions", ["24bit", "16bit"])
    monkeypatch.setattr(downconverting, "_convert_audio_files", sox)
    run = _run_up(
        monkeypatch,
        album,
        torrents,
        input="\n",
        trackers=("OPS",),
        check_spectrals=_returning_async((False, None)),
        gather_audio_info=audio_info.gather_audio_info,
        construct_rls_data=_returning_async({**RLS_DATA, "encoding": "24bit Lossless", "source": "WEB"}),
        get_metadata=_returning_async((metadata, None)),
        review_metadata_with_ai=_returning_async(metadata),
        concat_track_data=_returning(tracks),
    )

    assert run.result.exit_code == 0, run.result.output
    # The fake group holds a 16-bit WEB FLAC in this edition: the 16-bit conversion, all at 48 kHz and so named
    # without "(hybrid)", is a dupe risk and not made.
    assert "DUPE RISK: this edition already has 16bit 48.0 kHz;" in run.result.output
    assert _uploaded(run) == [("OPS", "FLAC", "24bit Lossless"), ("OPS", "FLAC", "24bit Lossless")]
    # The FLAC and its 24-bit conversion differ in rate: one report each, listing their own files.
    flac, hybrid = (text for *_torrent, text in _reports(run))
    assert flac.startswith(f"{HEAD}\n24 bit / 192 kHz: 03. three.flac\n24 bit / 96 kHz: 02. two.flac\n")
    assert hybrid.startswith(
        f"{HEAD}\n24 bit / 96 kHz: 02. two.flac, 03. three.flac\n24 bit / 88.2 kHz: 01. one.flac\n"
    )
    uploads = [dict(sent.fields) for sent in run.tracker.sent if sent.query.get("action") == "upload"]
    # The conversion's own files: the faked FLACs hold no audio, so no length.
    assert uploads[1]["release_desc"].startswith(
        "Encode Specifics: 24 bit 96.0 kHz\n01. one [i](0:00)[/i] [24 bit / 88.2 kHz]\n"
        "02. two [i](0:00)[/i] [24 bit / 96.0 kHz]\n03. three [i](0:00)[/i] [24 bit / 96.0 kHz]\n\n[b]Source:[/b] "
    )
    output = click.unstyle(run.result.output)
    assert (
        "Processing: 24bit 96.0 kHz (hybrid)\n"
        "  already at 88.2 kHz, left as it is: 01. one.flac\n"
        "  already at 96 kHz, left as it is: 02. two.flac\n"
        "  192 kHz to 96 kHz, its own family's rate in the 88.2/96 kHz tier: 03. three.flac\n"
    ) in output
