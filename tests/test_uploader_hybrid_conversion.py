"""A hybrid WEB release's conversion by tier (#1282): made by its plan, uploaded as a hybrid, its plan said in the menu
and while it is made."""

from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import anyio
import asyncclick as click
import pytest
from helpers.album_files import write_flac
from helpers.interaction_typed_sites import ask
from helpers.uploader_dry_run import (
    METADATA,
    RLS_DATA,
    _returning,
    _returning_async,
    _run_up,
    _track,
)
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture)
)
from torf import Torrent

import salmon.trackers
from salmon import cfg, interaction
from salmon.converter import downconverting as dc
from salmon.converter.downconverting import BitDepth
from salmon.converter.tiers import TierPlan
from salmon.errors import UploadError
from salmon.tagger import audio_info
from salmon.tagger.audio_info import gather_audio_info
from salmon.trackers.ops import OpsApi
from salmon.uploader import conversion_choice, conversion_upload
from salmon.uploader.description import generate_t_description, upload_footer
from salmon.uploader.description_context import downconversion

if TYPE_CHECKING:
    from salmon.uploader.seedbox import UploadManager

WEB = {"format": "FLAC", "encoding": "24bit Lossless", "source": "WEB"}
HYBRID = "24bit 96.0 kHz (hybrid)"
LINES = [
    "already at 88.2 kHz, left as it is: 01. 24-88.2.flac",
    "already at 96 kHz, left as it is: 02. 24-96.flac",
    "192 kHz to 96 kHz, its own family's rate in the 88.2/96 kHz tier: 03. 24-192.flac",
]


def _album(tmp_path: Path) -> Path:
    """A WEB album at 24/88.2, 24/96 and 24/192, and a cover."""
    album = tmp_path / "Album [WEB FLAC]"
    album.mkdir()
    for number, rate in enumerate((88200, 96000, 192000), 1):
        write_flac(album / f"{number:02d}. 24-{rate / 1000:g}.flac", rate=rate, bits=24, title=str(number))
    (album / "cover.jpg").write_bytes(b"jpeg")
    return album


def _tracks() -> dict[str, dict[str, Any]]:
    return {
        f"{number:02d}. 24-{rate / 1000:g}.flac": {"precision": 24, "sample rate": rate, "channels": 2}
        for number, rate in enumerate((88200, 96000, 192000), 1)
    }


def _hybrid_task(track_data: dict[str, Any]) -> dict[str, Any]:
    options = conversion_choice.get_downconversion_options(WEB, track_data, quiet=True, rules=OpsApi.TAG_RULES)
    (task,) = [option for option in options if option["name"] == HYBRID]
    return task


