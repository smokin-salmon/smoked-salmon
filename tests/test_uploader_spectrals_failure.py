"""Spectrals that could not be uploaded are kept, and their host is not tried again in the run (#1019).

The image hosts are fakes: nothing is sent anywhere.
"""

import os
import tempfile
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import anyio
import pytest

import salmon.images
from salmon import cfg, dryrun, interaction
from salmon.config.validations import ImageUploader, TrackerImageSettings
from salmon.errors import ImageUploadFailed
from salmon.images.base import BaseImageUploader
from salmon.images.files import NotAnImage
from salmon.uploader import spectrals
from salmon.uploader.spectrals import (
    SpectralsDeclined,
    SpectralsNotUploaded,
    SpectralUploads,
    create_specs_folder,
    get_spectrals_path,
    made_by_salmon,
)

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

SPECTRALS = ("01 Full.png", "01 Zoom.png")


def _red(*, cookie: bool) -> "BaseGazelleApi":
    """A client of which only the code, the name, the address and whether it has a session cookie are read."""
    site = SimpleNamespace(site_code="RED", site_string="RED", base_url="http://127.0.0.1:9", has_session_cookie=cookie)
    return cast("BaseGazelleApi", cast("object", site))


RED = _red(cookie=True)
IDS = {1: "01. one.flac"}


@pytest.fixture
def scratch(monkeypatch, tmp_path) -> Path:
    """The system temporary directory, where a run moves spectrals out of the album: empty, and watched."""
    folder = tmp_path / "system-tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture
def tries(monkeypatch) -> list[str]:
    """A specs host that is down: each try at it is noted."""
    noted: list[str] = []

    def down() -> BaseImageUploader:
        noted.append("tried")
        raise ImageUploadFailed("the host is down")

    monkeypatch.setitem(salmon.images.HOSTS, "testhost", SimpleNamespace(ImageUploader=down))
    monkeypatch.setattr(cfg.image, "specs_uploader", "testhost")
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    return noted


def _album(tmp_path: Path) -> Path:
    album = tmp_path / "Album"
    album.mkdir()
    specs = Path(create_specs_folder(str(album)))
    for name in SPECTRALS:
        (specs / name).write_bytes(b"png")
    return album


def _fail(uploads: SpectralUploads, tracker: str = "RED") -> SpectralsNotUploaded:
    with pytest.raises(SpectralsNotUploaded) as failure:
        anyio.run(uploads.urls_for, tracker, IDS)
    return failure.value


def test_a_failed_upload_keeps_the_spectrals_out_of_the_album_and_close_keeps_them(
    tmp_path, scratch, tries, capsys
) -> None:
    album = _album(tmp_path)
    uploads = SpectralUploads(str(album), ["RED"])

    failure = _fail(uploads)

    kept = next(scratch.glob("salmon-spectrals-*/Spectrals"))
    assert sorted(os.listdir(kept)) == sorted(SPECTRALS)
    # Out of the album, so that no torrent the run goes on to make holds them.
    assert not (album / "Spectrals").exists()
    assert str(failure) == f"The spectrals could not be uploaded to testhost. They are kept in {kept}."

    anyio.run(uploads.close)

    assert sorted(os.listdir(kept)) == sorted(SPECTRALS)
    assert f"The spectrals are kept in {kept}: they could not be uploaded to testhost." in capsys.readouterr().out
    # salmon's by their files, as a later run on the album finds them.
    assert made_by_salmon(str(kept))


def test_spectrals_made_outside_the_album_are_kept_where_they_are(monkeypatch, tmp_path, scratch, tries) -> None:
    tmp_dir = tmp_path / "tmp_dir"
    tmp_dir.mkdir()
    monkeypatch.setattr(cfg.directory, "tmp_dir", str(tmp_dir))
    album = tmp_path / "Album"
    album.mkdir()
    specs = Path(create_specs_folder(str(album)))
    assert specs.parent == tmp_dir
    for name in SPECTRALS:
        (specs / name).write_bytes(b"png")
    uploads = SpectralUploads(str(album), ["RED"])

    _fail(uploads)
    anyio.run(uploads.close)

    assert sorted(os.listdir(specs)) == sorted(SPECTRALS)
    assert list(scratch.iterdir()) == []


