from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import anyio
import pytest
from helpers.conversion_descriptions import more_info

from salmon import cfg
from salmon.uploader.description import generate_description, generate_t_description
from salmon.uploader.upload import collect_logfiles, compile_data_new_group

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi


def _two_track_data() -> dict[str, dict[str, Any]]:
    return {
        "01. Track One.flac": {
            "duration": 200,
            "t": SimpleNamespace(
                discnumber="1/1",
                tracknumber="1",
                artist=["Artist A", "Artist B"],
                title="Track One",
            ),
        },
        "02. Track Two.flac": {
            "duration": 180,
            "t": SimpleNamespace(
                discnumber="1/1",
                tracknumber="2",
                artist=["Artist A"],
                title="Track Two",
            ),
        },
    }


def _base_metadata() -> dict[str, Any]:
    return {"comment": None, "urls": None}


def test_generate_description_wraps_artists_in_bbcode_when_enabled() -> None:
    original = cfg.upload.description.artist_tags_in_tracklist
    try:
        cfg.upload.description.artist_tags_in_tracklist = True
        description = generate_description(_two_track_data(), _base_metadata())
    finally:
        cfg.upload.description.artist_tags_in_tracklist = original

    assert "[artist]Artist A[/artist], [artist]Artist B[/artist] - Track One" in description
    assert "[artist]Artist A[/artist] - Track Two" in description


def test_generate_description_leaves_artists_plain_by_default() -> None:
    original = cfg.upload.description.artist_tags_in_tracklist
    try:
        cfg.upload.description.artist_tags_in_tracklist = False
        description = generate_description(_two_track_data(), _base_metadata())
    finally:
        cfg.upload.description.artist_tags_in_tracklist = original

    assert "[artist]" not in description
    assert "Artist A, Artist B - Track One" in description
    assert "Artist A - Track Two" in description


def test_generate_description_does_not_wrap_artist_with_brackets() -> None:
    original = cfg.upload.description.artist_tags_in_tracklist
    try:
        cfg.upload.description.artist_tags_in_tracklist = True
        track_data = {
            "01. Track One.flac": {
                "duration": 200,
                "t": SimpleNamespace(
                    discnumber="1/1",
                    tracknumber="1",
                    artist=["A [B]"],
                    title="Track One",
                ),
            }
        }
        description = generate_description(track_data, _base_metadata())
    finally:
        cfg.upload.description.artist_tags_in_tracklist = original

    assert "A [B] - Track One" in description
    assert "[artist]A [B][/artist]" not in description


def test_upload_description_default_config_has_artist_tags_off() -> None:
    assert cfg.upload.description.artist_tags_in_tracklist is False


class _FakeGazelleSite:
    def __init__(self, site_string: str, unsupported_artist_roles: frozenset[str] = frozenset()) -> None:
        self.site_string = site_string
        self.release_types = {"Album": 1}
        self.unsupported_artist_roles = unsupported_artist_roles

    def upload_form_fields(self, metadata: dict[str, Any], track_data: dict[str, Any]) -> dict[str, str]:
        return {}


def _upload_group_metadata(**overrides):
    metadata = {
        "title": "Test Album",
        "artists": [("Main Artist", "main"), ("Some Arranger", "arranger")],
        "group_year": 2020,
        "label": "Test Label",
        "catno": None,
        "rls_type": "Album",
        "year": 2020,
        "edition_title": None,
        "format": "FLAC",
        "encoding": "Lossless",
        "encoding_vbr": False,
        "source": "WEB",
        "tags": ["electronic"],
        "comment": None,
        "urls": [],
        "date": None,
    }
    metadata.update(overrides)
    return metadata


def test_compile_data_new_group_keeps_arranger_for_red(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.compression, "use_upc_as_catno", False)
    gazelle_site = cast("BaseGazelleApi", cast("object", _FakeGazelleSite("RED")))
    metadata = _upload_group_metadata()

    data = compile_data_new_group(
        gazelle_site=gazelle_site,
        path="/tmp/does-not-exist",
        metadata=metadata,
        track_data={},
        hybrid=True,
        cover_url=None,
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=None,
    )

    assert data["artists[]"] == ["Main Artist", "Some Arranger"]
    assert data["importance[]"] == [1, 8]
    assert len(data["artists[]"]) == len(data["importance[]"])


def test_compile_data_new_group_drops_arranger_for_dic(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cfg.upload.compression, "use_upc_as_catno", False)
    gazelle_site = cast(
        "BaseGazelleApi",
        cast("object", _FakeGazelleSite("DICMusic", unsupported_artist_roles=frozenset({"arranger"}))),
    )
    metadata = _upload_group_metadata(
        artists=[("Main Artist", "main"), ("Some Arranger", "arranger"), ("Guest Artist", "guest")]
    )

    data = compile_data_new_group(
        gazelle_site=gazelle_site,
        path="/tmp/does-not-exist",
        metadata=metadata,
        track_data={},
        hybrid=True,
        cover_url=None,
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=None,
    )

    assert data["artists[]"] == ["Main Artist", "Guest Artist"]
    assert data["importance[]"] == [1, 2]
    assert len(data["artists[]"]) == len(data["importance[]"])

    captured = capsys.readouterr()
    assert "DICMusic has no Arranger role: not crediting Some Arranger" in captured.out


