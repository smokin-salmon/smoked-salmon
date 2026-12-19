"""Where `salmon up` runs the user's scripts (#1225, ADR 0010), and what it does when one fails or goes too far.

The runs go against the local fake tracker and image host of helpers.uploader_dry_run, with real scripts. How a script
is run is in test_uploader_user_scripts.py.
"""

import os
import shutil
from pathlib import Path
from typing import Any

import asyncclick as click
import pytest
from helpers.uploader_dry_run import RENAMED, Run, _album, _returning_async, _run_up, _snapshot, _transcode
from helpers.user_scripts import Script, configure
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see images)
)
from test_uploader_only_missing import WEB_V0, TwoSites, _uploads
from test_uploader_reviewed_edition import WEB_320, WEB_FLAC, _tags_release, _up
from torf import Torrent

import salmon.uploader
from salmon import cfg
from salmon.tagger.folderstructure import check_folder_structure
from salmon.uploader.spectrals import SpectralUploads

# Covers and spectrals go to the fake image host.
pytestmark = pytest.mark.usefixtures("image_uploads")


@pytest.fixture
def dirs(monkeypatch, tmp_path) -> tuple[Path, Path, Path]:
    """A library, a download_directory and a dot_torrents_dir, configured."""
    library, downloads, torrents = tmp_path / "library", tmp_path / "downloads", tmp_path / "torrents"
    for folder in (library, downloads, torrents):
        folder.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(downloads))
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [str(library)])
    return library, downloads, torrents


@pytest.fixture
def images(image_uploads) -> list[tuple[str, str]]:  # noqa: F811
    """The (file name, URL) of each image uploaded."""
    return image_uploads


ADD_A_FILE = "(folder / 'mine.txt').write_text('mine')\n"


def _torrents(run: Run) -> list[tuple[str, list[str]]]:
    """Each torrent uploaded, in order: its folder, and the files in it."""
    torrents = []
    for sent in run.tracker.sent:
        content = dict(sent.fields).get("file_input")
        if content is not None:
            torrent = Torrent.read_stream(content[1])
            torrents.append((str(torrent.name), sorted("/".join(file.parts[1:]) for file in torrent.files)))
    return torrents


def _posts(run: Run) -> list[str]:
    return [sent.path for sent in run.tracker.not_gets()]


# pre_upload


def test_pre_upload_runs_once_before_the_files_are_read_and_its_changes_go_up(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_upload=script.command)
    read: list[bool] = []

    def gather_audio_info(path: str) -> dict[str, Any]:
        # The album's reads; OPS's transcodes are read too (for their approval report), and hold no copy of the file.
        if not any(name.endswith(".mp3") for name in os.listdir(path)):
            read.append(Path(path, "mine.txt").exists())
        return {}

    run = _run_up(monkeypatch, album, torrents, gather_audio_info=gather_audio_info)

    assert run.result.exit_code == 0, run.result.output
    assert [ran["argv"][-1] for ran in script.runs] == [str(album)]
    assert script.runs[0]["files"] == ["01 - one.flac", "02 - two.flac", "cover.jpg"]
    assert script.runs[0]["env"]["SALMON_SOURCE"] == "WEB"
    assert read and all(read)
    uploaded = _torrents(run)
    assert [name for name, _files in uploaded].count(RENAMED) == 2  # RED's and OPS's
    assert all("mine.txt" in files for name, files in uploaded if name == RENAMED)


def test_a_failed_pre_upload_sends_nothing(monkeypatch, dirs, images) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", "sys.exit(1)")
    configure(monkeypatch, pre_upload=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents)

    assert "pre_upload failed: it exited with code 1." in str(run.result.exception)
    assert run.tracker.sent == []
    assert images == []


def test_pre_upload_works_on_the_copy_of_a_library_album(monkeypatch, dirs) -> None:
    library, downloads, torrents = dirs
    album = _album(library / "Artist" / "Album")
    before = _snapshot(album)
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_upload=script.command)

    run = _run_up(monkeypatch, album, torrents)

    assert run.result.exit_code == 0, run.result.output
    assert _snapshot(album) == before
    (ran,) = script.runs
    assert Path(ran["argv"][-1]).is_relative_to(downloads)
    assert "mine.txt" in dict(_torrents(run))[RENAMED]


