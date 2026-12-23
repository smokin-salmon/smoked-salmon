"""An empty year goes up as one the release does not print only when the user chose it (#1297's review)."""

import anyio
import asyncclick as click
import pytest

import salmon.uploader as uploader
from salmon.tagger import review
from salmon.uploader import metadata_review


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
    metadata = {"scene": False, "genres": ["pop"], "year": year, "group_year": year}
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