def test_a_hybrid_conversion_is_made_by_its_plan_and_uploaded_as_a_hybrid(monkeypatch, capsys, tmp_path) -> None:
    album = _album(tmp_path)
    track_data = gather_audio_info(str(album))
    task = _hybrid_task(track_data)
    sox: list[tuple[str, int]] = []
    uploads: list[dict[str, Any]] = []
    described: list[Any] = []

    async def convert(items, bit_depth: int) -> None:
        for item in items:
            sox.append((Path(item.dst).name, item.target_rate))
            write_flac(Path(item.dst), rate=item.target_rate, bits=bit_depth)

    async def upload_and_report(_site, path, _group_id, _metadata, _cover, tracks, hybrid, *_args, **kwargs):
        uploads.append({"path": path, "tracks": tracks, "hybrid": hybrid, **kwargs})
        return 1, 5, "", None, "https://tracker.test/torrents.php?torrentid=2"

    def generate_t_description(_metadata, _tracks, hybrid, *args):
        described.append((hybrid, args[-1]))
        return "desc"

    async def check(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(cfg.directory, "download_directory", str(tmp_path))
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    monkeypatch.setattr(dc, "_convert_audio_files", convert)
    monkeypatch.setattr(conversion_upload, "upload_and_report", upload_and_report)
    monkeypatch.setattr(conversion_upload, "check_folder_structure", check)
    monkeypatch.setattr(conversion_upload, "generate_t_description", generate_t_description)
    anyio.run(
        lambda: conversion_upload.execute_downconversion_tasks(
            [task],
            str(album),
            OpsApi(),
            5,
            {"scene": False},
            None,
            track_data,
            True,
            False,
            None,
            None,
            None,
            None,
            None,
            cast("UploadManager", cast("object", None)),
            "WEB",
            "https://tracker.test/torrents.php?torrentid=1",
        )
    )

    # Only the track above the tier went through sox; the others were copied.
    assert sox == [("03. 24-192.flac", 96000)]
    (upload,) = uploads
    assert upload["hybrid"] is True
    assert {name: track["sample rate"] for name, track in upload["tracks"].items()} == {
        "01. 24-88.2.flac": 88200,
        "02. 24-96.flac": 96000,
        "03. 24-192.flac": 96000,
    }
    assert upload["conversion"].sample_rates == (96000,)
    assert [(hybrid, conversion.sample_rates) for hybrid, conversion in described] == [(True, (96000,))]
    output = click.unstyle(capsys.readouterr().out)
    assert f"Processing: {HYBRID}\n" + "".join(f"  {line}\n" for line in LINES) in output


def test_the_menu_lists_a_hybrid_options_plan_under_it(monkeypatch, capsys) -> None:
    async def none(*_args: Any, **_kwargs: Any) -> str:
        return "0"

    monkeypatch.setattr(click, "prompt", none)
    monkeypatch.setattr(cfg.upload, "conversions", ["24bit"])

    anyio.run(lambda: conversion_choice.prompt_downconversion_choice(WEB, _tracks(), rules=OpsApi.TAG_RULES))

    output = click.unstyle(capsys.readouterr().out)
    assert f"  1. {HYBRID}\n" + "".join(f"       {line}\n" for line in LINES) + "  2. 16bit 48.0 kHz\n" in output


@pytest.mark.parametrize("held", [frozenset({HYBRID}), frozenset()], ids=["held", "not-held"])
def test_the_web_card_of_a_hybrid_option_carries_its_plan(monkeypatch, held: frozenset[str]) -> None:
    async def menu() -> Any:
        return await conversion_choice.prompt_downconversion_choice(WEB, _tracks(), held, rules=OpsApi.TAG_RULES)

    _result, _terminal, described = ask(monkeypatch, menu, ["0"])

    options = described.options[0]
    assert options is not None
    # One row per reason, its files then the reason: the web shows a card's fields one per line. The note says
    # only the dupe risk, in the warning colour.
    plan = tuple((line.rpartition(": ")[2], line.rpartition(": ")[0]) for line in LINES)
    sixteen = tuple(
        (name, f"{rate} kHz to 48 kHz, the family most of the tracks going down are in")
        for rate, name in (("88.2", "01. 24-88.2.flac"), ("96", "02. 24-96.flac"), ("192", "03. 24-192.flac"))
    )
    dupe = "DUPE RISK: this edition already has it" if held else None
    assert [option.card for option in options.items][:4] == [
        interaction.Card(fields=plan, note=dupe),
        interaction.Card(fields=sixteen),
        None,
        None,
    ]


def test_with_yyy_a_hybrid_option_is_chosen_with_no_question(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "conversions", ["24bit"])

    async def menu() -> Any:
        return await conversion_choice.prompt_downconversion_choice(WEB, _tracks(), rules=OpsApi.TAG_RULES)

    result, terminal, _described = ask(monkeypatch, menu, [], yyy=True)

    assert [task["name"] for task in result] == [HYBRID]
    assert isinstance(result[0]["plan"], TierPlan)
    assert terminal.calls == []


def test_a_folder_whose_tracks_are_not_as_planned_is_not_uploaded(tmp_path) -> None:
    track_data = _tracks()
    task = _hybrid_task(track_data)
    # All at 96 kHz: what a conversion to one rate makes, the 88.2 kHz track brought up.
    folder = tmp_path / "Album [WEB 24-96]"
    folder.mkdir()
    for name in track_data:
        write_flac(folder / name, rate=96000, bits=24)

    with pytest.raises(UploadError, match=r"does not hold its tracks as their conversion was planned \(01\. 24-88\.2"):
        conversion_upload._converted_track_data(str(folder), task, track_data)


SOX = "sox input.flac {depth}output.flac rate -v -L {rate} dither"


@pytest.mark.parametrize(
    ("formats", "bits", "rates", "head"),
    [
        # The 24-bit conversion of a 16/44.1 + 24/192 release: the 16-bit track copied, the other to 96 kHz.
        (((16, 44100), (24, 96000)), 24, (96000,), "24 bit 96.0 kHz"),
        # The 16-bit conversion of a 24/44.1 + 24/48 release: each track at its own rate, two sox commands.
        (((16, 44100), (16, 48000)), 16, (44100, 48000), "16 bit 48.0 kHz"),
    ],
    ids=["24bit", "16bit-two-rates"],
)
def test_a_hybrid_conversion_is_described_by_its_highest_resolution_and_each_tracks(
    monkeypatch, formats, bits: BitDepth, rates: tuple[int, ...], head: str
) -> None:
    monkeypatch.setattr(cfg.upload.description, "bitrates_in_t_desc", False)
    url = "https://tracker.test/torrents.php?id=1"
    tracks = {
        f"0{number}. Track.flac": {"duration": 60 * number, "bit rate": 0, "precision": depth, "sample rate": rate}
        for number, (depth, rate) in enumerate(formats, 1)
    }

    description = generate_t_description(
        metadata={"date": "2025-07-25", "urls": []},
        track_data=tracks,
        hybrid=True,
        metadata_urls=[],
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=None,
        source_url=None,
        conversion=downconversion(url, rates, bits, with_source=True),
    )

    (one_bits, one_rate), (two_bits, two_rate) = formats
    depth = "-R -G -b 16 " if bits == 16 else "-R -G "
    commands = "\n".join(SOX.format(depth=depth, rate=rate) for rate in rates)
    assert description == (
        f"Encode Specifics: {head}\n"
        f"01. Track [i](1:00)[/i] [{one_bits} bit / {one_rate / 1000} kHz]\n"
        f"02. Track [i](2:00)[/i] [{two_bits} bit / {two_rate / 1000} kHz]\n\n"
        f"[b]Source:[/b] {url}\n[b]Transcode process:[/b] [code]{commands}[/code]\n{upload_footer()}"
    )


@pytest.mark.usefixtures("image_uploads")  # The cover goes to the fake image host
def test_on_ops_a_hybrid_web_release_and_its_hybrid_conversion_go_up(monkeypatch, tmp_path) -> None:
    downloads, torrents = tmp_path / "downloads", tmp_path / "torrents"
    downloads.mkdir()
    torrents.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(downloads))
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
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
    monkeypatch.setattr(dc, "_convert_audio_files", sox)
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
    # Both differ in rate, and OPS gets their two uploads and nothing more (#1304).
    posts = [sent for sent in run.tracker.sent if sent.method == "POST"]
    assert [sent.query.get("action") for sent in posts] == ["upload", "upload"]
    uploads = [dict(sent.fields) for sent in posts]
    assert [(str(Torrent.read_stream(form["file_input"][1]).source), form["bitrate"]) for form in uploads] == [
        ("OPS", "24bit Lossless"),
        ("OPS", "24bit Lossless"),
    ]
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