def test_a_track_of_spectral_url_gone_since_pre_upload_stops_the_run(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", "(folder / '02 - two.flac').unlink()")
    configure(monkeypatch, pre_upload=script.command)

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=("--spectral-url", "2=https://files.catbox.moe/abc123.png"),
    )

    assert "--spectral-url: track 2 is not the file it was" in str(run.result.exception)
    assert _posts(run) == []


@pytest.mark.parametrize("stage", ["pre_upload", "pre_torrent"])
def test_a_missing_program_stops_the_run_before_it_asks_or_sends_anything(monkeypatch, dirs, stage: str) -> None:
    _library, downloads, torrents = dirs
    configure(monkeypatch, **{stage: [str(downloads / "missing.py")]})
    asked: list[Any] = []

    async def confirm_group_upload(*args: Any) -> None:
        asked.append(args)

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=("-g", "55"),
        confirm_group_upload=confirm_group_upload,
    )

    assert f"upload.scripts.{stage}" in str(run.result.exception)
    assert run.tracker.sent == asked == []


def test_a_scene_release_runs_no_script_and_needs_no_program(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py")
    configure(monkeypatch, pre_upload=script.command, pre_torrent=[str(downloads / "missing.py")])
    metadata = {"scene": True}

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=("--scene",),
        review_metadata_with_ai=_scene_review(metadata),
    )

    assert run.result.exit_code == 0, run.result.output
    assert script.runs == []
    assert "Not running pre_upload: this is a scene release" in run.result.output


# pre_torrent, on the album

ALBUM_ONLY = ("--conversions", "none")
FINAL_FILES = ["01. one.flac", "02. two.flac", "cover.jpg"]


def test_pre_torrent_runs_once_on_the_final_album_and_its_files_go_up_everywhere(
    monkeypatch,
    dirs,
    images,
) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents, args=ALBUM_ONLY)

    assert run.result.exit_code == 0, run.result.output
    (ran,) = script.runs
    assert ran["argv"] == [str(downloads / RENAMED)]
    # The names the review gave the tracks, and salmon's own spectrals out of the way: they are in no torrent.
    assert ran["files"] == FINAL_FILES
    told = {name: ran["env"].get(f"SALMON_{name}") for name in ("STAGE", "SOURCE", "FORMAT", "ENCODING", "CONVERSION")}
    assert told == {
        "STAGE": "pre_torrent",
        "SOURCE": "WEB",
        "FORMAT": "FLAC",
        "ENCODING": "Lossless",
        "CONVERSION": None,
    }
    assert _torrents(run) == [(RENAMED, [*FINAL_FILES, "mine.txt"])] * 2  # RED's and OPS's
    assert {name for name, _url in images} == {"cover.jpg", "01 Full.png", "01 Zoom.png"}


@pytest.mark.parametrize("removed_again", [False, True])
def test_a_cover_that_stays_in_the_folder_is_there_for_pre_torrent(monkeypatch, dirs, removed_again: bool) -> None:
    _library, downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    (album / "cover.jpg").unlink()
    script = Script(downloads.parent / "mine.py")
    configure(monkeypatch, pre_torrent=script.command)
    monkeypatch.setattr(cfg.image, "remove_auto_downloaded_cover_image", removed_again)

    async def download(path: str, _url: str | None) -> tuple[str, bool]:
        cover = Path(path, "cover.jpg")
        downloaded = not cover.exists()
        cover.write_bytes(b"jpeg")
        return str(cover), downloaded

    run = _run_up(monkeypatch, album, torrents, args=ALBUM_ONLY, download_cover_if_nonexistent=download)

    assert run.result.exit_code == 0, run.result.output
    expected = FINAL_FILES[:2] if removed_again else FINAL_FILES
    assert script.runs[0]["files"] == expected
    assert dict(_torrents(run))[RENAMED] == expected


def test_a_failed_pre_torrent_uploads_no_image_and_no_torrent(monkeypatch, dirs, images) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", "sys.exit(1)")
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents)

    assert "pre_torrent failed: it exited with code 1." in str(run.result.exception)
    assert len(script.runs) == 1
    assert _posts(run) == []
    assert images == []


_SAME_SIZE_AND_DATE = """
track = folder / "01. one.flac"
was, data = track.stat(), track.read_bytes()
track.write_bytes(data.replace(b"One", b"Two"))
os.utime(track, ns=(was.st_atime_ns, was.st_mtime_ns))
assert (track.stat().st_size, track.stat().st_mtime_ns) == (was.st_size, was.st_mtime_ns)
"""


