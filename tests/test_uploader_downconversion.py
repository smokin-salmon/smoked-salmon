"""Downconversion uploads: a converted folder that cannot be read is skipped, the rest go on."""

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import anyio
import pytest
from helpers.uploader_downconversion import SOURCE_NAMES, _write_flac
from helpers.uploader_fakes import stub_uploader
from helpers.user_scripts import Script, configure

import salmon.trackers
import salmon.uploader as uploader
from salmon.errors import UploadError
from salmon.uploader import conversion_choice, conversion_upload

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi
    from salmon.uploader.seedbox import UploadManager


def _track_data(*rates: int) -> dict[str, Any]:
    rates = rates or (192000, 192000)
    return {
        name: {
            "channels": 2,
            "sample rate": rates[i - 1],
            "bit rate": 4_000_000,
            "precision": 24,
            "duration": 200,
            "t": SimpleNamespace(discnumber="1/1", tracknumber=str(i), artist=["Artist"], title="Track"),
        }
        for i, name in enumerate(SOURCE_NAMES, 1)
    }


def _metadata() -> dict[str, Any]:
    years = {"year": 2020, "group_year": 2020}
    return {
        "format": "FLAC",
        "encoding": "24bit Lossless",
        "encoding_vbr": False,
        "scene": False,
        "cover": None,
    } | years


def _unreadable_flac(folder: Path) -> None:
    for name in SOURCE_NAMES:
        _write_flac(folder / name, 96000, 24)
    (folder / SOURCE_NAMES[1]).write_bytes(b"not a flac file" * 10)


def _no_audio_files(folder: Path) -> None:
    folder.mkdir(parents=True)
    (folder / "cover.jpg").write_bytes(b"jpeg")


def _fake_conversion(monkeypatch, tmp_path: Path, broken) -> list[tuple[str, int]]:
    """Make the 24-bit conversion a reused, broken folder and the 16-bit one a good folder.

    Returns the (folder, bit depth) of each converted upload, in order.
    """

    async def convert_folder(path, bit_depth, sample_rate, output_dir, **_kwargs):
        folder = tmp_path / f"converted {bit_depth}"
        if bit_depth == 24:
            broken(folder)
        else:
            for name in SOURCE_NAMES:
                _write_flac(folder / name, sample_rate, bit_depth)
        return sample_rate, str(folder)

    async def check_folder_structure(path, scene, **_kwargs):
        pass

    uploads: list[tuple[str, int]] = []

    async def upload_and_report(gazelle_site, path, group_id, metadata, cover_url, track_data, *args, **kwargs):
        [precision] = {track["precision"] for track in track_data.values()}
        uploads.append((path, precision))
        seedbox_uploader = args[7]
        seedbox_uploader.add_upload_task(path, task_type="folder", is_flac=True)
        return 1, 5, "", None, f"https://tracker.test/torrents.php?torrentid={len(uploads)}"

    monkeypatch.setattr(conversion_upload, "convert_folder", convert_folder)
    monkeypatch.setattr(conversion_upload, "check_folder_structure", check_folder_structure)
    monkeypatch.setattr(conversion_upload, "upload_and_report", upload_and_report)
    return uploads


class FakeUploadManager:
    def __init__(self) -> None:
        self.queued: list[str] = []
        self.executed: list[str] | None = None

    def add_upload_task(self, path: str, **_kwargs: Any) -> None:
        self.queued.append(path)

    async def execute_upload(self) -> None:
        self.executed = list(self.queued)

    def remove_local_copies(self, keep_because: str | None = None) -> None:
        pass


def _downconversion_tasks() -> list[dict[str, Any]]:
    return [
        option
        for option in conversion_choice.get_downconversion_options(_metadata(), _track_data())
        if option["action"] == "downconvert"
    ]


@pytest.mark.parametrize(
    ("broken", "reason"), [(_unreadable_flac, "not a valid FLAC file"), (_no_audio_files, "No audio files found")]
)
def test_unreadable_converted_folder_is_skipped_and_the_next_task_runs(
    monkeypatch, capsys, tmp_path: Path, broken, reason: str
) -> None:
    uploads = _fake_conversion(monkeypatch, tmp_path, broken)

    _run_downconversions()

    assert uploads == [(str(tmp_path / "converted 16"), 16)]
    out = capsys.readouterr().out
    assert f"Could not read {tmp_path / 'converted 24'}" in out
    assert reason in out
    assert "not uploading it" in out


