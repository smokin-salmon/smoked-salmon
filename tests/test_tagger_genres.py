"""Genre standardization: splitting combined genres without breaking whitelisted ones."""

import json
from functools import partial

import anyio
from helpers.interaction_typed_sites import ask, edit_metadata_stubs

import salmon.tagger.metadata as metadata_module
from salmon import cfg
from salmon.common import split_genre
from salmon.tagger.ai_review import apply_ai_metadata_result
from salmon.tagger.pre_data import split_genres
from salmon.tagger.sources import beatport, qobuz
from salmon.tagger.sources.base import standardize_genres
from salmon.uploader import metadata_review
from salmon.uploader.metadata_review import convert_genres


def test_slash_combined_genres_are_split_into_whitelisted_parts():
    # "dancepop" is not a whitelist key; each half is.
    assert sorted(standardize_genres({"Dance / Pop"})) == ["Dance", "Pop"]
    assert sorted(standardize_genres({"Funk / Soul / Disco"})) == ["Disco", "Funk", "Soul"]


def test_ampersand_genres_are_left_whole():
    # Single entries in GENRE_LIST; splitting would invent "Drum" and "Bass".
    assert standardize_genres({"Drum & Bass"}) == ["Drum & Bass"]
    assert standardize_genres({"Rhythm & Blues"}) == ["Rhythm & Blues"]
    # "R&B" keys to "randb", which the whitelist canonicalizes rather than splits.
    assert standardize_genres({"R&B"}) == ["Rhythm & Blues"]


def test_splitting_no_longer_evicts_the_standalone_genre():
    # The combination filter must not discard a standalone genre the release also carries.
    assert sorted(standardize_genres({"Dance", "Dance / Pop"})) == ["Dance", "Pop"]


def test_unknown_genres_survive_and_whitespace_is_dropped():
    assert standardize_genres({"Bhangra"}) == ["Bhangra"]
    assert sorted(standardize_genres({"House /  / Folk"})) == ["Folk", "House"]


def test_convert_genres_normalizes_separators_to_dots():
    assert convert_genres(["Hip-Hop", "Deep_House", "Pop Rock"]) == "Hip.Hop,Deep.House,Pop.Rock"
    assert convert_genres([]) == ""


def test_convert_genres_spells_out_ampersands():
    # GENRE_LIST yields these verbatim; "&" is not a tag character.
    assert convert_genres(["Drum & Bass"]) == "Drum.and.Bass"
    assert convert_genres(["Rhythm & Blues"]) == "Rhythm.and.Blues"
    assert convert_genres(["Rock & Roll"]) == "Rock.and.Roll"
    assert convert_genres(["Singer & Songwriter"]) == "Singer.and.Songwriter"
    assert convert_genres(["R&B"]) == "R.and.B"


def test_convert_genres_collapses_slashes_and_runs():
    assert convert_genres(["Dance / Pop"]) == "Dance.Pop"
    assert convert_genres(["Electronica / Downtempo"]) == "Electronica.Downtempo"


def test_convert_genres_adds_no_decade_by_default():
    assert convert_genres(["House"], 1994) == "House"


def test_convert_genres_adds_the_decade_of_the_year_with_add_decade_tag(monkeypatch):
    monkeypatch.setattr(cfg.upload, "add_decade_tag", True)
    assert convert_genres(["House"], 1994) == "House,1990s"
    assert convert_genres(["Disco"], "1979") == "Disco,1970s"
    assert convert_genres(["House"], 2000) == "House,2000s"
    assert convert_genres([], 2026) == "2020s"
    assert convert_genres(["House", "1990s"], 1994) == "House,1990s"


def test_convert_genres_adds_no_decade_for_a_year_that_is_not_four_digits(monkeypatch):
    monkeypatch.setattr(cfg.upload, "add_decade_tag", True)
    for year in (None, "", "not a year", "19 94", 999, 10000):
        assert convert_genres(["House"], year) == "House"


def test_the_decade_is_left_out_past_200_bytes_of_tags(monkeypatch, capsys):
    monkeypatch.setattr(cfg.upload, "add_decade_tag", True)
    # Two-byte letters: the limit is bytes, not characters.
    two_bytes = "\u00e9"
    fits = convert_genres([two_bytes * 97], 1994)
    fits_out = capsys.readouterr().out
    too_long = convert_genres([two_bytes * 97 + "x"], 1994)
    too_long_out = capsys.readouterr().out
    assert fits == two_bytes * 97 + ",1990s"
    assert fits_out == ""
    assert too_long == two_bytes * 97 + "x"
    assert "Not adding the 1990s tag: a new group's tags take at most 200 bytes." in too_long_out


