"""convert_folder with a tier plan's targets (#1282): each track to its own target, the others copied as they are."""

from pathlib import Path

import anyio
import pytest
from helpers.album_files import write_flac

from salmon import cfg
from salmon.converter import downconverting as dc
from salmon.converter.conversions import conversion_of
from salmon.converter.tiers import Kind, TierPlan, tier_plan
from salmon.errors import UploadError
from salmon.tagger.audio_info import gather_audio_info


@pytest.fixture
def sox(monkeypatch) -> list[tuple[str, int, int]]:
    """The real converter, writing a FLAC at each target instead of running sox: (file, rate, bit depth) of each."""
    converted: list[tuple[str, int, int]] = []

    async def convert(items, bit_depth: int) -> None:
        for item in items:
            converted.append((Path(item.dst).name, item.target_rate, bit_depth))
            write_flac(Path(item.dst), rate=item.target_rate, bits=bit_depth)

    monkeypatch.setattr(dc, "_convert_audio_files", convert)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    return converted


def _album(tmp_path: Path, *formats: tuple[int, int]) -> Path:
    """A WEB album with one track per (bit depth, rate), named by them, and a cover."""
    album = tmp_path / "source" / "Album [WEB FLAC]"
    album.mkdir(parents=True)
    for number, (bits, rate) in enumerate(formats, 1):
        write_flac(album / f"{number:02d}. {bits}-{rate / 1000:g}.flac", rate=rate, bits=bits, title=str(number))
    (album / "cover.jpg").write_bytes(b"jpeg")
    return album


def _plan(kind: Kind, album: Path) -> TierPlan:
    plan = tier_plan(kind, gather_audio_info(str(album)))
    assert isinstance(plan, TierPlan), plan
    return plan


def _convert(album: Path, tmp_path: Path, plan: TierPlan, targets=None) -> Path:
    targets = plan.file_targets() if targets is None else targets
    _rate, folder = anyio.run(
        lambda: dc.convert_folder(
            str(album), plan.bit_depth, plan.label[1], output_dir=str(tmp_path / "out"), targets=targets
        )
    )
    return Path(folder)


def _formats(folder: Path) -> dict[str, tuple[int, int]]:
    return {name: (info["precision"], info["sample rate"]) for name, info in gather_audio_info(str(folder)).items()}


def test_a_24bit_plan_converts_only_the_tracks_above_its_tier(sox, tmp_path: Path) -> None:
    album = _album(tmp_path, (24, 88200), (24, 96000), (24, 192000))
    plan = _plan("24bit", album)

    folder = _convert(album, tmp_path, plan)

    assert sox == [("03. 24-192.flac", 96000, 24)]
    for name in ("01. 24-88.2.flac", "02. 24-96.flac", "cover.jpg"):
        assert (folder / name).read_bytes() == (album / name).read_bytes()
    assert _formats(folder) == dict(plan.output)
    record = conversion_of(str(folder))
    assert record is not None
    assert (record["bit_depth"], record["sample_rate"]) == (24, 96000)
    assert folder.name == "Album [WEB 24-96]"


def test_a_16bit_plan_copies_the_16_bit_tracks_and_converts_the_others_at_their_rate(sox, tmp_path: Path) -> None:
    album = _album(tmp_path, (16, 44100), (24, 48000))
    plan = _plan("16bit", album)

    folder = _convert(album, tmp_path, plan)

    assert sox == [("02. 24-48.flac", 48000, 16)]
    assert (folder / "01. 16-44.1.flac").read_bytes() == (album / "01. 16-44.1.flac").read_bytes()
    assert _formats(folder) == {"01. 16-44.1.flac": (16, 44100), "02. 24-48.flac": (16, 48000)}


@pytest.mark.parametrize("change", ["a track renamed", "a track added"])
def test_a_plan_whose_tracks_are_not_the_albums_is_refused_and_nothing_is_written(
    sox, tmp_path: Path, change: str
) -> None:
    album = _album(tmp_path, (24, 88200), (24, 96000), (24, 192000))
    plan = _plan("24bit", album)
    if change == "a track renamed":
        (album / "03. 24-192.flac").rename(album / "03. renamed.flac")
    else:
        write_flac(album / "04. 24-192.flac", rate=192000, bits=24)

    with pytest.raises(UploadError, match="its tracks changed since its conversion was planned"):
        _convert(album, tmp_path, plan)

    assert sox == []
    assert not (tmp_path / "out").exists()


def test_a_planned_target_above_a_tracks_rate_is_refused_and_nothing_is_written(sox, tmp_path: Path) -> None:
    album = _album(tmp_path, (24, 88200), (24, 96000), (24, 192000))
    plan = _plan("24bit", album)
    # Replaced under its name by one at 48 kHz once its conversion was planned: its 96 kHz target would be up.
    write_flac(album / "03. 24-192.flac", rate=48000, bits=24)

    with pytest.raises(UploadError, match=r"03\. 24-192\.flac is at 48 kHz now, below its planned 96 kHz"):
        _convert(album, tmp_path, plan)

    assert sox == []
    assert not (tmp_path / "out").exists()


def test_a_conversion_made_with_the_same_plan_is_reused(sox, tmp_path: Path) -> None:
    album = _album(tmp_path, (24, 88200), (24, 96000), (24, 192000))
    plan = _plan("24bit", album)
    first = _convert(album, tmp_path, plan)
    sox.clear()

    again = _convert(album, tmp_path, plan)

    assert (again, sox) == (first, [])
