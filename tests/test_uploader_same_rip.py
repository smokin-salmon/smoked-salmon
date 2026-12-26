"""Whether the files of an upload are the rip of the FLAC its transcodes would cite (#1231).

The decision is a function of the files given and the torrent's fileList, which the group the run fetched already
holds: no request of its own.
"""

import html
import json
import os
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers.conversion_descriptions import conversion_description
from helpers.uploader_dry_run import GROUP_ID, RENAMED
from mutagen.flac import FLAC
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_only_missing import TwoSites, _requests
from test_uploader_reviewed_edition import WEB_FLAC, GroupTracker, _up

from salmon import interaction
from salmon.common.file_list import file_list
from salmon.uploader import conversion_upload
from salmon.uploader.description_context import downconversion, transcode
from salmon.uploader.given_files import given_audio_files, rip_differences

pytestmark = pytest.mark.usefixtures("image_uploads")

FIXTURES = Path(__file__).parent / "fixtures" / "cross_upload"


def _torrent(*files: tuple[str, int]) -> dict[str, Any]:
    return {"id": 11, "fileList": "|||".join(f"{name}{{{{{{{size}}}}}}}" for name, size in files)}


ALBUM = {"01 - one.flac": 100, "02 - two.flac": 200}
TORRENT = _torrent(("01 - one.flac", 100), ("02 - two.flac", 200), ("cover.jpg", 5), ("Album.log", 7))


def test_the_same_audio_files_match() -> None:
    assert rip_differences(ALBUM, TORRENT) == []


def test_a_file_of_another_size_differs() -> None:
    assert rip_differences({**ALBUM, "02 - two.flac": 201}, TORRENT) == ["02 - two.flac is 201 bytes, not 200"]


def test_a_missing_file_differs() -> None:
    assert rip_differences({"01 - one.flac": 100}, TORRENT) == ["missing 02 - two.flac"]


def test_an_extra_audio_file_differs() -> None:
    assert rip_differences({**ALBUM, "03 - three.flac": 300}, TORRENT) == ["not in the torrent: 03 - three.flac"]


def test_files_other_than_audio_do_not_count() -> None:
    # The torrent's cover and log are not in the given files, which hold only audio.
    assert rip_differences(ALBUM, _torrent(("01 - one.flac", 100), ("02 - two.flac", 200))) == []


def test_a_renamed_copy_shows_its_own_names_beside_the_torrents() -> None:
    renamed = {"01. one.flac": 100, "02. two.flac": 200}

    assert rip_differences(renamed, TORRENT)[:3] == [
        "missing 01 - one.flac",
        "not in the torrent: 01. one.flac",
        "missing 02 - two.flac",
    ]


def test_disc_subfolders_are_compared_by_path() -> None:
    torrent = _torrent(("CD 1/01.flac", 100), ("CD 2/01.flac", 200))

    assert rip_differences({"CD 1/01.flac": 100, "CD 2/01.flac": 200}, torrent) == []
    assert rip_differences({"CD 1/01.flac": 100, "CD 1/02.flac": 200}, torrent) == [
        "missing CD 2/01.flac",
        "not in the torrent: CD 1/02.flac",
    ]


def test_html_entities_and_decomposed_names_are_the_same_name() -> None:
    torrent = _torrent(("01 - Rock &amp; Roll.flac", 100), (unicodedata.normalize("NFD", "02 - Café.flac"), 200))

    assert rip_differences({"01 - Rock & Roll.flac": 100, "02 - Café.flac": 200}, torrent) == []


@pytest.mark.parametrize("file_list", [None, "", "garbage"])
def test_a_file_list_that_cannot_be_read_differs(file_list: str | None) -> None:
    assert rip_differences(ALBUM, {"id": 11, "fileList": file_list}) == ["its file list is empty or could not be read"]


def test_files_that_could_not_be_read_differ() -> None:
    assert rip_differences(None, TORRENT) == ["your files could not be read"]


@pytest.mark.parametrize("site", ["red", "ops"])
def test_the_recorded_group_responses_are_read(site: str) -> None:
    group = json.loads((FIXTURES / f"{site}-torrentgroup.json").read_text())
    torrent = next(t for t in group.get("response", group)["torrents"] if t["format"] == "FLAC")
    entries = [entry.rsplit("{{{", 1) for entry in torrent["fileList"].split("|||")]
    files = {html.unescape(name): int(size.rstrip("}")) for name, size in entries if name.endswith(".flac")}
    assert len(files) > 1

    assert rip_differences(files, torrent) == []
    first = next(iter(files))
    assert rip_differences({**files, first: files[first] + 1}, torrent) == [
        f"{first} is {files[first] + 1} bytes, not {files[first]}"
    ]


