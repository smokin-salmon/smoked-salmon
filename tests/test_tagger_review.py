from copy import deepcopy

import anyio
import asyncclick as click
import pytest
from helpers.webui_interaction import Browser

import salmon.tagger.review as review_module
from salmon import interaction
from salmon.errors import InvalidMetadataError
from salmon.tagger import metadata_validator_base
from salmon.webui.interaction import WebInteraction


def make_metadata() -> dict:
    return {
        "artists": [("Example Artist", "main")],
        "title": "Original Title",
        "group_year": "2004",
        "year": "2004",
        "edition_title": None,
        "label": "Old Label",
        "catno": "OLD-001",
        "rls_type": "Single",
        "genres": ["Pop"],
        "source": "WEB",
        "tracks": {"1": {"1": {"artists": [("Example Artist", "main")]}}},
    }


def test_review_metadata_defers_ai_fixable_label_errors_before_ai(monkeypatch) -> None:
    metadata = make_metadata()
    metadata["label"] = "X" * 81

    async def fake_prompt(*_args, **_kwargs):
        return "n"

    def fail_confirm(*_args, **_kwargs):
        raise AssertionError("click.confirm should not run before AI review for deferred label errors")

    def validator(_metadata):
        raise InvalidMetadataError("Label must be over 2 and under 80 characters.")

    monkeypatch.setattr(review_module, "_print_metadata", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(review_module.click, "prompt", fake_prompt)
    monkeypatch.setattr(review_module.click, "confirm", fail_confirm)

    result = anyio.run(review_module.review_metadata, metadata, validator, False)

    assert result is metadata


def test_review_metadata_still_prompts_for_label_errors_in_final_review(monkeypatch) -> None:
    metadata = make_metadata()
    metadata["label"] = "X" * 81
    confirm_calls: list[str] = []

    async def fake_prompt(*_args, **_kwargs):
        return "n"

    def fake_confirm(message, **_kwargs):
        confirm_calls.append(str(message))
        raise RuntimeError("confirm called")

    def validator(_metadata):
        raise InvalidMetadataError("Label must be over 2 and under 80 characters.")

    monkeypatch.setattr(review_module, "_print_metadata", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(review_module.click, "prompt", fake_prompt)
    monkeypatch.setattr(review_module.click, "confirm", fake_confirm)

    try:
        anyio.run(review_module.review_metadata, metadata, validator, True)
    except RuntimeError as exc:
        assert str(exc) == "confirm called"
    else:
        raise AssertionError("Expected final review to prompt for the invalid label")

    assert any("Label must be over 2 and under 80 characters." in call for call in confirm_calls)


def test_edit_genres_keeps_existing_when_the_edit_normalizes_to_nothing(monkeypatch) -> None:
    metadata = make_metadata()
    monkeypatch.setattr(review_module.click, "edit", lambda *_a, **_k: "///\n,,,")
    monkeypatch.setattr(review_module.click, "secho", lambda *_a, **_k: None)
    anyio.run(review_module._edit_genres, metadata)
    assert metadata["genres"] == ["Pop"]


def test_edit_genres_standardizes_what_the_editor_returns(monkeypatch) -> None:
    metadata = make_metadata()
    monkeypatch.setattr(review_module.click, "edit", lambda *_a, **_k: "Dance / Pop\nDrum & Bass")
    anyio.run(review_module._edit_genres, metadata)
    assert sorted(metadata["genres"]) == ["Dance", "Drum & Bass", "Pop"]


def _run_review(monkeypatch, answers, editor=None):
    """Answer the edit menu from `answers`; `editor` stands in for the text editor."""
    replies = iter(answers)
    printed: list[str] = []

    async def fake_prompt(*_args, **_kwargs):
        return next(replies)

    monkeypatch.setattr(review_module, "_print_metadata", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(review_module.click, "prompt", fake_prompt)
    monkeypatch.setattr(review_module.click, "secho", lambda message, **_kwargs: printed.append(str(message)))
    if editor is not None:
        monkeypatch.setattr(review_module.click, "edit", lambda text, **_kwargs: editor(text))
    metadata = make_metadata()
    anyio.run(review_module.review_metadata, metadata, lambda _metadata: None, False)
    return metadata, printed


def test_typing_one_for_aliases_says_the_key_is_the_letter_l(monkeypatch) -> None:
    _metadata, printed = _run_review(monkeypatch, ["1", "n"])

    assert any("letter L" in line for line in printed)


def test_the_alias_editor_explains_its_syntax_and_splits_an_artist(monkeypatch) -> None:
    shown: list[str] = []

    def editor(text):
        shown.append(text)
        return text + "Example Artist --> Gorgon City\nExample Artist --> Jem Cooke\n"

    metadata, _printed = _run_review(monkeypatch, ["l", "n"], editor)

    assert "existing name --> new name" in shown[0]
    assert "README" not in shown[0]
    assert metadata["artists"] == [("Gorgon City", "main"), ("Jem Cooke", "main")]
    assert metadata["tracks"]["1"]["1"]["artists"] == [("Gorgon City", "main"), ("Jem Cooke", "main")]


@pytest.mark.parametrize(
    ("initial", "lines", "expected"),
    [
        (
            [("A", "main"), ("B", "main"), ("C", "main")],
            "A --> X\nB --> Y\n",
            [("X", "main"), ("Y", "main"), ("C", "main")],
        ),
        (
            [("A", "main"), ("B", "main"), ("C", "main")],
            "A -->\nB -->\n",
            [("C", "main")],
        ),
        (
            [("A", "main"), ("B", "guest")],
            "A --> X\nA --> Y\n",
            [("X", "main"), ("Y", "main"), ("B", "guest")],
        ),
        (
            [("A", "guest"), ("B", "main")],
            "A --> X\nA --> Y\n",
            [("X", "guest"), ("Y", "guest"), ("B", "main")],
        ),
    ],
)
def test_alias_artists_applies_adjacent_renames_removals_and_splits_in_place(
    monkeypatch, initial, lines, expected
) -> None:
    metadata = make_metadata()
    metadata["artists"] = list(initial)
    metadata["tracks"]["1"]["1"]["artists"] = list(initial)

    async def fake_edit(text, **_kwargs):
        return text + lines

    monkeypatch.setattr(review_module.interaction, "edit", fake_edit)
    anyio.run(review_module._alias_artists, metadata)

    assert metadata["artists"] == expected
    assert metadata["tracks"]["1"]["1"]["artists"] == expected


def test_the_artist_editor_points_to_aliases_for_renames(monkeypatch) -> None:
    _metadata, printed = _run_review(monkeypatch, ["a", "n"], lambda text: text)

    assert any("a[L]iases" in line for line in printed)


def _tracks_metadata() -> dict:
    metadata = make_metadata()
    metadata["tracks"] = {
        "1": {
            "1": {"title": "One", "artists": [("A", "main")], "disc#": "1", "track#": "1"},
            "2": {"title": "Two", "artists": [("A", "main")], "disc#": "1", "track#": "2"},
        }
    }
    return metadata


def _edit_tracks_with(monkeypatch, metadata, edits):
    """Run `_edit_tracks`, the editor returning each of `edits` in turn (given the text it was shown)."""
    shown: list[str] = []
    confirms: list[str] = []
    replies = iter(edits)

    async def fake_edit(text, **_kwargs):
        shown.append(text)
        return next(replies)(text)

    async def fake_confirm(message, **_kwargs):
        confirms.append(str(message))
        return True

    monkeypatch.setattr(review_module.interaction, "edit", fake_edit)
    monkeypatch.setattr(review_module.interaction, "confirm", fake_confirm)
    anyio.run(review_module._edit_tracks, metadata)
    return shown, confirms


def test_edit_tracks_applies_a_valid_edit(monkeypatch) -> None:
    metadata = _tracks_metadata()
    _edit_tracks_with(monkeypatch, metadata, [lambda text: text.replace("Title: One", "Title: Uno")])
    assert metadata["tracks"]["1"]["1"]["title"] == "Uno"
    assert metadata["tracks"]["1"]["2"]["title"] == "Two"


def test_edit_tracks_leaves_the_decided_credits_of_a_track_it_did_not_change(monkeypatch) -> None:
    # #1188: the merge kept Alice and Bob apart, two sources giving a part each; a save editing another track's title
    # does not join them back into the guest's name.
    metadata = _tracks_metadata()
    metadata["tracks"]["1"]["1"]["artists"] = [("Alice", "main"), ("Bob", "main"), ("Alice & Bob", "guest")]

    _edit_tracks_with(monkeypatch, metadata, [lambda text: text.replace("Title: Two", "Title: Deux")])

    assert metadata["tracks"]["1"]["1"]["artists"] == [("Alice", "main"), ("Bob", "main"), ("Alice & Bob", "guest")]
    assert metadata["tracks"]["1"]["2"]["title"] == "Deux"


def test_edit_tracks_keeps_a_name_typed_split(monkeypatch) -> None:
    # #1188: what the user types is final, even where another track credits the parts' whole name.
    metadata = _tracks_metadata()
    metadata["tracks"]["1"]["2"]["artists"] = [("Alice & Bob", "main")]

    _edit_tracks_with(monkeypatch, metadata, [lambda text: text.replace("> A (main)", "> Alice (main)\n> Bob (main)")])

    assert metadata["tracks"]["1"]["1"]["artists"] == [("Alice", "main"), ("Bob", "main")]


def test_edit_tracks_refuses_a_changed_track_number_and_reopens_the_edited_text(monkeypatch) -> None:
    metadata = _tracks_metadata()

    def bad(text):
        return text.replace("Disc 1 Track 1", "Disc 1 Track S").replace("Title: Two", "Title: Deux")

    def fixed(text):
        return text.replace("Track S", "Track 1")

    shown, confirms = _edit_tracks_with(monkeypatch, metadata, [bad, fixed])

    assert len(confirms) == 1
    assert '"Disc 1 Track S" is not a track of this release' in confirms[0]
    assert "can't be changed, only the titles and artists under them" in confirms[0]
    assert "ValueError" not in confirms[0] and "<class" not in confirms[0]
    assert "Title: Deux" in shown[1] and "Track S" in shown[1]
    assert metadata["tracks"]["1"]["2"]["title"] == "Deux"  # applied once the retry is valid


def test_edit_tracks_applies_nothing_when_a_later_line_is_broken(monkeypatch) -> None:
    metadata = _tracks_metadata()

    def broken(text):
        return text.replace("Title: One", "Title: Uno").replace("Title: Two", "Two")

    _edit_tracks_with(monkeypatch, metadata, [broken, lambda _text: ""])

    assert metadata["tracks"]["1"]["1"]["title"] == "One"
    assert metadata["tracks"]["1"]["2"]["title"] == "Two"


def test_edit_tracks_refuses_a_deleted_artists_line_and_changes_nothing(monkeypatch) -> None:
    metadata = _tracks_metadata()

    def broken(text):
        return text.replace("Title: One", "Title: Uno").replace("Artists:\n> A (main)", "> A (main)", 1)

    _shown, confirms = _edit_tracks_with(monkeypatch, metadata, [broken, lambda _text: ""])

    assert len(confirms) == 1 and 'is not the "Artists:" line' in confirms[0]
    assert metadata["tracks"]["1"]["1"]["title"] == "One"
    assert metadata["tracks"]["1"]["1"]["artists"] == [("A", "main")]


def test_edit_tracks_refuses_a_track_named_twice_and_changes_nothing(monkeypatch) -> None:
    metadata = _tracks_metadata()

    def broken(text):
        return text.replace("Disc 1 Track 1", "Disc 1 Track 2").replace("Title: One", "Title: Uno")

    _shown, confirms = _edit_tracks_with(monkeypatch, metadata, [broken, lambda _text: ""])

    assert len(confirms) == 1 and '"Disc 1 Track 2" is named twice' in confirms[0]
    assert metadata["tracks"]["1"]["1"]["title"] == "One"
    assert metadata["tracks"]["1"]["2"]["title"] == "Two"


@pytest.mark.parametrize("ident", ["Disc 1 Track 1 changed", "x Disc 1 Track 1"])
def test_edit_tracks_refuses_extra_text_on_the_disc_track_line_and_changes_nothing(monkeypatch, ident) -> None:
    metadata = _tracks_metadata()

    def broken(text):
        return text.replace("Disc 1 Track 1", ident).replace("Title: One", "Title: Uno")

    _shown, confirms = _edit_tracks_with(monkeypatch, metadata, [broken, lambda _text: ""])

    assert len(confirms) == 1 and f'line 1: "{ident}" is not a "Disc X Track Y" line' in confirms[0]
    assert metadata["tracks"]["1"]["1"]["title"] == "One"


@pytest.mark.parametrize(
    ("old", "new", "line"),
    [
        ("Title: One", "x Title: One", 2),
        ("> A (main)", "x > A (main)", 4),
        ("> A (main)", "> A (main)extra", 4),
    ],
)
def test_edit_tracks_refuses_extra_text_on_title_and_artist_lines(monkeypatch, old, new, line) -> None:
    metadata = _tracks_metadata()

    def broken(text):
        return text.replace(old, new, 1).replace("Title: Two", "Title: Deux")

    _shown, confirms = _edit_tracks_with(monkeypatch, metadata, [broken, lambda _text: ""])

    assert len(confirms) == 1 and f"line {line}: " in confirms[0] and new in confirms[0]
    assert metadata["tracks"]["1"]["2"]["title"] == "Two"
    assert metadata["tracks"]["1"]["1"]["artists"] == [("A", "main")]


def test_an_empty_answer_at_the_review_prompt_edits_nothing(monkeypatch) -> None:
    metadata = make_metadata()
    before = deepcopy(metadata)

    async def enter(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(review_module, "_print_metadata", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(review_module.click, "prompt", enter)

    result = anyio.run(review_module.review_metadata, metadata, lambda _metadata: None, False)

    assert result is metadata
    assert result == before


def _edit_years_with(monkeypatch, metadata, reply):
    shown: list[str] = []

    async def fake_edit(text, **_kwargs):
        shown.append(text)
        return reply

    monkeypatch.setattr(review_module.interaction, "edit", fake_edit)
    anyio.run(review_module._edit_years, metadata)
    return shown


def test_edit_years_takes_empty_years_as_unknown(monkeypatch) -> None:
    metadata = make_metadata()
    _edit_years_with(monkeypatch, metadata, "Year      :\nGroup Year:\n")

    assert metadata["year"] is None
    assert metadata["group_year"] is None


def test_edit_years_shows_an_unknown_year_empty(monkeypatch) -> None:
    metadata = make_metadata()
    metadata["year"] = metadata["group_year"] = None
    shown = _edit_years_with(monkeypatch, metadata, "Year      : 2011\nGroup Year: 2010\n")

    assert "None" not in shown[0]
    assert (metadata["year"], metadata["group_year"]) == ("2011", "2010")


@pytest.mark.parametrize(
    ("typed", "names"),
    [
        ("Year      : 0000\nGroup Year: 1965\n", "the edition"),
        ("Year      : 2012\nGroup Year: 0000\n", "the original release (the group)"),
        ("Year      : 0000\nGroup Year: 0000\n", "the edition or the original release (the group)"),
    ],
)
def test_edit_years_refuses_0000_and_says_why(monkeypatch, typed, names) -> None:
    metadata = make_metadata()
    asked = _confirm_answers(monkeypatch, True)
    replies = [typed, "Year      : 2012\nGroup Year:\n"]

    async def fake_edit(_text, **_kwargs):
        return replies.pop(0)

    monkeypatch.setattr(review_module.interaction, "edit", fake_edit)
    anyio.run(review_module._edit_years, metadata)

    question = f"0000 is not a year for {names}. Leave a year empty if it is not known. Retry?"
    assert [click.unstyle(text) for text in asked] == [question]
    assert (metadata["year"], metadata["group_year"]) == ("2012", None)


def test_the_web_years_editor_takes_empty_years_as_unknown() -> None:
    # salmon web asks through the same text: an empty year there is one nobody knows, as in the terminal's editor.
    metadata = make_metadata()
    browser = Browser(["Year      :\nGroup Year:\n"])

    async def edit() -> None:
        with interaction.using(WebInteraction(browser)):
            await review_module._edit_years(metadata)

    anyio.run(edit)

    assert (metadata["year"], metadata["group_year"]) == (None, None)
    assert [question["kind"] for question in browser.questions] == ["edit"]


def test_leaving_both_years_empty_in_the_years_editor_is_choosing_them_and_nothing_more_is_asked(monkeypatch) -> None:
    metadata = make_metadata()
    _edit_years_with(monkeypatch, metadata, "Year      :\nGroup Year:\n")
    asked = _confirm_answers(monkeypatch)

    assert metadata[review_module.CHOSEN_UNKNOWN_YEARS] == ["year", "group_year"]
    goes_on = anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base)

    assert goes_on is True
    assert asked == []
    assert (metadata["year"], metadata["group_year"]) == (None, None)


@pytest.mark.parametrize(
    ("typed", "question", "years"),
    [
        ("Year      :\nGroup Year: 1965\n", "No year for the edition: does", (None, "1965")),
        ("Year      : 2012\nGroup Year:\n", "No year for the original release (the group): does", ("2012", None)),
    ],
)
def test_one_year_left_empty_in_the_years_editor_is_asked_about_by_name(monkeypatch, typed, question, years) -> None:
    metadata = _no_year_found()
    _edit_years_with(monkeypatch, metadata, typed)
    asked = _confirm_answers(monkeypatch, True)

    goes_on = anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base)

    assert goes_on is True
    assert len(asked) == 1
    assert question in click.unstyle(asked[0])
    assert (metadata["year"] and str(metadata["year"]), metadata["group_year"]) == years


@pytest.mark.parametrize(
    ("typed", "asks"),
    [
        ("Year      :\nGroup Year: 1965\n", 0),
        ("Year      :\nGroup Year: 1970\n", 1),
    ],
)
def test_reopening_the_years_editor_asks_again_only_when_the_other_year_changed(monkeypatch, typed, asks) -> None:
    metadata = make_metadata()
    metadata["year"], metadata["group_year"] = None, "1965"
    metadata[review_module.CHOSEN_UNKNOWN_YEARS] = ["year"]
    _edit_years_with(monkeypatch, metadata, typed)
    asked = _confirm_answers(monkeypatch, True)

    goes_on = anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base)

    assert goes_on is True
    assert len(asked) == asks


def test_yes_all_names_the_year_that_is_missing(monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_module.cfg.upload, "yes_all", True)
    metadata = make_metadata()
    metadata["group_year"] = None

    goes_on = anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base)

    assert goes_on is False
    assert "No year was found for the original release (the group)." in click.unstyle(capsys.readouterr().out)


def _no_year_found() -> dict:
    """Metadata whose year no source gave, as a store scraper that cannot read its date leaves it."""
    metadata = make_metadata()
    metadata["year"] = metadata["group_year"] = None
    return metadata


def _confirm_answers(monkeypatch, *answers: bool) -> list[str]:
    asked: list[str] = []

    def fake_confirm(text, *_args, **_kwargs):
        asked.append(text)
        return answers[len(asked) - 1]

    monkeypatch.setattr(review_module.click, "confirm", fake_confirm)
    return asked


def test_a_year_no_source_found_is_asked_about_and_yes_files_it_as_printing_none(monkeypatch) -> None:
    metadata = _no_year_found()
    asked = _confirm_answers(monkeypatch, True)

    assert anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base) is True
    assert len(asked) == 1
    assert "No year for the edition or the original release (the group): does the release print none?" in asked[0]
    assert metadata[review_module.CHOSEN_UNKNOWN_YEARS] == ["year", "group_year"]
    assert (metadata["year"], metadata["group_year"]) == (None, None)