def test_more_info_leaves_out_the_source_url() -> None:
    source_url = "https://gammenterprises.bandcamp.com/album/cry-fi-dem"
    metadata_urls = [
        source_url,
        "https://www.juno.co.uk/products/riddim-research-lab-vs-lay-cry-fi-dem-vinyl/1094887-01/",
        "https://wordandsound.net/release/160089-GAMM194-Riddim-Research-Lab-vs-Lay-Far--Ant-To-Be-Cry-Fi-Dem",
    ]

    links = more_info(metadata_urls, source_url)

    assert "Bandcamp" not in links
    assert "juno.co.uk" in links
    assert "wordandsound.net" in links


def test_generate_t_description_omits_empty_more_info_after_source_filter() -> None:
    original_icons_in_descriptions = cfg.upload.description.icons_in_descriptions
    original_include_tracklist_in_t_desc = cfg.upload.description.include_tracklist_in_t_desc

    try:
        cfg.upload.description.icons_in_descriptions = False
        cfg.upload.description.include_tracklist_in_t_desc = True

        source_url = "https://gammenterprises.bandcamp.com/album/cry-fi-dem"
        description = generate_t_description(
            metadata={"date": "2025-07-25"},
            track_data={
                "01. Cry Fi Dem (vs Lay-Far).flac": {
                    "duration": 321,
                    "bit rate": 0,
                    "precision": 24,
                    "sample rate": 44100,
                }
            },
            hybrid=False,
            metadata_urls=[source_url],
            spectral_urls=None,
            spectral_ids=None,
            lossy_comment=None,
            source_url=source_url,
        )
    finally:
        cfg.upload.description.icons_in_descriptions = original_icons_in_descriptions
        cfg.upload.description.include_tracklist_in_t_desc = original_include_tracklist_in_t_desc

    assert "[b]Source:[/b] [url=https://gammenterprises.bandcamp.com/album/cry-fi-dem]Bandcamp[/url]" in description
    assert "[b]More info:[/b]" not in description


def _hybrid_tracklist(precision: int | None) -> str:
    """The torrent description of a hybrid release whose one track has this bit depth."""
    return generate_t_description(
        metadata={"date": None},
        track_data={"01. Intro.flac": {"duration": 185, "bit rate": 0, "precision": precision, "sample rate": 44100}},
        hybrid=True,
        metadata_urls=[],
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=None,
        source_url=None,
    )


def test_a_hybrid_tracklist_keeps_a_zero_bit_depth(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.description, "bitrates_in_t_desc", False)

    assert "01. Intro [i](3:05)[/i] [0 bit / 44.1 kHz]\n" in _hybrid_tracklist(0)


def test_a_lossy_hybrid_tracklist_names_no_bit_depth(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.description, "bitrates_in_t_desc", False)

    assert "01. Intro [i](3:05)[/i] [44.1 kHz]\n" in _hybrid_tracklist(None)


def _logs_sent(path) -> list[tuple[str, bytes]]:
    return sorted(anyio.run(collect_logfiles, str(path)))


@pytest.mark.parametrize("name", ["rip.log", "Rip.LOG", "Rip.Log"])
def test_a_log_is_sent_whatever_the_case_of_its_extension(tmp_path, name) -> None:
    # The log checks find a log by name.lower().endswith(".log"); what they check is what is sent (#910).
    (tmp_path / name).write_bytes(b"log")

    assert _logs_sent(tmp_path) == [(name, b"log")]


def test_a_log_named_just_dot_log_is_sent(tmp_path) -> None:
    # Matched by its name: Path.suffix is empty for ".log", which rglob("*.log") did send.
    (tmp_path / ".log").write_bytes(b"log")

    assert _logs_sent(tmp_path) == [(".log", b"log")]


def test_logs_in_a_subfolder_are_sent(tmp_path) -> None:
    (tmp_path / "Logs").mkdir()
    (tmp_path / "Logs" / "CD1.LOG").write_bytes(b"one")
    (tmp_path / "Logs" / "CD2.log").write_bytes(b"two")

    assert _logs_sent(tmp_path) == [("CD1.LOG", b"one"), ("CD2.log", b"two")]


def test_only_logs_are_sent(tmp_path) -> None:
    for name in ("rip.log.txt", "Rip.LOGS", "catalog", "01 Track.flac"):
        (tmp_path / name).write_bytes(b"other")
    # A folder named like a log is searched, not sent.
    (tmp_path / "Extras.log").mkdir()
    (tmp_path / "Extras.log" / "rip.log").write_bytes(b"log")

    assert _logs_sent(tmp_path) == [("rip.log", b"log")]
