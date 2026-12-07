"""Choosing which tags a retag changes (#1240): the choices, the changes kept out, and what a pass wrote."""

from helpers.tagger_multi_value_tags import _flac_album, _gather, _write_m4a
from test_tagger_multi_value_tags import (
    _formatting,  # noqa: F401 (an autouse fixture)
)

from salmon.tagger.retag_choice import changed_choices, label_of, still_written, without_kept
from salmon.tagger.retagger import Change, changed_album_tags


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