def test_a_failed_host_is_not_tried_again_by_a_tracker_sharing_it(tmp_path, scratch, tries) -> None:
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED", "OPS"])

    _fail(uploads, "RED")
    _fail(uploads, "OPS")

    assert tries == ["tried"]


def test_the_first_trackers_turn_is_not_asked_again_after_a_yes(monkeypatch, tmp_path, scratch, tries) -> None:
    asked: list[str] = []

    async def yes(text: str, **_kwargs) -> bool:
        asked.append(text)
        return True

    monkeypatch.setattr(interaction, "confirm", yes)
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED"])
    first = anyio.run(partial(uploads.urls_for_upload, RED, IDS, lossy_master=False))
    again = anyio.run(partial(uploads.urls_for_upload, RED, IDS, lossy_master=False))

    assert (first, again) == (None, None)
    assert len(asked) == 1
    assert "Upload to RED without spectrals?" in asked[0]
    assert not uploads.declined("RED")


@pytest.mark.parametrize("yes_all", [False, True], ids=["answered no", "-yyy"])
def test_no_is_the_default_and_the_answer_with_yyy(monkeypatch, tmp_path, scratch, tries, yes_all) -> None:
    asked: list[bool | None] = []

    async def default(_text: str, *, default: bool | None = False, **_kwargs) -> bool:
        asked.append(default)
        return bool(default)

    monkeypatch.setattr(interaction, "confirm", default)
    monkeypatch.setattr(cfg.upload, "yes_all", yes_all)
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED"])

    with pytest.raises(SpectralsDeclined, match="Not uploading to RED without its spectrals"):
        anyio.run(partial(uploads.urls_for_upload, RED, IDS, lossy_master=False))

    assert asked == ([] if yes_all else [False])
    assert uploads.declined("RED")


def test_a_dry_run_keeps_nothing(monkeypatch, tmp_path, scratch, tries) -> None:
    def refused(_path: str) -> str:
        raise NotAnImage("it is cut short")

    # A dry run uploads nothing: only a spectral that is not an image fails it.
    monkeypatch.setattr(spectrals, "check_image", refused)
    album = _album(tmp_path)
    with dryrun.mode():
        uploads = SpectralUploads(str(album), ["RED"])
        failure = _fail(uploads)
        anyio.run(uploads.close)

    assert "kept" not in str(failure)
    assert not os.path.exists(get_spectrals_path(str(album)))
    assert [path for path in scratch.rglob("*") if path.is_file()] == []


def test_a_lossy_masters_question_says_its_report_goes_without_them_too(monkeypatch, tmp_path, scratch, tries) -> None:
    asked: list[str] = []

    async def no(text: str, **_kwargs) -> bool:
        asked.append(text)
        return False

    monkeypatch.setattr(interaction, "confirm", no)
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED"])

    with pytest.raises(SpectralsDeclined):
        anyio.run(partial(uploads.urls_for_upload, RED, IDS, lossy_master=True))

    assert "Upload to RED, and send its lossy master report, without spectrals?" in asked[0]


