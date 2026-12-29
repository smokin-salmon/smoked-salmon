"""`salmon up` on a 24-bit album at a given sample rate, against helpers.uploader_dry_run's fake tracker (#1300)."""

import copy
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import salmon.uploader
from helpers.uploader_dry_run import METADATA, _album, _returning, _returning_async, _run_up

HI_RES = {"format": "FLAC", "encoding": "24bit Lossless"}


def flac24(torrent_id: int, says: str = "", **fields: Any) -> dict[str, Any]:
    """A 24-bit FLAC of the edition the stubbed review gives, whose folder name says `says`. It is not our rip."""
    return {
        "id": torrent_id,
        "media": "WEB",
        **HI_RES,
        "remastered": True,
        "remasterYear": 2020,
        "remasterTitle": "",
        "remasterRecordLabel": "Label",
        "remasterCatalogueNumber": "CAT1",
        "description": "",
        "filePath": f"Artist - Album (2020) [WEB FLAC] {says}".strip(),
        "fileList": "01 - another rip.flac{{{123456789}}}",
        "size": 2_000_000_000,
        **fields,
    }


def tracks(rate: int, bits: int = 24) -> dict[str, dict[str, Any]]:
    def track(number: int, title: str) -> dict[str, Any]:
        tags = SimpleNamespace(tracknumber=str(number), discnumber=None, artist=["Artist"], title=title)
        return {"sample rate": rate, "precision": bits, "duration": 60, "bit rate": 5_000_000, "t": tags}

    return {"01. one.flac": track(1, "One"), "02. two.flac": track(2, "Two")}


def answering(monkeypatch, question: str, answer: bool) -> list[str]:
    """Answer the yes or no question that has `question` in it, any other with its default; the times it was asked."""
    asked: list[str] = []

    async def confirm(_self: Any, text: str, *, default: bool | None = False, **_kwargs: Any) -> bool:
        if question not in text:
            return bool(default)
        asked.append(text)
        return answer

    monkeypatch.setattr("salmon.interaction.TerminalInteraction.confirm", confirm)
    return asked


def up_24bit(
    monkeypatch,
    tmp_path: Path,
    tracker: Any,
    *args: str,
    rate: int = 192000,
    media: str = "WEB",
    reviewed: dict[str, Any] | None = None,
    files: dict[str, bytes] | None = None,
    **kwargs: Any,
):
    """Run `salmon up` on a 24-bit album whose files are all at `rate`; its conversions are written, not converted.

    `reviewed` changes fields of the release as the review leaves it, `files` go into the album beside its own.
    """
    (tmp_path / "torrents").mkdir(parents=True)
    for name, value in {"download_directory": str(tmp_path), "tmp_dir": None, "library_dirs": []}.items():
        monkeypatch.setattr(salmon.uploader.cfg.directory, name, value)
    metadata = {**copy.deepcopy(METADATA), **HI_RES, "source": media, **(reviewed or {})}
    album = _album(tmp_path / "Album")
    for name, content in (files or {}).items():
        (album / name).write_bytes(content)
    converted: dict[str, tuple[int, int]] = {}

    async def convert_folder(path: str, bit_depth: int, sample_rate: int, output_dir: str | None = None, **_kw: Any):
        made = Path(output_dir or os.path.dirname(path), f"{os.path.basename(path)} [{bit_depth}-{sample_rate}]")
        made.mkdir(exist_ok=True)
        for name in tracks(rate):
            (made / name).write_bytes(b"flac" * bit_depth)
        converted[str(made)] = (sample_rate, bit_depth)
        return sample_rate, str(made)

    def gather_audio_info(path: str, *_args: Any, **_kwargs: Any) -> dict[str, dict[str, Any]]:
        info = tracks(*converted.get(str(path), (rate, 24)))
        return {name: {key: value for key, value in track.items() if key != "t"} for name, track in info.items()}

    kwargs.setdefault("multi_tracker_upload", False)
    return _run_up(
        monkeypatch,
        album,
        tmp_path / "torrents",
        ("-s", media, *args),
        tracker=tracker,
        **{
            "gather_audio_info": gather_audio_info,
            "construct_rls_data": _returning_async({**metadata, "cover": None}),
            "get_metadata": _returning_async((metadata, None)),
            "review_metadata_with_ai": _returning_async(metadata),
            "concat_track_data": _returning(tracks(rate)),
            "convert_folder": convert_folder,
            "check_spectrals": _returning_async((False, None)),
            **kwargs,
        },
    )
