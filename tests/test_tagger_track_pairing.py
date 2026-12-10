import asyncio
from copy import deepcopy
from types import SimpleNamespace

import anyio
import msgspec
import pytest

from salmon import cfg, interaction
from salmon.errors import AmbiguousTrackOrderError, NumberedTrackMoveError, TrackCombineError
from salmon.tagger import retagger
from salmon.tagger.combine import combine_tracks
from salmon.tagger.pairing import pair_by_content
from salmon.tagger.pre_data import create_track_list
from salmon.tagger.retagger import create_track_changes, tag_files
from salmon.tagger.sources.beatport import Scraper as BeatportScraper
from salmon.tagger.sources.discogs import parse_duration


def _tagset(title, *, tracknumber=None, discnumber=None, isrc=None, length=None):
    return SimpleNamespace(
        artist=["Some Artist"],
        title=title,
        composer=None,
        conductor=None,
        comment=None,
        isrc=isrc,
        tracknumber=tracknumber,
        discnumber=discnumber,
        tracktotal=None,
        disctotal=None,
        mut=SimpleNamespace(info=SimpleNamespace(length=length)),
        # As a FLAC's tags: a field for every tag.
        has_field=lambda _key: True,
    )


def _trackmeta(title, track_no, *, isrc=None, duration=None, disc="1"):
    return {
        "title": title,
        "isrc": isrc,
        "duration": duration,
        "track#": track_no,
        "disc#": disc,
        "tracktotal": None,
        "disctotal": None,
        "artists": [("Some Artist", "main")],
    }


def _one_disc(*tracks):
    return {"tracks": {"1": {track["track#"]: track for track in tracks}}}


def _proposed(changes, tag):
    """The new value of `tag` proposed for each file, or None when it is left as it is."""
    return {
        filename: next((change.new for change in file_changes if change.tag == tag), None)
        for filename, file_changes in changes.items()
    }


def test_unnumbered_promo_files_get_their_own_tracks_whatever_their_file_names():
    # A promo folder: no TRACKNUMBER, and file names whose order is not the release's order. Paired by
    # position, Django.flac took Work's title and track number, and so on down the folder.
    tags = {
        "Django.flac": _tagset("Django"),
        "I Walk.flac": _tagset("I Walk"),
        "Work.flac": _tagset("Work"),
    }
    metadata = _one_disc(
        _trackmeta("Work (Original Mix)", "1"),
        _trackmeta("Django (Original Mix)", "2"),
        _trackmeta("I Walk (Original Mix)", "3"),
    )

    changes = create_track_changes(tags, metadata)

    assert _proposed(changes, "title") == {
        "Django.flac": "Django (Original Mix)",
        "I Walk.flac": "I Walk (Original Mix)",
        "Work.flac": "Work (Original Mix)",
    }
    assert _proposed(changes, "tracknumber") == {"Django.flac": "2", "I Walk.flac": "3", "Work.flac": "1"}


def _numbered_for_another_edition():
    # The ISRCs say 01.flac is the source's track 2, and 02.flac its track 1.
    tags = {
        "01.flac": _tagset(None, tracknumber="1", isrc="GB-AAA-26-00002"),
        "02.flac": _tagset(None, tracknumber="2", isrc="GBAAA2600001"),
    }
    metadata = _one_disc(
        _trackmeta("First", "1", isrc="GBAAA2600001"),
        _trackmeta("Second", "2", isrc="GBAAA2600002"),
    )
    return tags, metadata


def _numbered_in_folders_that_are_not_the_discs():
    # Two folders, each numbered from 1, against a one-disc tracklist: the folders can't be its discs, so no order
    # can be trusted, and the titles place every file. a/02.flac is the source's track 3, and b/01.flac its track 2.
    tags = {
        "a/01.flac": _tagset("Work", tracknumber="1"),
        "a/02.flac": _tagset("Django", tracknumber="2"),
        "b/01.flac": _tagset("I Walk", tracknumber="1"),
    }
    metadata = _one_disc(_trackmeta("Work", "1"), _trackmeta("I Walk", "2"), _trackmeta("Django", "3"))
    return tags, metadata