@pytest.mark.parametrize(
    ("cookie", "before", "after", "later"),
    [
        (
            True,
            "Upload to RED, and send its lossy master report, without spectrals?",
            "Send the lossy master report to RED without spectrals?",
            "add them later with salmon checkspecs -i",
        ),
        (
            False,
            "Upload to RED, and print its lossy master report to file by hand, without spectrals?",
            "Print the lossy master report for RED without spectrals, to file by hand?",
            "get the BBCode to paste into its description later with salmon checkspecs -i",
        ),
    ],
    ids=["cookie", "api key only"],
)
def test_the_messages_after_failed_spectrals_say_what_salmon_will_do(
    monkeypatch, tmp_path, scratch, tries, capsys, cookie: bool, before: str, after: str, later: str
) -> None:
    asked: list[str] = []

    async def no(text: str, **_kwargs) -> bool:
        asked.append(text)
        return False

    monkeypatch.setattr(interaction, "confirm", no)
    site = _red(cookie=cookie)
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED"])

    with pytest.raises(SpectralsDeclined):
        anyio.run(partial(uploads.urls_for_upload, site, IDS, lossy_master=True))
    failure = SpectralsNotUploaded("testhost", None)
    anyio.run(spectrals._go_on_after_failed_spectrals, site, str(tmp_path / "Album"), 1, failure, True, uploads)

    assert [question in text for question, text in zip((before, after), asked, strict=True)] == [True, True]
    assert f"is up without its spectrals: {later}" in capsys.readouterr().out


def test_an_unusable_spectral_is_checked_once_and_blamed_on_no_host(monkeypatch, tmp_path, scratch, capsys) -> None:
    checked: list[str] = []

    def refused(path: str) -> str:
        checked.append(os.path.basename(path))
        raise NotAnImage("it is cut short")

    monkeypatch.setattr(spectrals, "check_image", refused)
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    overrides = {"ops": TrackerImageSettings(specs_uploader="imgbox")}
    monkeypatch.setattr(cfg, "image", ImageUploader(cover_uploader="catbox", specs_uploader="catbox", **overrides))  # pyright: ignore[reportArgumentType]
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED", "OPS"])

    failures = [str(_fail(uploads, "RED")), str(_fail(uploads, "OPS"))]
    anyio.run(uploads.close)

    assert checked == ["01 Full.png"]
    assert all(f.startswith("The spectrals could not be uploaded: a spectral is not a usable image.") for f in failures)
    assert "a spectral is not a usable image." in capsys.readouterr().out.splitlines()[-1]


def test_with_yyy_a_host_failing_an_image_stops_without_the_host_question(monkeypatch, tmp_path, scratch) -> None:
    class FailsEachImage(BaseImageUploader):
        async def upload_file(self, filename: str) -> tuple[str, None]:
            raise ImageUploadFailed("the host is down")

    async def no_question(*_args, **_kwargs) -> str:
        raise AssertionError("-yyy asks for no other host")

    monkeypatch.setitem(salmon.images.HOSTS, "testhost", SimpleNamespace(ImageUploader=FailsEachImage))
    monkeypatch.setattr(cfg.image, "specs_uploader", "testhost")
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    monkeypatch.setattr(interaction, "prompt", no_question)
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED"])

    # As -yyy sets it.
    with interaction.assuming_defaults(), pytest.raises(SpectralsDeclined):
        anyio.run(partial(uploads.urls_for_upload, RED, IDS, lossy_master=False))

    assert sorted(os.listdir(next(scratch.glob("salmon-spectrals-*/Spectrals")))) == sorted(SPECTRALS)


def test_a_run_that_asks_still_offers_another_host(monkeypatch, tmp_path, scratch) -> None:
    class FailsEachImage(BaseImageUploader):
        async def upload_file(self, filename: str) -> tuple[str, None]:
            raise ImageUploadFailed("the host is down")

    asked: list[str] = []

    async def skip(text: str, **_kwargs) -> str:
        asked.append(text)
        return "skip"

    monkeypatch.setitem(salmon.images.HOSTS, "testhost", SimpleNamespace(ImageUploader=FailsEachImage))
    monkeypatch.setattr(cfg.image, "specs_uploader", "testhost")
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    monkeypatch.setattr(interaction, "prompt", skip)
    uploads = SpectralUploads(str(_album(tmp_path)), ["RED"])

    # A skip at the host question goes on without them, and is not asked about again.
    urls = anyio.run(partial(uploads.urls_for_upload, RED, IDS, lossy_master=False))

    assert urls == {}
    assert len(asked) == 1