@pytest.mark.parametrize("configured", [True, False])
def test_a_new_conversion_that_is_not_uploaded_goes_when_pre_torrent_has_not_run_on_it(
    monkeypatch, tmp_path: Path, configured: bool
) -> None:
    uploads = _fake_conversion(monkeypatch, tmp_path, _unreadable_flac)
    script = Script(tmp_path / "mine.py")
    configure(monkeypatch, pre_torrent=script.command if configured else None)
    convert_folder = conversion_upload.convert_folder

    async def making(*args: Any, made: set[str], **kwargs: Any) -> tuple[int | None, str]:
        rate, folder = await convert_folder(*args, **kwargs)
        made.add(folder)
        return rate, folder

    monkeypatch.setattr(conversion_upload, "convert_folder", making)

    _run_downconversions()

    assert [Path(folder).name for folder, _bits in uploads] == ["converted 16"]
    assert script.folders == (["converted 16"] if configured else [])
    # Once it can be read again, the next run would upload it without the script.
    assert (tmp_path / "converted 24").exists() is not configured


def _refused_as_incomplete(folder: Path) -> None:
    raise UploadError(f"{folder} is incomplete or not salmon's conversion of this album at these settings.")


def test_a_refused_downconversion_is_skipped_with_its_message_and_the_run_goes_on(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    uploads, manager = _run_up(monkeypatch, tmp_path, _refused_as_incomplete, _track_data())

    assert uploads == [(str(tmp_path / "converted 16"), 16)]
    assert manager.executed == ["/release", str(tmp_path / "converted 16")]
    out = capsys.readouterr().out
    assert (
        f"{tmp_path / 'converted 24'} is incomplete or not salmon's conversion of this album at these settings" in out
    )


def _files_in(bits: int, rate: int):
    def write(folder: Path) -> None:
        for name in SOURCE_NAMES:
            _write_flac(folder / name, rate, bits)

    return write


@pytest.mark.parametrize(
    ("broken", "found"),
    [(_files_in(16, 96000), "16 bit 96 kHz"), (_files_in(24, 48000), "24 bit 48 kHz")],
    ids=["16-bit files", "48 kHz files"],
)
def test_converted_folder_in_another_format_is_skipped_and_the_next_task_runs(
    monkeypatch, capsys, tmp_path: Path, broken, found: str
) -> None:
    # A folder already there under the name of the 24-bit 96 kHz conversion, with the right file names.
    uploads = _fake_conversion(monkeypatch, tmp_path, broken)

    _run_downconversions()

    assert uploads == [(str(tmp_path / "converted 16"), 16)]
    out = capsys.readouterr().out
    assert f"{tmp_path / 'converted 24'} holds {found} files, not 24 bit 96 kHz: not uploading it." in out


def _run_downconversions() -> None:
    """Run the 24-bit 96 kHz and the 16-bit 48 kHz downconversions of the 24-bit 192 kHz source."""
    tasks = _downconversion_tasks()
    assert [(task["target_bitdepth"], task["target_sample_rate"]) for task in tasks] == [(24, 96000), (16, 48000)]

    anyio.run(
        conversion_upload.execute_downconversion_tasks,
        tasks,
        "/release",
        cast("BaseGazelleApi", cast("object", SimpleNamespace(site_string="RED", site_code="RED"))),
        5,
        _metadata(),
        None,
        _track_data(),
        False,
        False,
        None,
        None,
        None,
        None,
        None,
        cast("UploadManager", cast("object", FakeUploadManager())),
        "WEB",
        "https://tracker.test/torrents.php?torrentid=1",
    )


@contextlib.contextmanager
def _staged_as_is(path: str, scratch: bool):
    yield path, None


def _returning(result: Any = None):
    def fake(*_args, **_kwargs) -> Any:
        return result

    return fake


def _returning_async(result: Any = None):
    async def fake(*_args, **_kwargs) -> Any:
        return result

    return fake


def test_unreadable_converted_folder_leaves_the_main_upload_seeded(monkeypatch, capsys, tmp_path: Path) -> None:
    """The upload flow goes on past the broken conversion, and the seedbox step gets every upload that was made."""
    uploads, manager = _run_up(monkeypatch, tmp_path, _unreadable_flac, _track_data())

    assert uploads == [(str(tmp_path / "converted 16"), 16)]
    assert manager.executed == ["/release", str(tmp_path / "converted 16")]
    out = capsys.readouterr().out
    assert f"Could not read {tmp_path / 'converted 24'}" in out


def test_a_hybrid_release_is_offered_no_downconversion_and_no_file_is_converted(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    converted: list[Any] = []

    async def convert_folder(*args, **kwargs):
        converted.append(args)
        raise AssertionError("a file was converted")

    async def transcode_folder(path, encoding, output_dir=None, **_kwargs):
        return str(tmp_path / f"mp3 {encoding}")

    monkeypatch.setattr(conversion_upload, "transcode_folder", transcode_folder)
    uploads, manager = _run_up(
        monkeypatch, tmp_path, _unreadable_flac, _track_data(96000, 44100), convert_folder=convert_folder, choice="*"
    )

    assert converted == []
    assert [path for path, _ in uploads] == [str(tmp_path / "mp3 320"), str(tmp_path / "mp3 V0")]
    assert (
        "No lossless downconversion: the files have different sample rates (44.1, 96 kHz)." in capsys.readouterr().out
    )


def _run_up(monkeypatch, tmp_path: Path, broken, track_data, convert_folder=None, choice="1 2"):
    read_audio_info = uploader.gather_audio_info
    uploads = _fake_conversion(monkeypatch, tmp_path, broken)
    if convert_folder is not None:
        monkeypatch.setattr(conversion_upload, "convert_folder", convert_folder)
    upload_conversion = conversion_upload.upload_and_report

    async def main_upload_then_conversions(gazelle_site, path, *args, **kwargs):
        if path == "/release":
            args[11].add_upload_task(path, task_type="folder", is_flac=True)
            return 1, 5, "", None, "https://tracker.test/torrents.php?torrentid=1"
        return await upload_conversion(gazelle_site, path, *args, **kwargs)

    def gather_audio_info(path, *args, **kwargs):
        # The release itself is stubbed; the converted folders are read for real.
        return {} if path == "/release" else read_audio_info(path, *args, **kwargs)

    manager = FakeUploadManager()
    metadata = {**_metadata(), "artists": [("Artist", "main")], "title": "Album", "catno": "CAT1"}
    stub_uploader(
        monkeypatch,
        {
            "staged_source": _staged_as_is,
            "gather_audio_info": gather_audio_info,
            "check_hybrid": _returning(False),
            "standardize_tags": _returning(),
            "gather_tags": _returning({}),
            "construct_rls_data": _returning_async(metadata),
            "mqa_test": _returning_async(),
            "upload_upconvert_test": _returning_async(),
            "check_spectrals": _returning_async((False, None)),
            "get_metadata": _returning_async((metadata, None)),
            "edit_metadata": _returning_async(("/release", metadata, {}, {})),
            "concat_track_data": _returning(track_data),
            "resolve_cover_url": _returning_async((True, None)),
            "UploadManager": lambda: manager,
            "check_requests": _returning_async(None),
            "upload_and_report": main_upload_then_conversions,
            "print_torrents": _returning_async({}),
            "recheck_edition": _same_group,
        },
    )
    monkeypatch.setattr(uploader.cfg.upload, "yes_all", False)
    monkeypatch.setattr(uploader.cfg.upload.requests, "last_minute_dupe_check", False)
    monkeypatch.setattr(uploader.cfg.image, "embed_missing_cover", False)
    monkeypatch.setattr(uploader.click, "confirm", _returning(True))
    monkeypatch.setattr(uploader.click, "prompt", _returning_async(choice))
    monkeypatch.setattr(salmon.trackers, "choose_tracker", _returning_async(None))
    monkeypatch.setattr(salmon.trackers, "tracker_list", ["RED"])
    site = SimpleNamespace(site_code="RED", site_string="RED", base_url="https://tracker.test")

    anyio.run(lambda: uploader.upload(site, "/release", 5, "WEB", None, (), None))  # type: ignore[arg-type]
    return uploads, manager


@pytest.mark.parametrize("rates", [(96000, 44100), (192000, 44100), (96000, 48000)])
def test_a_release_with_mixed_sample_rates_gets_only_the_transcodes(capsys, rates: tuple[int, ...]) -> None:
    options = conversion_choice.get_downconversion_options(_metadata(), _track_data(*rates))

    assert [option["name"] for option in options] == ["MP3 320", "MP3 V0"]
    listed = ", ".join(f"{rate / 1000:g}" for rate in sorted(rates))
    message = f"No lossless downconversion: the files have different sample rates ({listed} kHz)."
    assert capsys.readouterr().out.count(message) == 1


@pytest.mark.parametrize(
    ("rate", "names"),
    [(96000, ["16bit 48.0 kHz"]), (192000, ["24bit 96.0 kHz", "16bit 48.0 kHz"])],
)
def test_a_release_at_one_sample_rate_still_gets_its_downconversions(capsys, rate: int, names: list[str]) -> None:
    options = conversion_choice.get_downconversion_options(_metadata(), _track_data(rate, rate))

    assert [o["name"] for o in options if o["action"] == "downconvert"] == names
    assert [o["name"] for o in options if o["action"] == "transcode"] == ["MP3 320", "MP3 V0"]
    assert "different sample rates" not in capsys.readouterr().out


async def _same_group(_site, group_id, *_args, **_kwargs):
    """Stands in for recheck_edition: the group picked or given is kept, fetched holding no torrent."""
    return group_id, {"torrents": []}