def test_numbered_files_the_isrc_moves_are_not_retagged_as_other_tracks_without_asking():
    tags, metadata = _numbered_for_another_edition()

    with pytest.raises(NumberedTrackMoveError) as refused:
        create_track_changes(tags, metadata)

    assert [(filename, before["track#"], after["track#"]) for filename, before, after, _ in refused.value.moves] == [
        ("01.flac", "1", "2"),
        ("02.flac", "2", "1"),
    ]
    changes = create_track_changes(tags, metadata, move_numbered=True)
    assert _proposed(changes, "title") == {"01.flac": "Second", "02.flac": "First"}


def test_numbered_files_whose_order_is_ambiguous_are_not_retagged_as_other_tracks_without_asking():
    tags, metadata = _numbered_in_folders_that_are_not_the_discs()

    with pytest.raises(NumberedTrackMoveError) as refused:
        create_track_changes(tags, metadata)

    assert [(filename, own["track#"], after["track#"]) for filename, own, after, _ in refused.value.moves] == [
        ("a/02.flac", "2", "3"),
        ("b/01.flac", "1", "2"),
    ]
    changes = create_track_changes(tags, metadata, move_numbered=True)
    assert _proposed(changes, "tracknumber") == {"a/01.flac": None, "a/02.flac": "3", "b/01.flac": "2"}


def test_numbered_files_whose_order_is_ambiguous_keep_their_own_disc_and_track_without_asking():
    # One folder for two discs, and only the second disc's file has a DISCNUMBER, so the folder can't be ordered as
    # the discs. Each file's title gives it the disc and track its tags already say, a missing DISCNUMBER being 1.
    tags = {
        "01.flac": _tagset("Work", tracknumber="1"),
        "02.flac": _tagset("Django", tracknumber="2"),
        "03.flac": _tagset("I Walk", tracknumber="1", discnumber="2"),
    }
    metadata = {
        "tracks": {
            "1": {"1": _trackmeta("Work", "1"), "2": _trackmeta("Django", "2")},
            "2": {"1": _trackmeta("I Walk", "1", disc="2")},
        }
    }

    changes = create_track_changes(tags, metadata)

    assert _proposed(changes, "tracknumber") == {"01.flac": None, "02.flac": None, "03.flac": None}
    assert _proposed(changes, "discnumber") == {"01.flac": "1", "02.flac": "1", "03.flac": None}


def _run_tag_files(monkeypatch, tags, metadata, *, answer):
    asked, written = [], []

    async def confirm(text, **kwargs):
        asked.append(text)
        return answer

    monkeypatch.setattr(interaction, "confirm", confirm)
    monkeypatch.setattr(retagger, "print_changes", lambda *args, **kwargs: None)
    monkeypatch.setattr(retagger, "retag_files", lambda path, album, tracks, **kwargs: written.append(tracks))
    monkeypatch.setattr(retagger, "collect_album_data", lambda metadata: {})
    anyio.run(lambda: tag_files("/unused", tags, metadata, auto_rename=True))
    return asked, written


def test_tag_files_retags_numbered_files_as_other_tracks_when_told_to(monkeypatch):
    tags, metadata = _numbered_for_another_edition()

    asked, written = _run_tag_files(monkeypatch, tags, metadata, answer=True)

    assert len(asked) == 1
    assert _proposed(written[0], "title") == {"01.flac": "Second", "02.flac": "First"}