def test_the_upload_tags_carry_the_group_years_decade(monkeypatch, tmp_path):
    monkeypatch.setattr(cfg.upload, "add_decade_tag", True)
    edit_metadata_stubs(monkeypatch)
    metadata = {"scene": False, "genres": ["Pop"], "year": "2026", "group_year": "1994"}
    site = partial(
        metadata_review.edit_metadata,
        str(tmp_path),
        {},
        metadata,
        None,
        "WEB",
        {},
        False,
        False,
        None,
        skip_integrity_check=True,
    )
    result, _terminal, _described = ask(monkeypatch, site, [], yyy=True)
    assert result[1]["tags"] == "Pop,1990s"


def test_split_genre_never_splits_on_an_ampersand():
    # "&" is a separator for artists but not for genres; the whitelist stores these whole.
    assert split_genre("Drum & Bass") == ["Drum & Bass"]
    assert split_genre("Rock & Roll") == ["Rock & Roll"]
    assert split_genre("R&B") == ["R&B"]


def test_split_genre_splits_the_genre_separators():
    assert split_genre("Dance / Pop") == ["Dance", "Pop"]
    assert split_genre("Rock; Pop, Jazz") == ["Rock", "Pop", "Jazz"]
    assert split_genre("House") == ["House"]
    assert split_genre("  ") == []


def test_split_genre_treats_an_ampersand_after_a_separator_as_part_of_it():
    # Discogs's list style; "&" alone still never splits.
    assert split_genre("Folk, World, & Country") == ["Folk", "World", "Country"]
    assert split_genre("Funk, & Drum & Bass") == ["Funk", "Drum & Bass"]


def test_file_tag_genres_keep_their_ampersands():
    # split_genres must use the genre splitter, not re_split, which treats " & " as a separator.
    assert split_genres(["Drum & Bass"]) == ["Drum & Bass"]
    assert sorted(split_genres(["Rock; Pop"])) == ["Pop", "Rock"]


def test_qobuz_hierarchy_arrows_split_and_map_to_english():
    # Qobuz returns a localized hierarchy path; "electronique" is a whitelist key, "electroniquedance" is not.
    assert split_genre("\u00c9lectronique\u2192Dance") == ["\u00c9lectronique", "Dance"]
    assert sorted(standardize_genres({"Electronic", "\u00c9lectronique\u2192Dance"})) == ["Dance", "Electronic"]
    assert sorted(standardize_genres({"Pop/Rock\u2192Rock"})) == ["Pop", "Rock"]


def test_ai_returned_genres_are_standardized():
    # The model is free-text; combined genres must not reach the tracker as one tag.
    metadata = {"genres": ["Electronic"], "group_year": 2026, "artists": [], "urls": []}
    review = {"metadata": {"genres": ["Dance / Pop", "Drum & Bass", "Rock;Pop"]}}
    out = apply_ai_metadata_result(metadata, review, None)
    assert sorted(out["genres"]) == ["Dance", "Drum & Bass", "Pop", "Rock"]


def test_ai_genres_that_normalize_to_nothing_keep_the_existing_ones():
    # Delimiter-only output must not replace a valid list, with junk or with nothing.
    metadata = {"genres": ["Electronic"], "group_year": 2026, "artists": [], "urls": []}
    out = apply_ai_metadata_result(metadata, {"metadata": {"genres": ["///"]}}, None)
    assert out["genres"] == ["Electronic"]


def test_ai_can_still_clear_genres_explicitly():
    metadata = {"genres": ["Electronic"], "group_year": 2026, "artists": [], "urls": []}
    out = apply_ai_metadata_result(metadata, {"metadata": {"genres": []}}, None)
    assert out["genres"] == []


def test_only_a_literal_empty_list_clears_the_genres():
    # _normalize_list drops these to [], which is not the same as the model asking for a clear.
    metadata = {"genres": ["Electronic"], "group_year": 2026, "artists": [], "urls": []}
    for value in ([" "], [None], ["", "  "]):
        out = apply_ai_metadata_result(dict(metadata), {"metadata": {"genres": value}}, None)
        assert out["genres"] == ["Electronic"], value


def test_standardize_genres_preserves_input_order():
    # Building the result from a set made it depend on PYTHONHASHSEED.
    assert standardize_genres(["Electronic", "Deep House"]) == ["Electronic", "Deep House"]
    assert standardize_genres(["Deep House", "Electronic"]) == ["Deep House", "Electronic"]
    assert standardize_genres(["Dance / Pop", "House"]) == ["Dance", "Pop", "House"]
    # Six genres: a set happening to keep this order under some seed is unlikely enough to rely on.
    many = ["Techno", "Ambient", "Jazz", "Folk", "Electronic", "Rock"]
    assert standardize_genres(many) == many