@pytest.mark.parametrize(
    ("body", "said"),
    [
        (_SAME_SIZE_AND_DATE, "changed 01. one.flac"),
        ("(folder / '02. two.flac').unlink()", "removed 02. two.flac"),
        ("(folder / '01. one.flac').rename(folder / 'One.flac')", "removed 01. one.flac, added One.flac"),
        ("(folder / 'Extra').mkdir(); (folder / 'Extra' / '3.MP3').write_bytes(b'mp3')", "added Extra/3.MP3"),
        ("(folder / 'book.m4b').write_bytes(b'm4b')", "added book.m4b"),
    ],
)
def test_pre_torrent_may_not_touch_the_audio(
    monkeypatch,
    dirs,
    images,
    body: str,
    said: str,
) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", body)
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents)

    assert said in str(run.result.exception).replace("\\", "/")
    assert len(script.runs) == 1
    assert _posts(run) == []
    assert images == []


def test_a_name_no_tracker_takes_is_caught_after_pre_torrent(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", "(folder / 'what?.txt').write_text('mine')")
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=ALBUM_ONLY,
        check_folder_structure=check_folder_structure,  # The real one
    )

    assert run.result.exit_code == 0, run.result.output
    assert _torrents(run) == [(RENAMED, [*FINAL_FILES, "what_.txt"])] * 2


@pytest.mark.parametrize(
    ("body", "args", "checks"),
    [
        ("(folder / 'rip.log').write_text('edited')", (), 2),
        ("(folder / 'new.log').write_text('made up')", (), 3),  # Both logs, the second time
        ("(folder / 'rip.log').rename(folder / 'Album.log')", (), 1),
        ("(folder / 'rip.log').write_text('edited')", ("--skip-log-check",), 0),
        ("(folder / 'rip.log').write_text('edited')", ("-s", "WEB"), 0),
    ],
)
def test_a_log_pre_torrent_changed_is_checked_again(
    monkeypatch, dirs, body: str, args: tuple[str, ...], checks: int
) -> None:
    _library, downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    (album / "rip.log").write_text("as ripped")
    configure(monkeypatch, pre_torrent=Script(downloads.parent / "mine.py", body).command)
    checked: list[str] = []

    async def check_log(log: str, _album: str) -> None:
        checked.append(log)

    run = _run_up(monkeypatch, album, torrents, args=("-s", "CD", *ALBUM_ONLY, *args), check_log_cambia=check_log)

    assert run.result.exit_code == 0, run.result.output
    assert len(checked) == checks