@pytest.mark.parametrize(
    "layout", [_numbered_for_another_edition, _numbered_in_folders_that_are_not_the_discs], ids=["isrc", "ambiguous"]
)
@pytest.mark.parametrize("assume_defaults", [False, True], ids=["declined", "-yyy"])
def test_tag_files_skips_retagging_numbered_files_it_may_not_move(monkeypatch, capsys, assume_defaults, layout):
    tags, metadata = layout()

    with interaction.assuming_defaults(assume_defaults):
        asked, written = _run_tag_files(monkeypatch, tags, metadata, answer=False)

    assert len(asked) == (0 if assume_defaults else 1)
    assert written == []
    assert "Skipping retagging procedure" in capsys.readouterr().out


def test_a_numbered_folder_keeps_its_numbers_when_only_durations_disagree():
    # Titles that fit nothing, and the source's durations (from another edition, say) closest to another file's.
    tags = {
        "01.flac": _tagset("Foo", tracknumber="1", length=200.3),
        "02.flac": _tagset("Bar", tracknumber="2", length=250.1),
        "03.flac": _tagset("Baz", tracknumber="3", length=300.4),
    }
    metadata = _one_disc(
        _trackmeta("One", "1", duration=249),
        _trackmeta("Two", "2"),
        _trackmeta("Three", "3", duration=300),
    )

    changes = create_track_changes(tags, metadata)

    assert _proposed(changes, "title") == {"01.flac": "One", "02.flac": "Two", "03.flac": "Three"}


def test_a_title_that_only_fits_does_not_move_a_numbered_file():
    tags = {"01.flac": _tagset("Django", tracknumber="1"), "02.flac": _tagset("Work", tracknumber="2")}
    metadata = _one_disc(_trackmeta("Work (Original Mix)", "1"), _trackmeta("Django (Original Mix)", "2"))

    changes = create_track_changes(tags, metadata)

    assert _proposed(changes, "title") == {"01.flac": "Work (Original Mix)", "02.flac": "Django (Original Mix)"}


def test_a_numbered_file_moved_by_its_isrc_shifts_no_other_file():
    # File 3 is track 1. File 2 keeps its place; only file 1, which it displaced, takes the track left over.
    locals_ = [{"title": "A"}, {"title": "B"}, {"title": "C", "isrc": "GBAAA2600001"}]
    metas = [{"title": "One", "isrc": "GBAAA2600001"}, {"title": "Two"}, {"title": "Three"}]

    assert pair_by_content(locals_, metas, numbered=True) == ([2, 1, 0], ["isrc", "position", "position"])


def test_the_moves_name_each_files_own_track_number():
    # Numbers with a gap: 05.flac is the third file, but it is numbered 5, and the question says so.
    tags = {
        "01.flac": _tagset(None, tracknumber="1"),
        "02.flac": _tagset(None, tracknumber="2"),
        "05.flac": _tagset(None, tracknumber="5", isrc="GBAAA2600001"),
    }
    metadata = _one_disc(
        _trackmeta("One", "1", isrc="GBAAA2600001"),
        _trackmeta("Two", "2"),
        _trackmeta("Three", "3"),
    )

    with pytest.raises(NumberedTrackMoveError) as refused:
        create_track_changes(tags, metadata)

    assert [(filename, own["track#"], after["track#"]) for filename, own, after, _ in refused.value.moves] == [
        ("01.flac", "1", "3"),
        ("05.flac", "5", "1"),
    ]


def test_a_duration_alone_pairs_nothing():
    locals_ = [{"title": "Foo", "duration": 250}, {"title": "Bar", "duration": 200}]
    metas = [{"title": "One", "duration": 200}, {"title": "Two", "duration": 250}]

    assert pair_by_content(locals_, metas) == ([0, 1], ["position", "position"])


def test_duration_tells_apart_two_files_with_the_same_title():
    # The names order the files, and the durations overrule that order: 01 is the Extended Mix, track 2.
    tags = {"01.flac": _tagset("Django", length=420.4), "02.flac": _tagset("Django", length=300.2)}
    metadata = _one_disc(
        _trackmeta("Django (Original Mix)", "1", duration=300),
        _trackmeta("Django (Extended Mix)", "2", duration=420),
    )

    changes = create_track_changes(tags, metadata)

    assert _proposed(changes, "title") == {"01.flac": "Django (Extended Mix)", "02.flac": "Django (Original Mix)"}


