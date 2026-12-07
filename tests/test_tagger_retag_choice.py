"""Choosing which tags a retag changes (#1240): the choices, the changes kept out, and what a pass wrote."""

from collections.abc import Callable
from typing import Any

import anyio
import pytest
from helpers.tagger_multi_value_tags import (
    _flac_album,
    _flac_tags,
    _gather,
    _metadata,
    _mp3_album,
    _trackmeta,
    _write_m4a,
)
from test_tagger_multi_value_tags import (
    _formatting,  # noqa: F401 (an autouse fixture)
)

from salmon import cfg, interaction
from salmon.tagger import retagger
from salmon.tagger.retag_choice import changed_choices, label_of, still_written, without_kept
from salmon.tagger.retagger import Change, changed_album_tags, tag_files, writable_track_changes


@pytest.fixture(autouse=True)
def _interactive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg.upload, "yes_all", False)


def _album(tmp_path, **tags: str) -> tuple[Any, dict[str, Any]]:
    """A file with its own ARTIST, DATE and GENRE, and metadata that changes all three."""
    file = _flac_album(tmp_path, ARTIST="Mine", DATE="1999", GENRE="Rock", **tags)
    metadata = _metadata(_trackmeta([("Dree Low", "main")]), genres=("Rap",))
    return file, {**metadata, "scene": False}


Answer = frozenset[str] | None | Callable[[list[str]], frozenset[str]]


def _answering(monkeypatch: pytest.MonkeyPatch, answer: Answer) -> list[tuple[list[str], frozenset[str]]]:
    """The retagger's question, answered with ``answer`` (or what it returns for the choices): what it was asked."""
    asked: list[tuple[list[str], frozenset[str]]] = []

    async def ask_retag(choices: list[str], kept: frozenset[str]) -> frozenset[str] | None:
        asked.append((choices, kept))
        return answer(choices) if callable(answer) else answer

    monkeypatch.setattr(retagger, "ask_retag", ask_retag)
    return asked


def _tag(tmp_path, metadata: dict[str, Any], **kwargs: Any) -> Any:
    return anyio.run(lambda: tag_files(str(tmp_path), _gather(tmp_path), metadata, False, **kwargs))


def _fields(file) -> dict[str, list[str]]:
    fields: dict[str, list[str]] = {}
    for name, value in _flac_tags(file):
        fields.setdefault(name.upper(), []).append(value)
    return fields


def test_select_keeps_the_unticked_tags_in_the_files(monkeypatch, tmp_path, capsys) -> None:
    file, metadata = _album(tmp_path)
    _answering(monkeypatch, frozenset({"artist", "date"}))

    _tag(tmp_path, metadata)

    fields = _fields(file)
    assert fields["ARTIST"] == ["Mine"]
    assert "ARTISTS" not in fields
    assert fields["DATE"] == ["1999"]
    assert fields["GENRE"] == ["Rap"]
    assert fields["ALBUM"] == ["Album"]
    assert "The files keep their own artist/artists, date: the upload" in capsys.readouterr().out


def test_yyy_applies_every_change_without_asking(monkeypatch, tmp_path) -> None:
    file, metadata = _album(tmp_path)
    asked = _answering(monkeypatch, frozenset({"artist"}))

    with interaction.assuming_defaults():
        _tag(tmp_path, metadata)

    fields = _fields(file)
    assert fields["ARTIST"] == ["Dree Low"]
    assert fields["DATE"] == ["2020"]
    assert asked == []


def test_a_kept_removal_leaves_the_tag(monkeypatch, tmp_path) -> None:
    file, metadata = _album(tmp_path, CATALOGNUMBER="C1")
    _answering(monkeypatch, frozenset({"catno"}))

    _tag(tmp_path, metadata, clear={"catno": "C1"})

    assert _fields(file)["CATALOGNUMBER"] == ["C1"]


def test_keeping_every_choice_writes_nothing(monkeypatch, tmp_path, capsys) -> None:
    file, metadata = _album(tmp_path)
    before = _flac_tags(file)
    _answering(monkeypatch, frozenset)

    assert _tag(tmp_path, metadata) is None
    assert _flac_tags(file) == before
    assert "Leaving the files' tags as they are." in capsys.readouterr().out


@pytest.mark.parametrize(("answer", "tracks"), [({"artist"}, False), ({"date"}, True)])
def test_a_kept_artist_returns_no_track_for_the_file_names(monkeypatch, tmp_path, answer, tracks) -> None:
    _file, metadata = _album(tmp_path)
    _answering(monkeypatch, frozenset(answer))

    result = _tag(tmp_path, metadata)

    assert result == ({"01.flac": metadata["tracks"]["1"]["1"]} if tracks else {})