def test_the_given_files_are_the_audio_files_by_posix_path_and_size(tmp_path) -> None:
    (tmp_path / "CD 1").mkdir()
    (tmp_path / "CD 1" / "01.flac").write_bytes(b"x" * 3)
    (tmp_path / unicodedata.normalize("NFD", "02 - Café.flac")).write_bytes(b"x" * 5)
    (tmp_path / "cover.jpg").write_bytes(b"jpeg")
    (tmp_path / "._01.flac").write_bytes(b"apple")

    assert given_audio_files(str(tmp_path)) == {"CD 1/01.flac": 3, "02 - Café.flac": 5}


def test_two_names_that_normalize_alike_give_no_files(tmp_path) -> None:
    # Two tracks on a file system that tells the forms apart: one key for both would hide one of them.
    (tmp_path / unicodedata.normalize("NFC", "01 - Café.flac")).write_bytes(b"x")
    (tmp_path / unicodedata.normalize("NFD", "01 - Café.flac")).write_bytes(b"x")
    if len(os.listdir(tmp_path)) < 2:
        pytest.skip("this file system normalizes names")

    assert given_audio_files(str(tmp_path)) is None


def test_a_folder_that_cannot_be_read_gives_no_files(tmp_path) -> None:
    (tmp_path / "CD 1").mkdir()
    (tmp_path / "CD 1" / "01.flac").write_bytes(b"x")
    os.chmod(tmp_path / "CD 1", 0)
    try:
        if os.access(tmp_path / "CD 1", os.R_OK):
            pytest.skip("running as a user that reads any folder")
        assert given_audio_files(str(tmp_path)) is None
    finally:
        os.chmod(tmp_path / "CD 1", 0o755)


# The descriptions: each place a held torrent is cited today says, with no URL, that the uploader's own FLAC is the
# source.

OWN_SOURCE = "[b]Source:[/b] the uploader's own FLAC of this release\n"
HELD = "https://tracker.test/torrents.php?torrentid=11"


@pytest.mark.parametrize("bitrate", ["V0", "320"])
def test_a_transcode_of_the_uploaders_own_flac_cites_no_torrent(bitrate: str) -> None:
    def described(url: str | None) -> str:
        return conversion_description(transcode(url, bitrate, with_source=True))  # type: ignore[arg-type]

    description = described(None)

    assert description.startswith(OWN_SOURCE)
    assert "torrents.php" not in description
    assert described(HELD).startswith(f"[b]Source:[/b] {HELD}\n")


def test_a_16_bit_flac_of_the_uploaders_own_24_bit_flac_cites_no_torrent() -> None:
    def described(url: str | None) -> str:
        return conversion_description(downconversion(url, 44100, 16, with_source=True))

    description = described(None)

    assert OWN_SOURCE in description
    assert "torrents.php" not in description
    assert f"[b]Source:[/b] {HELD}\n" in described(HELD)


# `m` at the group question: a tracker whose edition holds the FLAC gets only the missing transcodes, made from our
# files. The runs go against the local fake tracker of helpers.uploader_dry_run, never a real one.

QUESTION = "Are your files the same rip as that torrent?"
HELD_URL = "/torrents.php?torrentid=11"  # After the fake tracker's own address
OTHER_RIP = {**WEB_FLAC, "fileList": "01 - one.flac{{{1}}}|||02 - two.flac{{{2}}}|||cover.jpg{{{4}}}"}


def _answering(monkeypatch, answer: bool | None) -> list[str]:
    """Answer the same-rip question with answer (None: fail the test if it is asked), and the others as the run
    does. Returns the same-rip questions asked."""
    asked: list[str] = []
    real = interaction.confirm

    async def confirm(text: str, **kwargs: Any) -> bool:
        if QUESTION not in text:
            return await real(text, **kwargs)
        asked.append(text)
        assert answer is not None, "the same-rip question was asked"
        return answer

    monkeypatch.setattr(interaction, "confirm", confirm)
    return asked


def _upload_posts(tracker: Any) -> list[dict[str, Any]]:
    posts = [sent for sent in tracker.sent if sent.method == "POST" and sent.query.get("action") == "upload"]
    return [dict(sent.fields) for sent in posts]


def _missing_run(monkeypatch, tmp_path, held: dict[str, Any], *, yes_all: bool = True, **fakes: Any):
    # RED only: the group (1) the search finds, then the group question's default, only what is missing.
    return _up(
        monkeypatch,
        tmp_path,
        TwoSites({"RED": [held]}),
        trackers=("RED",),
        input="1\n\n" + "\n" * 20,
        yes_all=yes_all,
        **fakes,
    )