def test_tag_files_skips_unnumbered_files_with_one_title_that_only_durations_tell_apart(monkeypatch, capsys):
    # No track tags and names with no number give no order, and a duration alone never places a file.
    tags = {"a.flac": _tagset("Django", length=300.2), "b.flac": _tagset("Django", length=420.4)}
    metadata = _one_disc(
        _trackmeta("Django (Original Mix)", "1", duration=300),
        _trackmeta("Django (Extended Mix)", "2", duration=420),
    )

    with pytest.raises(AmbiguousTrackOrderError):
        create_track_changes(tags, metadata)
    asked, written = _run_tag_files(monkeypatch, tags, metadata, answer=True)

    assert asked == []
    assert written == []
    assert "Skipping retagging procedure" in capsys.readouterr().out


def test_files_whose_order_is_ambiguous_are_tagged_when_their_titles_place_every_one():
    # Two folders against a one-disc tracklist, with clashing track numbers: no order can be trusted.
    tags = {
        "a/x.flac": _tagset("Work", tracknumber="1"),
        "a/y.flac": _tagset("I Walk", tracknumber="1"),
        "b/z.flac": _tagset("Django", tracknumber="1"),
    }
    metadata = _one_disc(
        _trackmeta("Work (Original Mix)", "1"),
        _trackmeta("Django (Original Mix)", "2"),
        _trackmeta("I Walk (Original Mix)", "3"),
    )

    changes = create_track_changes(tags, metadata)

    assert _proposed(changes, "title") == {
        "a/x.flac": "Work (Original Mix)",
        "a/y.flac": "I Walk (Original Mix)",
        "b/z.flac": "Django (Original Mix)",
    }


def test_files_whose_order_is_ambiguous_are_still_refused_when_titles_cannot_place_them():
    tags = {
        "a/x.flac": _tagset("Foo", tracknumber="1"),
        "a/y.flac": _tagset("Bar", tracknumber="1"),
        "b/z.flac": _tagset("Baz", tracknumber="1"),
    }
    metadata = _one_disc(
        _trackmeta("Work (Original Mix)", "1"),
        _trackmeta("Django (Original Mix)", "2"),
        _trackmeta("I Walk (Original Mix)", "3"),
    )

    with pytest.raises(AmbiguousTrackOrderError):
        create_track_changes(tags, metadata)


def test_files_whose_order_is_ambiguous_are_refused_when_a_duration_had_to_place_one():
    # The two Django files' titles fit both Django tracks: only their durations tell them apart.
    tags = {
        "a/x.flac": _tagset("Django", tracknumber="1", length=300),
        "a/y.flac": _tagset("Django", tracknumber="1", length=420),
        "b/z.flac": _tagset("Work", tracknumber="1"),
    }
    metadata = _one_disc(
        _trackmeta("Django (Original Mix)", "1", duration=300),
        _trackmeta("Django (Extended Mix)", "2", duration=420),
        _trackmeta("Work (Original Mix)", "3"),
    )

    with pytest.raises(AmbiguousTrackOrderError):
        create_track_changes(tags, metadata)


def test_a_title_that_fits_two_tracks_is_not_matched_to_either():
    # "Django" is in both scraped titles, so it says nothing about which one the file is.
    locals_ = [{"title": "Django"}, {"title": "Untitled"}]
    metas = [{"title": "Django (Dub)"}, {"title": "Django (Original Mix)"}]

    assert pair_by_content(locals_, metas) == ([0, 1], ["position", "position"])


def test_a_title_is_found_in_a_longer_one_only_as_whole_words():
    # Matched as text, "Work" and "Home" are both in "Homework", which then wants neither file.
    locals_ = [{"title": "Work"}, {"title": "Home"}]
    metas = [{"title": "Homework"}, {"title": "Work (Original Mix)"}]

    assert pair_by_content(locals_, metas) == ([1, 0], ["position", "partial title"])