def test_what_pre_torrent_writes_into_a_file_is_not_written_into_the_album_given(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    (album / "notes.txt").write_text("the only copy")
    script = Script(downloads.parent / "mine.py", "(folder / 'notes.txt').write_text('edited')")
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, album, torrents, args=ALBUM_ONLY)

    assert run.result.exit_code == 0, run.result.output
    final = downloads / RENAMED
    # The rename hardlinks the album, and its audio stays so.
    assert os.path.samefile(album / "01 - one.flac", final / "01. one.flac")
    assert (final / "notes.txt").read_text() == "edited"
    assert (album / "notes.txt").read_text() == "the only copy"
    assert sorted(entry.name for entry in final.iterdir()) == [*FINAL_FILES, "notes.txt"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder salmon can't write in")
def test_a_hardlinked_file_that_can_not_be_copied_is_said_and_the_script_runs(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    (album / "Scans").mkdir()
    (album / "Scans" / "notes.txt").write_text("scanned")
    (album / "Scans").chmod(0o555)
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, album, torrents, args=ALBUM_ONLY)

    assert run.result.exit_code == 0, run.result.output
    assert dict(_torrents(run))[RENAMED] == [*FINAL_FILES[:2], "Scans/notes.txt", "cover.jpg", "mine.txt"]
    assert f"{downloads / RENAMED / 'Scans' / 'notes.txt'} stays hardlinked" in run.result.output


def test_audio_changed_through_a_hardlink_is_said_to_be_changed_in_the_album_given_too(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    album = _album(downloads.parent / "ripped" / "Album")
    script = Script(downloads.parent / "mine.py", _SAME_SIZE_AND_DATE)
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, album, torrents, args=ALBUM_ONLY)

    assert f"hardlinked to {album}, so it changed there too" in str(run.result.exception)


def test_skip_flac_upload_has_no_album_torrent_to_run_pre_torrent_for(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py")
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=("-g", "55", "--skip-flac-upload"),
        input="y\n",
        check_spectrals=_returning_async((False, None)),
    )

    assert run.result.exit_code == 0, run.result.output
    assert _torrents(run)
    assert RENAMED not in script.folders


# Each tracker's group (1), then the group question's default: only the missing formats when it holds the FLAC (#1169)
ONLY_MISSING = "1\n\n" * 2 + "\n" * 10


@pytest.mark.parametrize(
    ("held", "uploaded", "ran_on"),
    [
        ([WEB_FLAC], ["MP3 320", "MP3 V0 (VBR)"], [f"{RENAMED} [320]", f"{RENAMED} [V0]"]),
        ([WEB_FLAC, WEB_320, WEB_V0], [], []),
    ],
    ids=["the-flac", "everything"],
)
def test_pre_torrent_leaves_an_album_alone_that_the_only_tracker_holds(
    monkeypatch, tmp_path, held: list[dict[str, Any]], uploaded: list[str], ran_on: list[str]
) -> None:
    script = Script(tmp_path / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    # Named with -t, it is the only one, though multi_tracker_upload is on.
    run = _up(
        monkeypatch,
        tmp_path,
        TwoSites({"RED": held}),
        trackers=("RED",),
        input=ONLY_MISSING,
        multi_tracker_upload=True,
    )

    assert run.result.exit_code == 0, run.result.output
    assert _uploads(run.tracker, "RED") == uploaded
    assert script.folders == ran_on
    assert not (tmp_path / RENAMED / "mine.txt").exists()
    assert "Not running pre_torrent on the album: no tracker of this run gets its torrent." in run.result.output


def test_pre_torrent_runs_on_an_album_a_later_tracker_may_still_get(monkeypatch, tmp_path) -> None:
    script = Script(tmp_path / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)
    sites = TwoSites({"RED": [WEB_FLAC, WEB_320, WEB_V0]})

    run = _up(monkeypatch, tmp_path, sites, args=ALBUM_ONLY, trackers=("RED", "OPS"), input=ONLY_MISSING)

    assert run.result.exit_code == 0, run.result.output
    assert script.folders == [RENAMED]
    assert _torrents(run) == [(RENAMED, [*FINAL_FILES, "mine.txt"])]  # OPS's


def test_pre_torrent_runs_on_an_album_the_review_moved_out_of_the_edition_held(monkeypatch, tmp_path) -> None:
    script = Script(tmp_path / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    # "Only the missing formats" of the 2019 edition. The review then gives 2020, of which RED has nothing.
    run = _up(
        monkeypatch,
        tmp_path,
        TwoSites({"RED": [{**WEB_FLAC, "remasterYear": 2019}]}),
        args=ALBUM_ONLY,
        trackers=("RED",),
        input=ONLY_MISSING,
        construct_rls_data=_returning_async(_tags_release(2019)),
    )

    assert run.result.exit_code == 0, run.result.output
    assert "upload only the [m]issing formats" in run.result.output
    assert script.folders == [RENAMED]
    assert _torrents(run) == [(RENAMED, [*FINAL_FILES, "mine.txt"])]


def test_pre_torrent_leaves_an_album_alone_that_the_only_tracker_refuses_as_reviewed(monkeypatch, tmp_path) -> None:
    script = Script(tmp_path / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)
    checks: list[str] = []

    def refusal(tracker: str, _release: dict[str, Any], said: str | None = None) -> str | None:
        checks.append(tracker)
        return "listed" if len(checks) > 1 else None  # Only as the review left it

    monkeypatch.setattr(salmon.uploader, "_do_not_upload_refusal", refusal)
    run = _up(monkeypatch, tmp_path, TwoSites({}), trackers=("RED",), input=ONLY_MISSING)

    assert len(checks) == 2
    assert _posts(run) == []
    assert script.runs == []


def test_without_a_script_the_spectrals_are_dealt_with_when_they_were(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    configure(monkeypatch)
    moved: list[bool] = []
    monkeypatch.setattr(SpectralUploads, "keep_out_of_album", lambda _self: moved.append(True))

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=ALBUM_ONLY,
        multi_tracker_upload=False,
    )

    assert run.result.exit_code == 0, run.result.output
    assert moved == []
    assert _torrents(run) == [(RENAMED, FINAL_FILES)]


# pre_torrent, on the conversions

WITH_V0 = ("--conversions", "V0")
V0 = f"{RENAMED} [V0]"
MP3S = ["01. one.mp3", "02. two.mp3"]


def test_pre_torrent_runs_once_on_a_new_conversion_and_its_files_go_up_everywhere(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents, args=WITH_V0)

    assert run.result.exit_code == 0, run.result.output
    assert script.folders == [RENAMED, V0]
    env = script.runs[1]["env"]
    told = {name: env.get(f"SALMON_{name}") for name in ("SOURCE", "FORMAT", "ENCODING", "CONVERSION")}
    assert told == {"SOURCE": "WEB", "FORMAT": "MP3", "ENCODING": "V0 (VBR)", "CONVERSION": "V0"}
    each = [(RENAMED, [*FINAL_FILES, "mine.txt"]), (V0, [*MP3S, "mine.txt"])]
    assert _torrents(run) == each * 2  # RED's and OPS's
    # The second tracker's turn finds the first's, on which it ran: nothing to say.
    assert "was there already" not in run.result.output


def test_a_conversion_that_was_there_already_is_left_alone_and_said(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    (downloads / V0).mkdir()
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents, args=WITH_V0)

    assert run.result.exit_code == 0, run.result.output
    assert script.folders == [RENAMED]
    assert dict(_torrents(run))[V0] == MP3S
    assert f"Not running pre_torrent on {downloads / V0}: it was there already" in run.result.output


def test_a_conversion_pre_torrent_fails_on_is_left_out_and_the_album_stays_up(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", "sys.exit(1 if folder.name.endswith('[V0]') else 0)")
    configure(monkeypatch, pre_torrent=script.command)

    run = _run_up(monkeypatch, _album(downloads.parent / "ripped" / "Album"), torrents, args=WITH_V0)

    assert run.result.exit_code == 0, run.result.output
    assert [name for name, _files in _torrents(run)] == [RENAMED, RENAMED]
    # Made and tried again for the second tracker. The next run would upload it, without the script, if it stayed.
    assert script.folders == [RENAMED, V0, V0]
    assert not (downloads / V0).exists()
    assert "pre_torrent failed: it exited with code 1." in run.result.output


@pytest.mark.parametrize(
    ("configured", "after_the_script"), [(True, False), (True, True), (False, False)], ids=["before", "after", "none"]
)
def test_a_new_conversion_goes_when_the_run_stops_before_its_script_is_done(
    monkeypatch, dirs, configured: bool, after_the_script: bool
) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command if configured else None)

    async def check(path: str, *_args: Any, **_kwargs: Any) -> None:
        if path.endswith("[V0]") and Path(path, "mine.txt").exists() == after_the_script:
            raise click.Abort

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=WITH_V0,
        check_folder_structure=check,
    )

    assert "Aborting: nothing more is uploaded." in run.result.output
    assert [name for name, _files in _torrents(run)] == [RENAMED]
    # The next run would find it finished, and upload it without the script.
    assert (downloads / V0).exists() is not configured


def test_a_conversion_made_again_for_the_next_tracker_gets_the_script_too(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    async def transcode(*args: Any, **kwargs: Any) -> str:
        shutil.rmtree(downloads / V0, ignore_errors=True)  # A torrent client moved it since, say
        return await _transcode(*args, **kwargs)

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=WITH_V0,
        transcode_folder=transcode,
    )

    assert run.result.exit_code == 0, run.result.output
    assert script.folders == [RENAMED, V0, V0]
    assert [files for name, files in _torrents(run) if name == V0] == [[*MP3S, "mine.txt"]] * 2


def test_a_transcode_that_fails_once_its_files_are_there_is_not_left_for_the_next_run(monkeypatch, dirs) -> None:
    _library, downloads, torrents = dirs
    script = Script(downloads.parent / "mine.py", ADD_A_FILE)
    configure(monkeypatch, pre_torrent=script.command)

    async def transcode(*args: Any, **kwargs: Any) -> str:
        await _transcode(*args, **kwargs)
        raise OSError("No space left on device")  # Its record could not be written

    run = _run_up(
        monkeypatch,
        _album(downloads.parent / "ripped" / "Album"),
        torrents,
        args=WITH_V0,
        transcode_folder=transcode,
    )

    assert run.result.exit_code == 0, run.result.output
    assert [name for name, _files in _torrents(run)] == [RENAMED, RENAMED]
    # The next run would find it finished, and upload it without the script.
    assert not (downloads / V0).exists()


def _scene_review(changes: dict[str, Any]):
    async def review(metadata: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        metadata.update(changes)
        return metadata

    return review
