"""An empty year goes up as one the release does not print only when the user chose it (#1297's review)."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import anyio
import asyncclick as click
import pytest
from helpers.uploader_dry_run import GROUP_ID, _album, _retag, _run_up

import salmon.uploader as uploader
from salmon.tagger import review
from salmon.trackers.base import BaseGazelleApi
from salmon.trackers.dic import DICApi
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi
from salmon.uploader import cover_upload, metadata_review, spectrals


def _stubs(monkeypatch) -> list[str]:
    """Stub everything after the review; returns the folders the files were retagged in."""
    tagged: list[str] = []

    async def returns(value=None):
        return value

    async def tag_files(path, *_args, **_kwargs):
        tagged.append(path)

    # As a failed AI review under -yyy leaves it: the metadata comes back, and nobody was asked.
    monkeypatch.setattr(metadata_review, "review_metadata_with_ai", lambda metadata, *a, **k: returns(metadata))
    monkeypatch.setattr(metadata_review, "tag_files", tag_files)
    monkeypatch.setattr(metadata_review, "check_tags", lambda *a, **k: returns({}))
    monkeypatch.setattr(metadata_review, "rename_folder", lambda path, *a, **k: returns(path))
    monkeypatch.setattr(metadata_review, "rename_files", lambda *a, **k: returns())
    monkeypatch.setattr(metadata_review, "check_folder_structure", lambda *a, **k: returns())
    monkeypatch.setattr(metadata_review, "gather_tags", lambda *a, **k: {})
    monkeypatch.setattr(metadata_review, "gather_audio_info", lambda *a, **k: {})
    monkeypatch.setattr(metadata_review, "process_tag_issues", lambda *a, **k: [])
    return tagged


async def _edit_metadata(path: str, year: int | None) -> dict:
    metadata = {"scene": False, "genres": ["pop"], "year": year, "group_year": year, "label": "Label"}
    _path, edited, _tags, _info = await uploader.edit_metadata(
        path, {}, metadata, None, "WEB", {}, False, False, None, True
    )
    return edited


def test_yes_all_stops_before_the_files_are_touched_when_no_year_was_found(monkeypatch, tmp_path, capsys) -> None:
    tagged = _stubs(monkeypatch)
    monkeypatch.setattr(uploader.cfg.upload, "yes_all", True)

    with pytest.raises(click.exceptions.Exit):
        anyio.run(_edit_metadata, str(tmp_path), None)

    assert tagged == []
    assert "Not uploading it as one that prints no year with -yyy" in click.unstyle(capsys.readouterr().out)


def test_yes_all_goes_on_with_a_year_the_user_left_empty_in_the_years_editor(monkeypatch, tmp_path) -> None:
    tagged = _stubs(monkeypatch)
    monkeypatch.setattr(uploader.cfg.upload, "yes_all", True)

    async def reviewed(metadata, *_args, **_kwargs):
        metadata[review.CHOSEN_UNKNOWN_YEARS] = ["year", "group_year"]
        return metadata

    monkeypatch.setattr(metadata_review, "review_metadata_with_ai", reviewed)

    edited = anyio.run(_edit_metadata, str(tmp_path), None)

    assert tagged == [str(tmp_path)]
    assert edited["year"] is None


def test_a_known_year_goes_on_with_yes_all(monkeypatch, tmp_path) -> None:
    tagged = _stubs(monkeypatch)
    monkeypatch.setattr(uploader.cfg.upload, "yes_all", True)

    anyio.run(_edit_metadata, str(tmp_path), 2012)

    assert tagged == [str(tmp_path)]


def test_a_cd_year_before_1982_typed_after_the_no_year_question_never_reaches_the_files(monkeypatch, tmp_path) -> None:
    tagged = _stubs(monkeypatch)
    monkeypatch.setattr(uploader.cfg.upload, "yes_all", False)
    metadata = {
        "artists": [("Example Artist", "main")],
        "tracks": {"1": {"1": {"artists": [("Example Artist", "main")]}}},
        "rls_type": "Album",
        "genres": ["pop"],
        "source": "CD",
        "label": None,
        "catno": None,
        "format": "FLAC",
        "encoding": "Lossless",
        "scene": False,
        "year": None,
        "group_year": None,
    }

    def confirm(text, *_args, **_kwargs):
        if "Revisit metadata step?" in text:
            raise click.Abort
        # No to "does the release print none?", yes to anything after it.
        return "No year" not in text

    async def edit(_text, **_kwargs):
        return "Year      : 1975\nGroup Year: 1975\n"

    monkeypatch.setattr(review.click, "confirm", confirm)
    monkeypatch.setattr(review.interaction, "edit", edit)

    with pytest.raises(click.Abort):
        anyio.run(uploader.edit_metadata, str(tmp_path), {}, metadata, None, "CD", {}, False, False, None, True)

    assert tagged == []


@pytest.fixture(autouse=True)
def world(monkeypatch, tmp_path) -> None:
    """A download_directory of the test's own."""
    (tmp_path / "downloads").mkdir()
    (tmp_path / "torrents").mkdir()
    monkeypatch.setattr(uploader.cfg.directory, "download_directory", str(tmp_path / "downloads"))
    monkeypatch.setattr(uploader.cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(uploader.cfg.directory, "library_dirs", [])


@dataclass
class Events:
    """What a run did, in order: ("review",), ("tag",), ("image", what) and (site code, method, action)."""

    seen: list[tuple[str, ...]]
    output: str
    exit_code: int

    def of(self, site: str) -> list[tuple[str, ...]]:
        return [event[1:] for event in self.seen if event[0] == site]

    def after_review(self, site: str) -> list[tuple[str, ...]]:
        return [event[1:] for event in self.seen[self.seen.index(("review",)) :] if event[0] == site]

    def uploads(self, site: str) -> int:
        return self.of(site).count(("POST", "upload"))

    def uploaded(self, site: str) -> int:
        """The uploads the tracker took."""
        return self.of(site).count(("uploaded",))


def _run(
    monkeypatch,
    tmp_path: Path,
    trackers: tuple[str, ...],
    years: tuple[int | None, int | None],
    args: tuple[str, ...] = (),
    title: str | None = None,
    answers: str | None = None,
) -> Events:
    """Run `salmon up` against the fake tracker, the review giving `years` (edition's, group's), chosen if empty.

    `title` is one the review changes the release's title to. The run is under -yyy unless `answers` are typed.
    """
    seen: list[tuple[str, ...]] = []
    real_request = BaseGazelleApi._request

    async def request(site: BaseGazelleApi, method: str, url: str, *rest: Any, **kwargs: Any) -> Any:
        params = kwargs.get("params") or (rest[0] if rest else None) or {}
        parts = urlsplit(url)
        action = params.get("action") or dict(parse_qsl(parts.query)).get("action") or parts.path.rsplit("/", 1)[-1]
        seen.append((site.site_code, method, action))
        response = await real_request(site, method, url, *rest, **kwargs)
        if (method, action) == ("POST", "upload"):
            seen.append((site.site_code, "uploaded"))
        return response

    async def reviewed(metadata: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        seen.append(("review",))
        metadata["year"], metadata["group_year"] = years
        # An edition the fake group does not hold, so that our FLAC goes into it.
        metadata["edition_title"] = "Remaster"
        metadata["title"] = title or metadata["title"]
        metadata[review.CHOSEN_UNKNOWN_YEARS] = [key for key in ("year", "group_year") if not metadata[key]]
        return metadata

    async def tag_files(path: str, *rest: Any, **kwargs: Any) -> None:
        seen.append(("tag",))
        await _retag(path, *rest, **kwargs)

    async def upload_cover(*_args: Any, **_kwargs: Any) -> str:
        seen.append(("image", "cover"))
        return "https://img.test/cover.jpg"

    async def upload_spectrals(*_args: Any, **_kwargs: Any) -> None:
        seen.append(("image", "spectrals"))

    async def lossy_comment(*_args: Any, **_kwargs: Any) -> str:
        seen.append(("lossy comment",))
        return "Lossy"

    monkeypatch.setattr(BaseGazelleApi, "_request", request)
    monkeypatch.setattr(cover_upload, "upload_cover", upload_cover)
    monkeypatch.setattr(spectrals, "upload_spectrals", upload_spectrals)
    run = _run_up(
        monkeypatch,
        _album(tmp_path / "Album"),
        tmp_path / "torrents",
        args=args,
        trackers=trackers,
        classes={"RED": RedApi, "OPS": OpsApi, "DIC": DICApi},
        review_metadata_with_ai=reviewed,
        tag_files=tag_files,
        generate_lossy_approval_comment=lossy_comment,
        **({} if answers is None else {"yes_all": False, "input": answers}),
    )
    output = click.unstyle(run.result.output)
    assert run.result.exception is None or isinstance(run.result.exception, SystemExit), output
    return Events(seen, output, run.result.exit_code)


@pytest.mark.parametrize("trackers", [("OPS",), ("OPS", "DIC")])
def test_a_run_no_tracker_can_take_stops_before_the_files_are_touched(monkeypatch, tmp_path, trackers) -> None:
    run = _run(monkeypatch, tmp_path, trackers, (None, 2020))

    assert run.exit_code == 1, run.output
    assert ("tag",) not in run.seen
    assert not [event for event in run.seen if event[0] == "image"]
    assert run.output.count("needs a year") == 1
    assert f"{', '.join(trackers)}" in run.output


def test_a_later_tracker_that_needs_a_year_gets_no_request(monkeypatch, tmp_path) -> None:
    run = _run(monkeypatch, tmp_path, ("RED", "OPS"), (None, None))

    assert run.exit_code == 0, run.output
    assert run.uploaded("RED") > 0, run.output
    assert run.of("OPS") == []
    assert run.output.count("needs a year") == 1


def test_a_first_tracker_that_needs_a_year_is_skipped_for_the_next(monkeypatch, tmp_path) -> None:
    run = _run(monkeypatch, tmp_path, ("OPS", "RED"), (None, None))

    # OPS's group search ran before the review, when no year was settled yet; nothing after it.
    assert run.after_review("OPS") == [], run.output
    assert run.exit_code == 0, run.output
    assert run.uploaded("RED") > 0, run.output
    assert run.output.count("needs a year") == 1


def test_a_first_tracker_that_needs_a_year_is_not_searched_again_after_a_new_title(monkeypatch, tmp_path) -> None:
    run = _run(monkeypatch, tmp_path, ("OPS", "RED"), (None, None), title="Another Album")

    assert run.after_review("OPS") == [], run.output
    assert ("GET", "browse") in run.after_review("RED")
    assert run.exit_code == 0, run.output
    assert run.uploaded("RED") > 0, run.output


def _run_skip_flac(monkeypatch, tmp_path, edition_answer: str) -> Events:
    args = ("--group-id", str(GROUP_ID), "--skip-flac-upload")
    # Typed, not -yyy, which picks no FLAC for a release with no year: the group, the folder name, upload, then
    # the FLAC the transcodes are made from, whether to use its edition fields, and the defaults after it.
    answers = f"\n\n\n1\n{edition_answer}\n" + "\n" * 8
    run = _run(monkeypatch, tmp_path, ("OPS",), (None, 2020), args=args, answers=answers)
    # The review goes on to the files, and the tracker's turn runs.
    assert ("tag",) in run.seen, run.output
    return run


def test_skip_flac_upload_takes_its_year_from_the_flac_on_a_tracker_that_needs_one(monkeypatch, tmp_path) -> None:
    run = _run_skip_flac(monkeypatch, tmp_path, "")

    assert run.uploaded("OPS") > 0, run.output
    assert "needs a year" not in run.output


def test_skip_flac_upload_that_takes_no_year_from_the_flac_is_refused_at_the_form(monkeypatch, tmp_path) -> None:
    run = _run_skip_flac(monkeypatch, tmp_path, "n")

    # Only the form refuses, as the last guard.
    assert "Upload to OPS failed: OPS's upload form needs a year" in run.output
    assert run.output.count("needs a year") == run.output.count("OPS's upload form needs a year")
    assert run.uploads("OPS") == 0


def test_an_unknown_group_year_goes_into_an_existing_group(monkeypatch, tmp_path) -> None:
    run = _run(monkeypatch, tmp_path, ("OPS",), (2020, None), args=("--group-id", str(GROUP_ID)))

    assert run.exit_code == 0, run.output
    assert run.uploaded("OPS") > 0, run.output
    assert "needs a year" not in run.output


@pytest.mark.parametrize("trackers", [("OPS",), ("RED", "OPS")])
def test_an_unknown_group_year_is_refused_for_a_new_group_before_anything_is_sent(
    monkeypatch, tmp_path, trackers
) -> None:
    run = _run(monkeypatch, tmp_path, trackers, (2020, None))

    assert run.uploads("OPS") == 0, run.output
    assert run.output.count("needs a year") == 1
    # RED, where it can go up, uploads the images; nothing is uploaded for OPS, first or later.
    refused = run.output.index("needs a year")
    assert "Uploading torrent" not in run.output[refused:]
    if trackers == ("OPS",):
        assert not [event for event in run.seen if event[0] == "image"]
        # Nothing can go up: the lossy approval comment is not asked for.
        assert ("lossy comment",) not in run.seen
    else:
        assert ("lossy comment",) in run.seen
        assert run.exit_code == 0, run.output
        assert run.uploaded("RED") > 0
        # Refused before its turn, which starts with the request search.
        assert ("GET", "requests") in run.of("RED")
        assert ("GET", "requests") not in run.of("OPS")