def test_tracks_nothing_identifies_keep_their_order():
    # "A" is a letter of "Original", not a word of it.
    locals_ = [{"title": "B"}, {"title": "Work"}, {"title": "A"}]
    metas = [{"title": "One"}, {"title": "Two"}, {"title": "Work (Original Mix)"}]

    assert pair_by_content(locals_, metas) == ([0, 2, 1], ["position", "position", "partial title"])


def _track(title, track_no, *, isrc=None, peak=None, duration=None, numbered=False):
    return {
        "track#": track_no,
        "disc#": "1",
        "tracktotal": "3",
        "disctotal": "1",
        "artists": [("Some Artist", "main")],
        "title": title,
        "replay_gain": None,
        "peak": peak,
        "isrc": isrc,
        "explicit": None,
        "format": None,
        "streamable": None,
        "duration": duration,
        "numbered": numbered,
    }


def test_combine_tracks_keeps_numbered_local_tracks_when_only_durations_disagree():
    base = {
        "1": {
            "1": _track("Foo", "1", peak="0.5", duration=200, numbered=True),
            "2": _track("Bar", "2", peak="0.6", duration=250, numbered=True),
            "3": _track("Baz", "3", peak="0.7", duration=300, numbered=True),
        }
    }
    meta = {
        "1": {
            "1": _track("One", "1", duration=249),
            "2": _track("Two", "2"),
            "3": _track("Three", "3", duration=300),
        }
    }

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert {num: track["peak"] for num, track in combined["1"].items()} == {"1": "0.5", "2": "0.6", "3": "0.7"}


def test_combine_tracks_refuses_to_renumber_a_track_onto_one_the_source_has_no_track_for():
    # Local track 4 is the source's track 3 (same ISRC); local track 3 has no source track, and would be lost.
    base = {
        "1": {num: _track(f"Local {num}", num, isrc=f"GBAAA260000{num}", numbered=True) for num in ("1", "2", "3", "4")}
    }
    meta = {
        "1": {
            "1": _track("One", "1", isrc="GBAAA2600001"),
            "2": _track("Two", "2", isrc="GBAAA2600002"),
            "3": _track("Three", "3", isrc="GBAAA2600004"),
        }
    }
    untouched = deepcopy(base)

    with pytest.raises(TrackCombineError):
        combine_tracks(base, deepcopy(meta), True)

    assert base == untouched


def test_combine_tracks_refuses_to_renumber_two_tracks_into_one_slot():
    # The source has local disc 1 track 2 (Gamma) as its disc 2 track 1. Renumbered on its own disc, Gamma would
    # take disc 1 track 1, which Alpha keeps.
    base = {
        "1": {"1": _track("Alpha", "1", numbered=True), "2": _track("Gamma", "2", numbered=True)},
        "2": {"1": {**_track("Beta", "1", numbered=True), "disc#": "2"}},
    }
    meta = {
        "1": {"1": _track("Alpha", "1"), "2": _track("Beta", "2")},
        "2": {"1": {**_track("Gamma", "1"), "disc#": "2"}},
    }
    untouched = deepcopy(base)

    with pytest.raises(TrackCombineError):
        combine_tracks(base, deepcopy(meta), True)

    assert base == untouched


def test_combine_tracks_merges_each_scraped_track_onto_its_own_local_track():
    # Unnumbered local tracks, numbered in file-name order; the source lists them in release order.
    base = {
        "1": {
            "1": _track("Django", "1", peak="0.5"),
            "2": _track("I Walk", "2", peak="0.6"),
            "3": _track("Work", "3", peak="0.7"),
        }
    }
    meta = {
        "1": {
            "1": _track("Work (Original Mix)", "1", isrc="GBAAA2600001"),
            "2": _track("Django (Original Mix)", "2", isrc="GBAAA2600002"),
            "3": _track("I Walk (Original Mix)", "3", isrc="GBAAA2600003"),
        }
    }

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    # Pairing alone: titles are decided once the last store is merged (combine_metadatas).
    assert {num: (track["peak"], track["isrc"]) for num, track in combined["1"].items()} == {
        "1": ("0.7", "GBAAA2600001"),
        "2": ("0.5", "GBAAA2600002"),
        "3": ("0.6", "GBAAA2600003"),
    }