def test_no_at_the_no_year_question_opens_the_years_editor(monkeypatch) -> None:
    metadata = _no_year_found()
    asked = _confirm_answers(monkeypatch, False)
    shown = _edit_years_with_reply(monkeypatch, "Year      : 2012\nGroup Year: 1965\n")

    assert anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base) is True
    assert len(asked) == 1
    assert len(shown) == 1
    # The validator has made the year an int, as after the review.
    assert (metadata["year"], metadata["group_year"]) == (2012, "1965")
    assert not metadata[review_module.CHOSEN_UNKNOWN_YEARS]


def test_a_year_typed_after_the_no_year_question_is_validated_and_the_editor_reopens(monkeypatch) -> None:
    metadata = _no_year_found()
    metadata["source"] = "CD"
    asked = _confirm_answers(monkeypatch, False, True)
    replies = ["Year      : 1975\nGroup Year: 1975\n", "Year      : 1995\nGroup Year: 1975\n"]

    async def fake_edit(_text, **_kwargs):
        return replies.pop(0)

    monkeypatch.setattr(review_module.interaction, "edit", fake_edit)

    assert anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base) is True
    assert "You cannot have a CD upload from before 1982. Revisit metadata step?" in click.unstyle(asked[1])
    assert len(asked) == 2
    assert metadata["year"] == 1995
    assert replies == []