def _cites(posts: list[dict[str, Any]]) -> bool:
    """Whether the transcodes cite the held FLAC; else they are checked to describe our own, with no link to it."""
    assert [f"{post['format']} {post['bitrate']}" for post in posts] == ["MP3 320", "MP3 V0 (VBR)"]
    descriptions = [str(post["release_desc"]) for post in posts]
    if all(description.startswith("[b]Source:[/b] http") and HELD_URL in description for description in descriptions):
        return True
    assert all(description.startswith(OWN_SOURCE) for description in descriptions), descriptions
    assert not any("torrentid=11" in description for description in descriptions), descriptions
    return False


@pytest.mark.parametrize("yes_all", [True, False])
def test_m_with_the_held_flacs_files_cites_it_unasked(monkeypatch, tmp_path, yes_all: bool) -> None:
    asked = _answering(monkeypatch, None)
    run = _missing_run(monkeypatch, tmp_path, WEB_FLAC, yes_all=yes_all)

    assert run.result.exit_code == 0, run.result.output
    assert asked == []
    assert _cites(_upload_posts(run.tracker))
    assert "Your audio files are not those of" not in run.result.output


@pytest.mark.parametrize("answer", [True, False])
def test_m_with_other_files_asks_whether_they_are_the_same_rip(monkeypatch, tmp_path, answer: bool) -> None:
    asked = _answering(monkeypatch, answer)
    run = _missing_run(monkeypatch, tmp_path, OTHER_RIP, yes_all=False)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert len(asked) == 1
    assert _cites(_upload_posts(run.tracker)) is answer
    # The torrent, its link and the differences are shown first.
    assert f"{HELD_URL}:" in output and "Your audio files are not those of" in output
    assert "2020 / Label / CAT1 / WEB / FLAC / Lossless" in output
    assert "01 - one.flac is " in output and "bytes, not 1" in output
    assert "A retagged or renamed copy of the same rip differs too." in output


def test_m_with_other_files_and_yyy_describes_our_own_flac(monkeypatch, tmp_path) -> None:
    asked = _answering(monkeypatch, None)
    run = _missing_run(monkeypatch, tmp_path, OTHER_RIP)

    assert run.result.exit_code == 0, run.result.output
    assert asked == []
    assert not _cites(_upload_posts(run.tracker))
    assert "With -yyy (upload.yes_all), the transcodes are described as made from your own FLAC." in run.result.output


def test_m_sends_the_same_requests_whether_it_cites_the_held_flac_or_not(monkeypatch, tmp_path) -> None:
    (tmp_path / "same").mkdir()
    (tmp_path / "other").mkdir()
    same = _missing_run(monkeypatch, tmp_path / "same", WEB_FLAC).tracker
    other = _missing_run(monkeypatch, tmp_path / "other", OTHER_RIP).tracker

    assert _requests(same) == _requests(other)
    # Only the descriptions differ: the same group, edition and formats.
    cited, own = _upload_posts(same), _upload_posts(other)
    assert len(cited) == len(own) == 2
    for with_link, without in zip(cited, own, strict=True):
        assert with_link["release_desc"] != without["release_desc"]
        assert {k: v for k, v in with_link.items() if k not in ("release_desc", "file_input")} == {
            k: v for k, v in without.items() if k not in ("release_desc", "file_input")
        }


async def _retag_past_the_padding(path: str, *_args: Any, **_kwargs: Any) -> None:
    """Stands in for tag_files: a tag too long for the padding, so every FLAC of the folder grows."""
    for name in os.listdir(path):
        if name.endswith(".flac"):
            tagged = FLAC(os.path.join(path, name))
            tagged["comment"] = "x" * 10_000
            tagged.save()


def test_the_files_are_compared_as_given_before_the_review_retags_them(monkeypatch, tmp_path) -> None:
    asked = _answering(monkeypatch, None)
    run = _missing_run(monkeypatch, tmp_path, WEB_FLAC, tag_files=_retag_past_the_padding)

    assert run.result.exit_code == 0, run.result.output
    album = tmp_path / RENAMED
    assert given_audio_files(str(album)) != {
        name: size for name, size in file_list(WEB_FLAC).items() if name.endswith(".flac")
    } and given_audio_files(str(album))
    assert asked == []
    assert _cites(_upload_posts(run.tracker))


# --skip-flac-upload: the group given with -g holds the FLAC the transcodes are filed against.


def _skip_flac_run(monkeypatch, tmp_path, held: dict[str, Any], *, yes_all: bool = True):
    # The group given with -g is confirmed (y), then the rest as asked.
    return _up(
        monkeypatch,
        tmp_path,
        GroupTracker([held]),
        args=("-g", str(GROUP_ID), "--skip-flac-upload"),
        trackers=("RED",),
        input="y\n" + "\n" * 20,
        yes_all=yes_all,
    )