def _remixed(title, track_no, remixer=None):
    """A track as Discogs gives it: its remixer credited, not in its title, and no files' numbering."""
    track = _track(title, track_no)
    del track["numbered"]
    track["artists"] += [(remixer, "remixer")] if remixer else []
    return track


@pytest.mark.parametrize(
    ("scraped", "files"),
    [
        (
            [("Gamma", "Zed"), ("Beta", "Mia"), ("Alpha", "Abe")],
            ["Alpha (Abe Remix)", "Beta (Mia Remix)", "Gamma (Zed Remix)"],
        ),
        ([("Song", "Zed"), ("Song", None)], ["Song", "Song (Zed Remix)"]),
    ],
)
def test_an_unnumbered_file_titled_with_its_remix_pairs_with_the_track_crediting_that_remixer(scraped, files):
    """The files hold the remix in the title, Discogs in a credit. Each file carries its title in its peak."""
    base = {"1": {str(n): _track(title, str(n), peak=title) for n, title in enumerate(files, 1)}}
    meta = {"1": {str(n): _remixed(title, str(n), remixer) for n, (title, remixer) in enumerate(scraped, 1)}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == [
        f"{title} ({remixer} Remix)" if remixer else title for title, remixer in scraped
    ]


@pytest.mark.parametrize("remix", ["Song [Zed Remix]", "Song (Zed Mix)", "Song (Abe & Zed Remix)"])
def test_an_unnumbered_file_naming_the_remix_otherwise_leaves_the_original_to_the_file_titled_as_it(remix):
    """Discogs' two "Song"s: the original's title is the plain file's alone, and the remix takes the file left."""
    base = {"1": {"1": _track("Song", "1", peak="song"), "2": _track(remix, "2", peak="remix")}}
    meta = {
        "1": {
            "1": _remixed("Song", "1", "Zed")
            | {"artists": [("Some Artist", "main"), ("Zed", "remixer"), ("Abe", "remixer")]},
            "2": _remixed("Song", "2"),
        }
    }

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["remix", "song"]


def test_a_store_s_title_with_its_remix_pairs_with_the_track_crediting_that_remixer():
    """Discogs first, without files: the next store's "Song (Zed Remix)" is Discogs' "Song" remixed by Zed."""
    base = {"1": {"1": _remixed("Song", "1", "Zed") | {"peak": "remix"}, "2": _remixed("Song", "2") | {"peak": "song"}}}
    meta = {"1": {"1": _track("Song", "1"), "2": _track("Song (Zed Remix)", "2")}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["song", "remix"]


def test_a_remix_s_title_pairs_before_a_duration_could_give_it_the_original_s_file():
    """Discogs' remix of "Song" has the original file's length: its title with its remixer still names its file."""
    base = {
        "1": {
            "1": _track("Song", "1", peak="song", duration=200),
            "2": _track("Song (Zed Remix)", "2", peak="remix", duration=240),
        }
    }
    meta = {"1": {"1": _remixed("Song", "1", "Zed") | {"duration": 200}, "2": _remixed("Song", "2")}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["remix", "song"]


def test_as_before_two_tracks_written_alike_keep_their_numbered_files(monkeypatch: pytest.MonkeyPatch):
    """With no remixer anywhere, "Song" and "Song (Remastered)" are both written "Song": neither moves a file."""
    formatting = msgspec.structs.replace(cfg.upload.formatting, strip_useless_versions=True)
    monkeypatch.setattr(cfg.upload, "formatting", formatting)
    base = {
        "1": {
            "1": _track("Track 01", "1", peak="first", numbered=True),
            "2": _track("Song (feat. Bob)", "2", peak="second", numbered=True),
        }
    }
    meta = {"1": {"1": _track("Song", "1"), "2": _track("Song (Remastered)", "2")}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["first", "second"]


def test_a_remix_s_written_title_leaves_the_plain_one_to_the_original(monkeypatch: pytest.MonkeyPatch):
    """With strip_useless_versions, the original "Song (Original Mix)" is written "Song": the remix credited to Zed is
    not, so the file "Song" is the original's."""
    formatting = msgspec.structs.replace(cfg.upload.formatting, strip_useless_versions=True)
    monkeypatch.setattr(cfg.upload, "formatting", formatting)
    base = {"1": {"1": _track("Song", "1", peak="song"), "2": _track("Song (Zed Mix)", "2", peak="mix")}}
    meta = {"1": {"1": _remixed("Song", "1", "Zed"), "2": _remixed("Song (Original Mix)", "2")}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["mix", "song"]


def test_as_before_a_track_with_a_version_pairs_by_its_written_title_whatever_remixers_it_credits(
    monkeypatch: pytest.MonkeyPatch,
):
    """A store giving the version apart ("Song", "Remastered") titles no remix: its written "Song" names its file."""
    formatting = msgspec.structs.replace(cfg.upload.formatting, strip_useless_versions=True)
    monkeypatch.setattr(cfg.upload, "formatting", formatting)
    base = {
        "1": {
            "1": _track("Tune", "1", peak="tune", numbered=True),
            "2": _track("Song", "2", peak="song", numbered=True),
        }
    }
    meta = {
        "1": {
            "1": _remixed("Song", "1", "Zed") | {"version": "Remastered"},
            "2": _remixed("Tune", "2", "Zed") | {"version": "Remastered"},
        }
    }

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["song", "tune"]


def test_as_before_a_file_crediting_a_remixer_is_known_by_its_own_title():
    """A file "Tune" whose tags credit Zed as remixer is not "Tune (Zed Remix)", the title of another file here."""
    base = {
        "1": {
            "1": _track("Tune (Zed Remix)", "1", peak="remix"),
            "2": _track("Tune", "2", peak="tune") | {"artists": [("Some Artist", "main"), ("Zed", "remixer")]},
        }
    }
    meta = {"1": {"1": _remixed("Tune (Zed Mix)", "1", "Zed"), "2": _remixed("Tune (Zed Remix)", "2")}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["tune", "remix"]


def test_as_before_a_featured_remix_is_written_with_its_guest_and_its_remixer(monkeypatch: pytest.MonkeyPatch):
    """With strip_useless_versions, Discogs' "Tune (feat. Bob)" remixed by Abe is written "Tune (feat. Bob) (Abe
    Remix)", as on master, not "Tune (Abe Remix)", which the next store's "Tune" remixed by Abe would take."""
    formatting = msgspec.structs.replace(cfg.upload.formatting, strip_useless_versions=True)
    monkeypatch.setattr(cfg.upload, "formatting", formatting)
    base = {"1": {"1": _remixed("Tune (feat. Bob)", "1", "Abe"), "2": _remixed("Tune [Abe Remix]", "2", "Abe")}}
    base["1"]["1"]["peak"], base["1"]["2"]["peak"] = "feat", "remix"
    meta = {"1": {"1": _remixed("Tune (feat. Bob)", "1"), "2": _remixed("Tune", "2") | {"version": "Abe Remix"}}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["feat", "remix"]


def test_as_before_a_file_titled_without_its_remix_pairs_by_its_title():
    """Where no file holds the remix in its title, the plain title still pairs it."""
    base = {"1": {"1": _track("Other", "1", peak="Other"), "2": _track("Song", "2", peak="Song")}}
    meta = {"1": {"1": _remixed("Song", "1", "Zed"), "2": _remixed("Other", "2")}}

    combined = combine_tracks(deepcopy(base), deepcopy(meta), True)

    assert [track["peak"] for track in combined["1"].values()] == ["Song", "Other"]


@pytest.mark.parametrize(
    ("duration", "seconds"),
    [
        ("4:05", 245),
        ("12:00", 720),
        ("1:02:03", 3723),
        (" 4:05 ", 245),
        ("", None),
        (None, None),
        ("4:0x", None),
        ("²:05", None),
    ],
)
def test_discogs_track_durations_are_read_in_seconds(duration, seconds):
    assert parse_duration(duration) == seconds


def test_beatport_track_length_is_kept_in_seconds():
    soup = {
        "tracks": [
            {
                "id": 1,
                "name": "Work",
                "mix_name": "Original Mix",
                "artists": [{"name": "Some Artist"}],
                "remixers": [],
                "is_available_for_streaming": True,
                "isrc": None,
                "length_ms": 245_900,
            }
        ]
    }

    tracks = asyncio.run(BeatportScraper().parse_tracks(soup))

    assert tracks["1"]["1"]["duration"] == 245


def test_local_tracks_carry_the_duration_of_their_file():
    tags = {
        "01 Work.flac": SimpleNamespace(
            artist=["Some Artist"],
            title="Work",
            tracknumber="1",
            discnumber=None,
            tracktotal=None,
            disctotal=None,
            replay_gain=None,
            peak=None,
            isrc=None,
        )
    }

    tracks = create_track_list(tags, False, {"01 Work.flac": {"duration": 245}})

    assert tracks["1"]["1"]["duration"] == 245
    assert tracks["1"]["1"]["numbered"] is True


def test_a_local_track_without_a_track_number_is_not_numbered():
    tags = {
        "Work.flac": SimpleNamespace(
            artist=["Some Artist"],
            title="Work",
            tracknumber=None,
            discnumber=None,
            tracktotal=None,
            disctotal=None,
            replay_gain=None,
            peak=None,
            isrc=None,
        )
    }

    tracks = create_track_list(tags, False)

    assert tracks["1"]["1"]["numbered"] is False


def test_a_track_number_int_cannot_read_is_not_numbered():
    # "²" passes str.isdigit() but int() rejects it.
    tags = {
        "Work.flac": SimpleNamespace(
            artist=["Some Artist"],
            title="Work",
            tracknumber="²",
            discnumber=None,
            tracktotal=None,
            disctotal=None,
            replay_gain=None,
            peak=None,
            isrc=None,
        )
    }

    tracks = create_track_list(tags, False)

    assert tracks["1"]["1"]["numbered"] is False


def test_a_track_number_with_spaces_is_numbered():
    # read_number strips spaces: " 2" is track 2, not a file to number by its place in the folder.
    tags = {
        name: SimpleNamespace(
            artist=["Some Artist"],
            title=name,
            tracknumber=number,
            discnumber=None,
            tracktotal=None,
            disctotal=None,
            replay_gain=None,
            peak=None,
            isrc=None,
        )
        for name, number in {"a.flac": " 2", "b.flac": " 1"}.items()
    }

    tracks = create_track_list(tags, False)

    assert {number: track["title"] for number, track in tracks["1"].items()} == {"2": "a.flac", "1": "b.flac"}


def test_a_scraped_track_without_a_local_one_merges_nothing():
    # Pairing is checked before any track is merged, so base comes out as it went in.
    base = {"1": {"1": _track("Work", "1")}}
    meta = {"1": {"1": _track("Work (Original Mix)", "1"), "2": _track("Django (Original Mix)", "2")}}
    untouched = deepcopy(base)

    with pytest.raises(TrackCombineError, match="Disc 1 track 2 does not exist"):
        combine_tracks(base, deepcopy(meta), True)

    assert base == untouched