def test_the_no_year_question_comes_back_while_the_editor_leaves_the_year_unchanged(monkeypatch) -> None:
    # Closing the editor without saving chooses nothing: the question is asked again.
    metadata = _no_year_found()
    asked = _confirm_answers(monkeypatch, False, True)
    _edit_years_with_reply(monkeypatch, None)

    assert anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base) is True
    assert len(asked) == 2


def test_a_year_no_source_found_stops_yes_all_without_asking(monkeypatch, capsys) -> None:
    monkeypatch.setattr(review_module.cfg.upload, "yes_all", True)
    metadata = _no_year_found()
    asked = _confirm_answers(monkeypatch)

    assert anyio.run(review_module.confirm_unknown_years, metadata, metadata_validator_base) is False
    assert asked == []
    assert review_module.CHOSEN_UNKNOWN_YEARS not in metadata
    assert "Not uploading it as one that prints no year with -yyy" in capsys.readouterr().out


def test_a_known_year_asks_nothing(monkeypatch) -> None:
    monkeypatch.setattr(review_module.cfg.upload, "yes_all", True)
    asked = _confirm_answers(monkeypatch)

    assert anyio.run(review_module.confirm_unknown_years, make_metadata(), metadata_validator_base) is True
    assert asked == []


def _edit_years_with_reply(monkeypatch, reply) -> list[str]:
    shown: list[str] = []

    async def fake_edit(text, **_kwargs):
        shown.append(text)
        return reply

    monkeypatch.setattr(review_module.interaction, "edit", fake_edit)
    return shown