@pytest.mark.parametrize(("answer", "remembered"), [(frozenset({"date"}), {"date"}), (None, {"genre"})])
def test_the_answer_is_remembered_and_a_declined_retag_forgets_nothing(
    monkeypatch, tmp_path, answer, remembered
) -> None:
    _file, metadata = _album(tmp_path)
    asked = _answering(monkeypatch, answer)
    kept = {"genre"}

    _tag(tmp_path, metadata, kept=kept)

    assert asked[0][1] == frozenset({"genre"})
    assert kept == remembered


def test_a_pair_is_one_choice_listed_where_its_first_tag_is() -> None:
    track_changes = {
        "a.flac": [Change("artists", None, ["A"]), Change("title", "x", "y")],
        "b.flac": [Change("artist", "B", "A")],
    }

    choices = changed_choices(track_changes, ["albumartists", "genre"], {"catno": "C"})

    assert choices == ["artist", "title", "albumartist", "genre", "catno"]


def test_without_kept_drops_both_tags_of_a_kept_pair_and_keeps_every_file() -> None:
    album, tracks, clear = without_kept(
        {"albumartist": "A", "albumartists": ["A"], "label": "L"},
        {
            "a.flac": [Change("artist", "B", "A"), Change("artists", None, ["A"])],
            "b.flac": [Change("title", "x", "y")],
        },
        {"catno": "C", "upc": "1"},
        {"albumartist", "artist", "catno"},
    )

    assert album == {"label": "L"}
    assert tracks == {"a.flac": [], "b.flac": [Change("title", "x", "y")]}
    assert clear == {"upc": "1"}


def test_still_written_keeps_what_an_earlier_pass_wrote_to_a_kept_tag() -> None:
    before = {"label": "Old", "catno": "C1"}
    now = {"label": "New", "genre": ["Rap"]}

    assert still_written(before, now, {"label"}) == {"genre": ["Rap"], "label": "Old"}


def test_label_of_names_both_tags_of_a_pair() -> None:
    labels = [label_of(choice) for choice in ("artist", "albumartist", "genre")]

    assert labels == ["artist/artists", "albumartist/albumartists", "genre"]


def test_changed_album_tags_lists_only_what_some_file_would_change(tmp_path) -> None:
    _flac_album(tmp_path, GENRE="Rap", LABEL="Old")
    changes = {"album": "Album", "genre": ["Rap"], "label": "New"}

    assert changed_album_tags(changes, _gather(tmp_path)) == ["album", "label"]


def test_changed_album_tags_skips_albumartists_on_m4a(tmp_path) -> None:
    _write_m4a(tmp_path / "01.m4a", aART=["Dree Low"])
    changes = {"albumartist": "Dree Low", "albumartists": ["Dree Low"]}

    assert changed_album_tags(changes, _gather(tmp_path)) == []


def test_changed_album_tags_skips_a_field_the_format_has_no_place_for(tmp_path) -> None:
    # An MP3 has no field for a catalogue number or a UPC: retag_files writes nothing there.
    _mp3_album(tmp_path)
    changes = {"label": "Label", "catno": "CAT1", "upc": "123"}

    assert changed_album_tags(changes, _gather(tmp_path)) == ["label"]


def test_writable_track_changes_drops_a_tag_the_files_format_has_no_place_for(tmp_path) -> None:
    _flac_album(tmp_path)
    _write_m4a(tmp_path / "02.m4a")
    track_changes = {
        "01.flac": [Change("isrc", None, "X1")],
        "02.m4a": [Change("isrc", None, "X2"), Change("title", "Song", "Song 2")],
    }

    assert writable_track_changes(track_changes, _gather(tmp_path)) == {
        "01.flac": [Change("isrc", None, "X1")],
        "02.m4a": [Change("title", "Song", "Song 2")],
    }


def test_tags_an_mp3_has_no_place_for_are_not_choices(monkeypatch, tmp_path, capsys) -> None:
    _mp3_album(tmp_path)
    metadata = {**_metadata(_trackmeta([("Dree Low", "main")])), "scene": False, "catno": "CAT1", "upc": "123"}
    asked = _answering(monkeypatch, frozenset({"catno"}))

    _tag(tmp_path, metadata)

    choices = asked[0][0]
    assert choices
    assert not {"catno", "upc"} & set(choices)
    assert "keep their own" not in capsys.readouterr().out