def test_file_tag_genres_keep_their_order():
    assert split_genres(["Techno; Ambient", "Jazz / Folk", "Electronic, Rock"]) == [
        "Techno",
        "Ambient",
        "Jazz",
        "Folk",
        "Electronic",
        "Rock",
    ]
    assert split_genres(["Rock", "Pop; Rock"]) == ["Rock", "Pop"]
    assert split_genres(None) == []


def _tags(genres):
    """What reaches the tracker's tags field for genres read from a source."""
    return convert_genres(standardize_genres(genres)).split(",")


def test_source_genres_reach_the_tracker_as_valid_tags():
    assert _tags(["Drum & Bass"]) == ["Drum.and.Bass"]
    assert _tags(["Drum and Bass"]) == ["Drum.and.Bass"]
    assert _tags(["R&B"]) == ["Rhythm.and.Blues"]
    assert _tags(["Rock & Roll"]) == ["Rock.and.Roll"]
    assert _tags(["Dance / Pop"]) == ["Dance", "Pop"]
    assert _tags(["Dance", "Dance / Pop"]) == ["Dance", "Pop"]
    assert _tags(["\u00c9lectronique\u2192Dance"]) == ["Electronic", "Dance"]
    # Discogs: the "&" used to survive as the junk tag "and.Country".
    assert _tags(["Folk, World, & Country"]) == ["Folk", "World", "Country"]


def test_manual_metadata_genres_are_standardized(monkeypatch):
    rls_data = {"genres": [], "urls": []}
    edited = {"genres": ["Dance / Pop", "Drum & Bass"], "urls": []}
    monkeypatch.setattr(metadata_module.click, "edit", lambda *_a, **_k: json.dumps(edited))
    assert anyio.run(lambda: metadata_module._get_manual_metadata(rls_data))["genres"] == [
        "Dance",
        "Pop",
        "Drum & Bass",
    ]

    edited["genres"] = "Folk, World, & Country"
    assert anyio.run(lambda: metadata_module._get_manual_metadata(rls_data))["genres"] == ["Folk", "World", "Country"]


def test_store_split_tables_still_yield_valid_tags():
    for table in (beatport.SPLIT_GENRES, qobuz.SPLIT_GENRES):
        for source_genre, genres in table.items():
            for tag in _tags(sorted(genres)) if genres else []:
                assert tag, source_genre
                assert not set(tag) & set("&/;, "), (source_genre, tag)


def _md():
    return {
        "artists": [("Real Artist", "main")],
        "title": "Real Title",
        "group_year": "2004",
        "year": "2004",
        "edition_title": "Deluxe",
        "label": "Real Label",
        "catno": "CAT-1",
        "upc": "123456789012",
        "genres": ["Electronic"],
        "urls": [],
    }


def test_blank_ai_values_never_replace_a_real_one():
    for field in ("title", "group_year", "year", "edition_title", "label", "catno", "upc"):
        for blank in ("", "   "):
            out = apply_ai_metadata_result(_md(), {"metadata": {field: blank}}, None)
            assert out[field] == _md()[field], (field, blank)


def test_null_clears_an_optional_field_but_not_a_required_one():
    for field in ("edition_title", "label", "catno", "upc"):
        out = apply_ai_metadata_result(_md(), {"metadata": {field: None}}, None)
        assert out[field] is None, field
    for field in ("title", "group_year"):
        out = apply_ai_metadata_result(_md(), {"metadata": {field: None}}, None)
        assert out[field] == _md()[field], field


def test_real_ai_values_still_apply():
    out = apply_ai_metadata_result(_md(), {"metadata": {"title": "Better Title", "label": "Real Records"}}, None)
    assert out["title"] == "Better Title"
    assert out["label"] == "Real Records"


def test_split_genre_never_splits_inside_brackets():
    assert split_genre("Techno (Peak Time / Driving)") == ["Techno (Peak Time / Driving)"]
    assert split_genre("House [Deep / Tech]") == ["House [Deep / Tech]"]
    assert split_genre("Rock / Pop") == ["Rock", "Pop"]
    assert split_genre("House (Deep / Tech) / Rock") == ["House (Deep / Tech)", "Rock"]


def test_split_genre_splits_as_before_when_brackets_are_unbalanced():
    assert split_genre("Techno (Peak Time / Driving") == ["Techno (Peak Time", "Driving"]


def test_bracketed_genre_leaves_no_half_bracket_piece():
    genres = standardize_genres(["Techno (Peak Time / Driving)"])

    assert genres
    for genre in genres:
        assert genre.count("(") == genre.count(")")
        assert not genre.startswith(")") and not genre.endswith("(")