@pytest.mark.parametrize("yes_all", [True, False])
def test_skip_flac_upload_with_the_held_flacs_files_cites_it_unasked(monkeypatch, tmp_path, yes_all: bool) -> None:
    asked = _answering(monkeypatch, None)
    run = _skip_flac_run(monkeypatch, tmp_path, WEB_FLAC, yes_all=yes_all)

    assert run.result.exit_code == 0, run.result.output
    assert asked == []
    assert _cites(_upload_posts(run.tracker))


@pytest.mark.parametrize("answer", [True, False])
def test_skip_flac_upload_with_other_files_asks_whether_they_are_the_same_rip(
    monkeypatch, tmp_path, answer: bool
) -> None:
    asked = _answering(monkeypatch, answer)
    run = _skip_flac_run(monkeypatch, tmp_path, OTHER_RIP, yes_all=False)

    output = run.result.output
    assert run.result.exit_code == 0, output
    assert len(asked) == 1
    assert _cites(_upload_posts(run.tracker)) is answer
    assert "Your audio files are not those of" in output and "2020 / Label / CAT1 / WEB / FLAC / Lossless" in output
    assert ("transcoding from your own FLAC" in output) is not answer
    assert all(("groupid", str(GROUP_ID)) in post.items() for post in _upload_posts(run.tracker))


def test_skip_flac_upload_with_other_files_and_yyy_describes_our_own_flac(monkeypatch, tmp_path) -> None:
    asked = _answering(monkeypatch, None)
    run = _skip_flac_run(monkeypatch, tmp_path, OTHER_RIP)

    assert run.result.exit_code == 0, run.result.output
    assert asked == []
    assert not _cites(_upload_posts(run.tracker))


def test_skip_flac_upload_sends_the_same_requests_whether_it_cites_the_held_flac_or_not(monkeypatch, tmp_path) -> None:
    (tmp_path / "same").mkdir()
    (tmp_path / "other").mkdir()
    same = _skip_flac_run(monkeypatch, tmp_path / "same", WEB_FLAC).tracker
    other = _skip_flac_run(monkeypatch, tmp_path / "other", OTHER_RIP).tracker

    def requests(tracker: Any) -> list[tuple[str, str, str]]:
        return [(sent.method, sent.path, sent.query.get("action") or "") for sent in tracker.sent]

    assert requests(same) == requests(other)
    cited, own = _upload_posts(same), _upload_posts(other)
    assert len(cited) == len(own) == 2
    for with_link, without in zip(cited, own, strict=True):
        assert with_link["release_desc"] != without["release_desc"]
        assert {k: v for k, v in with_link.items() if k not in ("release_desc", "file_input")} == {
            k: v for k, v in without.items() if k not in ("release_desc", "file_input")
        }


# The lossy master's report on each transcode names its source too.


@pytest.mark.parametrize("base_url", [None, HELD], ids=["own", "held"])
def test_a_transcodes_lossy_comment_names_its_source(monkeypatch, tmp_path, base_url: str | None) -> None:
    sent: list[dict[str, Any]] = []
    made = tmp_path / "Album [V0]"

    async def upload(*_args: Any, **kwargs: Any) -> tuple[int, int, str, None, str]:
        sent.append(kwargs)
        return 1, GROUP_ID, "", None, "https://tracker.test/torrents.php?torrentid=1"

    async def made_folder(*_args: Any, **_kwargs: Any) -> str:
        return str(made)

    monkeypatch.setattr(conversion_upload, "transcode_folder", made_folder)
    monkeypatch.setattr(conversion_upload, "_placed_conversion", made_folder)
    monkeypatch.setattr(conversion_upload, "_output_dir", lambda *_a: str(tmp_path))
    monkeypatch.setattr(conversion_upload, "upload_and_report", upload)
    nothing: Any = None

    async def run() -> None:
        await conversion_upload.execute_downconversion_tasks(
            [{"name": "MP3 V0", "action": "transcode", "encoding": "V0"}],
            str(tmp_path / "Album"),
            SimpleNamespace(site_code="RED", site_string="RED"),  # type: ignore[arg-type]
            GROUP_ID,
            {"format": "FLAC", "encoding": "Lossless"},
            nothing,
            {},
            False,
            True,
            nothing,
            nothing,
            "Approved as lossy",
            nothing,
            nothing,
            nothing,
            "WEB",
            base_url,
            max_path_length=255,
        )

    anyio.run(run)

    [kwargs] = sent
    source = "the uploader's own FLAC of this release" if base_url is None else base_url
    assert kwargs["override_lossy_comment"].startswith(f"Transcode of {source}\n[hide=")
    # No original torrent is named when there is none on the site.
    assert ("of original torrent" in kwargs["override_lossy_comment"]) is (base_url is not None)
    assert kwargs["conversion"].source == source and kwargs["conversion"].with_source
