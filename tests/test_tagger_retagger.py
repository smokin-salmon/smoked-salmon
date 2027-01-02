import os
import struct
from types import SimpleNamespace

import anyio
import msgspec
import pytest
from mutagen.flac import FLAC, VCFLACDict

from salmon import cfg, interaction
from salmon.common.numbers import tag_number_or_one
from salmon.common.strings import main_artists_or_various
from salmon.errors import AmbiguousTrackOrderError, UploadError
from salmon.tagger.retagger import (
    Change,
    _track_key,
    append_guests_to_track_titles,
    create_artist_str,
    create_track_changes,
    delete_empty_folders,
    metadata_to_track_list,
    pair_files_with_tracks,
    rename_files,
    retag_files,
    tag_files,
)


def _trackmeta(title, track_no, disc_no):
    return {
        "title": title,
        "isrc": None,
        "track#": track_no,
        "disc#": disc_no,
        "tracktotal": None,
        "disctotal": None,
        "artists": [("Some Artist", "main")],
    }


def test_album_artist_keeps_the_order_given() -> None:
    # ALBUMARTIST used to sort the main artists while the track ARTIST kept their order.
    artists = [("Zed Leader", "main"), ("Alpha Band", "main"), ("Zed Leader", "main"), ("Some Guest", "guest")]

    assert main_artists_or_various(artists) == "Zed Leader & Alpha Band"


def test_artist_separates_with_commas_when_a_name_has_an_ampersand(monkeypatch) -> None:
    # ARTIST used " & " whenever a name had "&" in it, so "Simon & Garfunkel & Paul Desmond"; ALBUMARTIST used ", ".
    monkeypatch.setattr(cfg.upload.formatting, "guests_in_track_title", False)
    artists = [("Simon & Garfunkel", "main"), ("Paul Desmond", "main"), ("Earth, Wind & Fire", "guest"), ("X", "guest")]

    assert create_artist_str(artists) == "Simon & Garfunkel, Paul Desmond (feat. Earth, Wind & Fire, X)"


@pytest.mark.parametrize(
    ("guests", "feat"),
    [(["Zed", "Alpha"], "Zed & Alpha"), (["A", "B", "C", "D"], None), (["A", "B", "C", "D", "E"], None)],
    ids=["order given", "at the threshold", "above it"],
)
def test_guests_in_the_title_keep_their_order_and_become_various_at_the_threshold(monkeypatch, guests, feat) -> None:
    # The title sorted its guests, listed four of them and dropped five or more, which ARTIST then left out too.
    monkeypatch.setattr(cfg.upload.formatting, "various_artist_threshold", 4)
    track = {"title": "Song", "artists": [("Lead", "main"), *((g, "guest") for g in guests)]}

    title = append_guests_to_track_titles(track)

    assert title == f"Song (feat. {feat or cfg.upload.formatting.various_artist_word})"


@pytest.mark.parametrize("title", ["Song (Feat. Alice)", "Song (ft. Alice)"])
@pytest.mark.parametrize("guests", [2, 5])
def test_guests_are_not_credited_twice_when_the_title_has_a_feature_credit(monkeypatch, title, guests) -> None:
    # Only a lowercase "feat" counted, so "Song (Feat. Alice)" gained "(feat. ...)" after it
    monkeypatch.setattr(cfg.upload.formatting, "various_artist_threshold", 4)
    track = {"title": title, "artists": [("Lead", "main"), *((f"Guest {i}", "guest") for i in range(guests))]}

    new_title = append_guests_to_track_titles(track)

    assert new_title == title


@pytest.mark.parametrize("title", ["Defeat", "Feather"])
def test_guests_are_credited_when_a_title_word_only_contains_feat(title) -> None:
    # "feat" inside "Defeat" counted as a feature credit, so its guests were left out
    track = {"title": title, "artists": [("Lead", "main"), ("Guest A", "guest"), ("Guest B", "guest")]}

    new_title = append_guests_to_track_titles(track)

    assert new_title == f"{title} (feat. Guest A & Guest B)"


@pytest.mark.parametrize(
    ("title", "guests"),
    [
        pytest.param("Song (with C)", ["C"], id="with"),
        pytest.param("Song [with C]", ["C"], id="square brackets"),
        pytest.param("Song (vs. C)", ["C"], id="vs."),
        pytest.param("Song (vs C)", ["C"], id="vs"),
        pytest.param("Song ( WITH c)", ["C"], id="a space and any case"),
        pytest.param("Song (with C", ["C"], id="a bracket left open"),
        pytest.param("Song (with Beyoncé)", ["Beyonce"], id="an accent"),
        pytest.param("Song (with C & Strings)", ["C"], id="the guest and someone else"),
        pytest.param("Song (with D, C)", ["C", "D"], id="both guests in any order"),
        pytest.param("Song (with Simon & Garfunkel)", ["Simon & Garfunkel"], id="a guest of two names"),
        pytest.param("Song (with AC/DC)", ["AC/DC"], id="a guest of two names by a slash"),
        pytest.param("Song (with C (UK))", ["C (UK)"], id="a bracket in the guest's name"),
        pytest.param("Song (with Strings) (with C)", ["C"], id="a later bracket"),
        pytest.param("Song [with C] (Live)", ["C"], id="a square bracket, then another"),
        pytest.param("Song (with C) (X Remix)", ["C"], id="before a remix"),
    ],
)
def test_a_with_or_vs_bracket_naming_the_guests_is_their_credit(title, guests) -> None:
    # "Song (with C)" became "Song (with C) (feat. C)"
    track = {"title": title, "artists": [("Lead", "main"), *((g, "guest") for g in guests)]}

    new_title = append_guests_to_track_titles(track)

    assert new_title == title


@pytest.mark.parametrize(
    ("title", "guests", "expected"),
    [
        pytest.param("Song (with Strings)", ["C"], "Song (with Strings) (feat. C)", id="with names someone else"),
        pytest.param("Song (vs. Strings)", ["C"], "Song (vs. Strings) (feat. C)", id="vs. names someone else"),
        pytest.param("Song (with Cher)", ["C"], "Song (with Cher) (feat. C)", id="a name holding the guest's"),
        pytest.param("Song (with C's Band)", ["C"], "Song (with C's Band) (feat. C)", id="a name after the guest's"),
        pytest.param("Song (with C)", ["C", "D"], "Song (with C) (feat. C & D)", id="one guest of two"),
        pytest.param("Song (with C) (with D)", ["C", "D"], "Song (with C) (with D) (feat. C & D)", id="two brackets"),
        pytest.param("Song (with C and D)", ["C", "D"], "Song (with C and D) (feat. C & D)", id="and does not split"),
        pytest.param("Song with C", ["C"], "Song with C (feat. C)", id="no bracket"),
        pytest.param("Song (without C)", ["C"], "Song (without C) (feat. C)", id="without"),
        pytest.param("Song (Live with C)", ["C"], "Song (Live with C) (feat. C)", id="with not opening the bracket"),
        pytest.param(
            "Song (with Strings) (X Remix)", ["C"], "Song (with Strings) (feat. C) (X Remix)", id="then a remix"
        ),
        pytest.param("Song (X Remix)", ["C"], "Song (feat. C) (X Remix)", id="a remix is not a guest's credit"),
        pytest.param("Song (Remixed by X)", ["C"], "Song (Remixed by X) (feat. C)", id="nor remixed"),
        pytest.param("The Remixes", ["C"], "The Remixes (feat. C)", id="nor remixes"),
        pytest.param("Song (with C)", [], "Song (with C)", id="no guest"),
    ],
)
def test_as_before_a_with_or_vs_bracket_not_naming_the_guests_still_gains_them(title, guests, expected) -> None:
    track = {"title": title, "artists": [("Lead", "main"), *((g, "guest") for g in guests)]}

    new_title = append_guests_to_track_titles(track)

    assert new_title == expected


@pytest.mark.parametrize(
    "title",
    ["Heroic Feat", "6 Ft Under", "Song (feat. B)", "Song ft. B", "Song (FEATURING B)"],
)
def test_as_before_a_credit_word_counts_whoever_it_names_or_if_it_names_no_one(title) -> None:
    track = {"title": title, "artists": [("Lead", "main"), ("C", "guest")]}

    new_title = append_guests_to_track_titles(track)

    assert new_title == title


def _tagset(title, tracknumber, discnumber):
    return SimpleNamespace(
        artist=["Some Artist"],
        title=title,
        composer=None,
        conductor=None,
        comment=None,
        isrc=None,
        tracknumber=tracknumber,
        discnumber=discnumber,
        tracktotal=None,
        disctotal=None,
        # As a FLAC's tags: a field for every tag.
        has_field=lambda _key: True,
    )


def test_create_track_changes_matches_files_by_disc_and_track_number():
    # The tags dict is built out of disc/track order (as os.walk would give it),
    # so a positional zip against the metadata tracklist would pair the wrong
    # filename with the wrong track's changes.
    tags = {
        "1-02 Second.flac": _tagset("Old Second", tracknumber="2", discnumber="1"),
        "1-01 First.flac": _tagset("Old First", tracknumber="1", discnumber="1"),
        "2-01 Third.flac": _tagset("Old Third", tracknumber="1", discnumber="2"),
    }
    metadata = {
        "tracks": {
            "1": {
                "1": _trackmeta("New First", "1", "1"),
                "2": _trackmeta("New Second", "2", "1"),
            },
            "2": {
                "1": _trackmeta("New Third", "1", "2"),
            },
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old First", "New First") in changes["1-01 First.flac"]
    assert Change("title", "Old Second", "New Second") in changes["1-02 Second.flac"]
    assert Change("title", "Old Third", "New Third") in changes["2-01 Third.flac"]


def test_create_track_changes_keeps_file_order_when_discnumber_tags_are_missing():
    # A CD1/CD2 folder layout with no DISCNUMBER tag on any file: every file's disc
    # defaults to 1, so (disc, track) pairs collide across discs (track 1 of CD1 and
    # track 1 of CD2 both key as (1, 1)). Tags can't identify these files, so the
    # existing file order (already correct, as get_audio_files gives it) must be kept
    # instead of being reshuffled by an untrustworthy sort.
    tags = {
        "CD1/01.flac": _tagset("Old CD1 1", tracknumber="1", discnumber=None),
        "CD1/02.flac": _tagset("Old CD1 2", tracknumber="2", discnumber=None),
        "CD2/01.flac": _tagset("Old CD2 1", tracknumber="1", discnumber=None),
        "CD2/02.flac": _tagset("Old CD2 2", tracknumber="2", discnumber=None),
    }
    metadata = {
        "tracks": {
            "1": {
                "1": _trackmeta("New CD1 1", "1", "1"),
                "2": _trackmeta("New CD1 2", "2", "1"),
            },
            "2": {
                "1": _trackmeta("New CD2 1", "1", "2"),
                "2": _trackmeta("New CD2 2", "2", "2"),
            },
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old CD1 1", "New CD1 1") in changes["CD1/01.flac"]
    assert Change("title", "Old CD1 2", "New CD1 2") in changes["CD1/02.flac"]
    assert Change("title", "Old CD2 1", "New CD2 1") in changes["CD2/01.flac"]
    assert Change("title", "Old CD2 2", "New CD2 2") in changes["CD2/02.flac"]


def test_create_track_changes_falls_back_when_only_some_files_carry_a_discnumber_tag():
    # CD1's file has a (nonstandard) DISCNUMBER/TRACKNUMBER pair that reads as a high track
    # number; CD2's file has no DISCNUMBER tag at all, so it defaults to disc 1 with its own low
    # track number. Neither pair collides, so a plain sort by (disc, track) would trust them: it
    # would put CD2's file first and CD1's file second, backwards from the actual CD1/CD2 layout.
    # A mix of files with and without a DISCNUMBER tag can't be trusted, so this must fall back to
    # pairing by folder instead of mispairing off that sort.
    tags = {
        "CD1/01.flac": _tagset("Old CD1", tracknumber="5", discnumber="1"),
        "CD2/01.flac": _tagset("Old CD2", tracknumber="1", discnumber=None),
    }
    metadata = {
        "tracks": {
            "1": {"1": _trackmeta("New CD1", "1", "1")},
            "2": {"1": _trackmeta("New CD2", "1", "2")},
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old CD1", "New CD1") in changes["CD1/01.flac"]
    assert Change("title", "Old CD2", "New CD2") in changes["CD2/01.flac"]


@pytest.mark.parametrize("disc", ["", "CD1"], ids=["blank", "unreadable"])
def test_a_disc_tag_that_isnt_a_number_cant_order_files_across_folders_as_before(disc):
    tags = {
        "A/01.flac": _tagset("Old A", tracknumber="2", discnumber=disc),
        "B/01.flac": _tagset("Old B", tracknumber="1", discnumber=disc),
    }
    metadata = {"tracks": {"1": {"1": _trackmeta("One", "1", "1"), "2": _trackmeta("Two", "2", "1")}}}

    with pytest.raises(AmbiguousTrackOrderError):
        pair_files_with_tracks(tags, metadata)


def test_create_track_changes_trusts_continuous_track_numbers_with_no_discnumber_tag_anywhere():
    # A flat, single folder holding a two-disc release with no DISCNUMBER tag on any file, and
    # TRACKNUMBER counting straight through both discs (1..6, not restarting at each disc). Every
    # file defaults to disc 1, so the (disc, track) keys are unique on tracknumber alone and this
    # has always retagged correctly by a plain tag sort, positionally against the metadata's
    # flattened disc 1 then disc 2 track list. DISCNUMBER being absent on every file (not just
    # some) is exactly the case the disc-folder fallback is not needed for.
    tags = {f"{n:02d}.flac": _tagset(f"Old {n}", tracknumber=str(n), discnumber=None) for n in range(1, 7)}
    metadata = {
        "tracks": {
            "1": {str(t): _trackmeta(f"New 1-{t}", str(t), "1") for t in range(1, 4)},
            "2": {str(t): _trackmeta(f"New 2-{t}", str(t), "2") for t in range(1, 4)},
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old 4", "New 2-1") in changes["04.flac"]


def test_create_track_changes_falls_back_when_tag_pairs_do_not_match_the_metadata_discs():
    # Every file carries a distinct, parseable DISCNUMBER/TRACKNUMBER pair, so the tags look
    # trustworthy by uniqueness alone: (1, 1), (1, 2), (1, 3), (2, 1). But the metadata gives each
    # of two discs two tracks, so disc 1 has no track "3" and disc 2's second track has no file at
    # all. Trusting the unique-looking pairs would zip the file tagged (1, 3) onto disc 2's first
    # track. The tag pairs must match the metadata's real disc/track pairs, not just be unique
    # among themselves; the files aren't in a folder per disc either, so this must refuse.
    tags = {
        "a.flac": _tagset("Old a", tracknumber="1", discnumber="1"),
        "b.flac": _tagset("Old b", tracknumber="2", discnumber="1"),
        "c.flac": _tagset("Old c", tracknumber="3", discnumber="1"),
        "d.flac": _tagset("Old d", tracknumber="1", discnumber="2"),
    }
    metadata = {
        "tracks": {
            "1": {"1": _trackmeta("New 1-1", "1", "1"), "2": _trackmeta("New 1-2", "2", "1")},
            "2": {"1": _trackmeta("New 2-1", "1", "2"), "2": _trackmeta("New 2-2", "2", "2")},
        }
    }

    with pytest.raises(AmbiguousTrackOrderError, match="DISCNUMBER"):
        create_track_changes(tags, metadata)


def test_create_track_changes_orders_ten_plus_discs_naturally():
    # gather_tags lists CD10 before CD2 (a path with no leading number sorts as text). With no
    # DISCNUMBER tags every file collides on (1, 1), so the fallback must order the disc folders
    # naturally (CD2 before CD10), not lexically.
    tags = {f"CD{disc}/01.flac": _tagset(f"Old CD{disc}", tracknumber="1", discnumber=None) for disc in (1, 10, 2)}
    metadata = {"tracks": {str(disc): {"1": _trackmeta(f"New CD{disc}", "1", str(disc))} for disc in (1, 2, 10)}}

    changes = create_track_changes(tags, metadata)

    for disc in (1, 2, 10):
        assert Change("title", f"Old CD{disc}", f"New CD{disc}") in changes[f"CD{disc}/01.flac"]


def test_create_track_changes_refuses_a_flat_folder_without_disc_tags():
    # Track-first names in one flat folder (01-CD1, 01-CD2, 02-CD1, 02-CD2): no DISCNUMBER tags,
    # and the file order interleaves the two discs while the metadata goes disc by disc. Neither
    # the tags nor a folder per disc can sort this out, so retagging must refuse rather than
    # silently write CD2's titles onto CD1's files.
    tags = {
        name: _tagset(f"Old {name}", tracknumber=track, discnumber=None)
        for name, track in (
            ("01-CD1.flac", "1"),
            ("01-CD2.flac", "1"),
            ("02-CD1.flac", "2"),
            ("02-CD2.flac", "2"),
        )
    }
    metadata = {
        "tracks": {
            str(disc): {str(track): _trackmeta(f"New {disc}-{track}", str(track), str(disc)) for track in (1, 2)}
            for disc in (1, 2)
        }
    }

    with pytest.raises(AmbiguousTrackOrderError, match="DISCNUMBER"):
        create_track_changes(tags, metadata)


def test_tag_files_skips_retagging_a_flat_folder_without_disc_tags_instead_of_crashing(capsys):
    # Same flat, disc-encoded-in-the-name layout as above, but exercised through tag_files, the
    # entry point the uploader actually calls. It must print the refusal and return so the upload
    # continues with the files' current tags, not raise out and abort the whole run.
    tags = {
        name: _tagset(f"Old {name}", tracknumber=track, discnumber=None)
        for name, track in (
            ("01-CD1.flac", "1"),
            ("01-CD2.flac", "1"),
            ("02-CD1.flac", "2"),
            ("02-CD2.flac", "2"),
        )
    }
    metadata = {
        "title": "Some Album",
        "edition_title": None,
        "genres": [],
        "group_year": None,
        "label": None,
        "catno": None,
        "artists": [("Some Artist", "main")],
        "upc": None,
        "comment": None,
        "tracks": {
            str(disc): {str(track): _trackmeta(f"New {disc}-{track}", str(track), str(disc)) for track in (1, 2)}
            for disc in (1, 2)
        },
    }

    anyio.run(lambda: tag_files("/unused", tags, metadata, auto_rename=True))

    output = capsys.readouterr().out
    assert "DISCNUMBER" in output
    assert "Skipping retagging procedure" in output


def test_create_track_changes_refuses_disc_folders_whose_track_counts_differ_from_the_metadata():
    # Three files under CD1, one under CD2, against metadata that expects two tracks per disc.
    # The folder split cannot be trusted to line files up with the right disc's tracks.
    tags = {
        "CD1/01.flac": _tagset("a", tracknumber="1", discnumber=None),
        "CD1/02.flac": _tagset("b", tracknumber="2", discnumber=None),
        "CD1/03.flac": _tagset("c", tracknumber="3", discnumber=None),
        "CD2/01.flac": _tagset("d", tracknumber="1", discnumber=None),
    }
    metadata = {
        "tracks": {
            str(disc): {str(track): _trackmeta(f"New {disc}-{track}", str(track), str(disc)) for track in (1, 2)}
            for disc in (1, 2)
        }
    }

    with pytest.raises(AmbiguousTrackOrderError, match="DISCNUMBER"):
        create_track_changes(tags, metadata)


def test_create_track_changes_orders_a_single_disc_single_folder_with_duplicate_track_tags_by_file_name():
    # A single-disc release, one folder, every file tagged TRACKNUMBER=1 (the bad tags that are
    # exactly why someone would retag). On master this falls back to file order and retags; the
    # disc-folder fallback must keep doing that instead of refusing just because a single disc
    # can't resolve any other way.
    tags = {
        "01 First.flac": _tagset("Old First", tracknumber="1", discnumber=None),
        "02 Second.flac": _tagset("Old Second", tracknumber="1", discnumber=None),
        "03 Third.flac": _tagset("Old Third", tracknumber="1", discnumber=None),
    }
    metadata = {
        "tracks": {
            "1": {
                "1": _trackmeta("New First", "1", "1"),
                "2": _trackmeta("New Second", "2", "1"),
                "3": _trackmeta("New Third", "3", "1"),
            }
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old First", "New First") in changes["01 First.flac"]
    assert Change("title", "Old Second", "New Second") in changes["02 Second.flac"]
    assert Change("title", "Old Third", "New Third") in changes["03 Third.flac"]


def test_create_track_changes_orders_a_single_disc_single_folder_with_no_track_tags_by_file_name():
    # No file in the folder carries a TRACKNUMBER tag at all: still not ambiguous when the file
    # names are, so this must retag by file name order rather than refuse.
    tags = {
        "01 First.flac": _tagset("Old First", tracknumber=None, discnumber=None),
        "02 Second.flac": _tagset("Old Second", tracknumber=None, discnumber=None),
    }
    metadata = {
        "tracks": {
            "1": {
                "1": _trackmeta("New First", "1", "1"),
                "2": _trackmeta("New Second", "2", "1"),
            }
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old First", "New First") in changes["01 First.flac"]
    assert Change("title", "Old Second", "New Second") in changes["02 Second.flac"]


def test_create_track_changes_orders_by_file_name_when_a_name_holds_a_digit_int_cannot_parse():
    # Same no-track-tag, single-disc, single-folder fallback as above, but one file's name has a
    # superscript "2" next to ordinary digits ("01²2.flac"): str.isdigit() accepts it as a
    # split segment on its own, and int() then rejects it. The natural-order file-name fallback
    # must not raise out of retagging over a file name like that.
    tags = {
        "01²2.flac": _tagset("Old First", tracknumber=None, discnumber=None),
        "02.flac": _tagset("Old Second", tracknumber=None, discnumber=None),
    }
    metadata = {
        "tracks": {
            "1": {
                "1": _trackmeta("New First", "1", "1"),
                "2": _trackmeta("New Second", "2", "1"),
            }
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old First", "New First") in changes["01²2.flac"]
    assert Change("title", "Old Second", "New Second") in changes["02.flac"]


def test_tag_files_skips_retagging_when_one_disc_folder_is_genuinely_ambiguous(capsys):
    # A two-disc release with a proper folder per disc: CD1's files have no track tags and tie
    # under natural file-name order too (same name, different case), so CD1 alone can't be
    # resolved. tag_files must print the refusal and return, leaving the upload to continue with
    # the files' current tags, rather than raising out of tag_files and aborting the run.
    tags = {
        "CD1/Track.flac": _tagset("Old A", tracknumber=None, discnumber=None),
        "CD1/track.flac": _tagset("Old B", tracknumber=None, discnumber=None),
        "CD2/01.flac": _tagset("Old CD2 1", tracknumber="1", discnumber=None),
    }
    metadata = {
        "title": "Some Album",
        "edition_title": None,
        "genres": [],
        "group_year": None,
        "label": None,
        "catno": None,
        "artists": [("Some Artist", "main")],
        "upc": None,
        "comment": None,
        "tracks": {
            "1": {
                "1": _trackmeta("New CD1 1", "1", "1"),
                "2": _trackmeta("New CD1 2", "2", "1"),
            },
            "2": {
                "1": _trackmeta("New CD2 1", "1", "2"),
            },
        },
    }

    anyio.run(lambda: tag_files("/unused", tags, metadata, auto_rename=True))

    output = capsys.readouterr().out
    assert "DISCNUMBER" in output
    assert "Skipping retagging procedure" in output


def test_create_track_changes_handles_the_one_folder_disc_dot_track_layout():
    # #479's one-folder layout keeps a multi-disc release flat, files named "<disc>.<track> ...".
    # The tags already carry real DISCNUMBER/TRACKNUMBER values by that point, so this stays on
    # the tag-sorted path rather than tripping the folder-collision fallback.
    tags = {
        "2.01 Third.flac": _tagset("Old Third", tracknumber="1", discnumber="2"),
        "1.01 First.flac": _tagset("Old First", tracknumber="1", discnumber="1"),
        "1.02 Second.flac": _tagset("Old Second", tracknumber="2", discnumber="1"),
    }
    metadata = {
        "tracks": {
            "1": {
                "1": _trackmeta("New First", "1", "1"),
                "2": _trackmeta("New Second", "2", "1"),
            },
            "2": {
                "1": _trackmeta("New Third", "1", "2"),
            },
        }
    }

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old First", "New First") in changes["1.01 First.flac"]
    assert Change("title", "Old Second", "New Second") in changes["1.02 Second.flac"]
    assert Change("title", "Old Third", "New Third") in changes["2.01 Third.flac"]


def _two_discs_of_two():
    return {
        "tracks": {
            str(disc): {str(track): _trackmeta(f"New {disc}-{track}", str(track), str(disc)) for track in (1, 2)}
            for disc in (1, 2)
        }
    }


def test_disc_tags_order_a_flat_folder_when_the_metadata_has_one_disc():
    # A flat folder tagged as two discs of two, against metadata that lists the four tracks as one disc.
    # The titles do not match (another language or edition), so only the tags can order the files: by
    # file name, "02 Beta" (disc 1 track 2) would sort after "01 Gamma" (disc 2 track 1) and swap titles.
    files = {
        "01 Alpha.flac": ("1", "1"),
        "02 Beta.flac": ("1", "2"),
        "01 Gamma.flac": ("2", "1"),
        "02 Delta.flac": ("2", "2"),
    }
    tags = {name: _tagset(f"Old {name}", tracknumber=track, discnumber=disc) for name, (disc, track) in files.items()}
    metadata = {"tracks": {"1": {str(n): _trackmeta(f"New {n}", str(n), "1") for n in range(1, 5)}}}

    changes = create_track_changes(tags, metadata)

    for n, name in enumerate(files, 1):
        assert Change("title", f"Old {name}", f"New {n}") in changes[name]


def test_tracks_numbered_through_one_tagged_disc_fill_the_metadata_discs():
    # Four files tagged disc 1, tracks 1 to 4, against two discs of two: the files line up with the
    # tracklist in order, so they tag rather than refuse.
    tags = {f"0{n}.flac": _tagset(f"Old {n}", tracknumber=str(n), discnumber="1") for n in range(1, 5)}

    changes = create_track_changes(tags, _two_discs_of_two())

    assert Change("title", "Old 3", "New 2-1") in changes["03.flac"]
    assert Change("title", "Old 4", "New 2-2") in changes["04.flac"]


def test_names_without_a_number_are_not_an_order():
    # Two files share TRACKNUMBER 1 and their names carry no number: alphabetical order says nothing
    # about which is track 1, so this must refuse rather than tag "Apple" as track 1.
    tags = {name: _tagset(f"Old {name}", tracknumber="1", discnumber=None) for name in ("Zebra.flac", "Apple.flac")}
    metadata = {"tracks": {"1": {"1": _trackmeta("New 1", "1", "1"), "2": _trackmeta("New 2", "2", "1")}}}

    with pytest.raises(AmbiguousTrackOrderError, match="DISCNUMBER and TRACKNUMBER"):
        create_track_changes(tags, metadata)


def test_a_track_tag_that_pins_a_file_orders_unnumbered_names_that_agree_with_it():
    tags = {
        "Zebra.flac": _tagset("Old Zebra", tracknumber=None, discnumber=None),
        "Apple.flac": _tagset("Old Apple", tracknumber="1", discnumber=None),
    }
    metadata = {"tracks": {"1": {"1": _trackmeta("New 1", "1", "1"), "2": _trackmeta("New 2", "2", "1")}}}

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old Apple", "New 1") in changes["Apple.flac"]
    assert Change("title", "Old Zebra", "New 2") in changes["Zebra.flac"]


def test_unnumbered_names_that_put_a_pinned_file_elsewhere_are_not_an_order():
    # Zebra's tag says track 1, but by name it sorts second: the names would tag Apple as track 1.
    tags = {
        "Zebra.flac": _tagset("Old Zebra", tracknumber="1", discnumber=None),
        "Apple.flac": _tagset("Old Apple", tracknumber=None, discnumber=None),
    }
    metadata = {"tracks": {"1": {"1": _trackmeta("New 1", "1", "1"), "2": _trackmeta("New 2", "2", "1")}}}

    with pytest.raises(AmbiguousTrackOrderError, match="DISCNUMBER and TRACKNUMBER"):
        create_track_changes(tags, metadata)


def test_tag_number_or_one_reads_the_number_part_of_a_slash_pair():
    assert tag_number_or_one(SimpleNamespace(discnumber="3/12"), "discnumber") == 3


def test_tag_number_or_one_defaults_missing_tags_to_one():
    assert tag_number_or_one(SimpleNamespace(discnumber=None), "discnumber") == 1
    assert tag_number_or_one({}, "discnumber") == 1


def test_tag_number_or_one_unwraps_a_list_value():
    assert tag_number_or_one({"tracknumber": ["7"]}, "tracknumber") == 7


def test_tag_number_or_one_defaults_a_digit_like_value_int_cannot_parse():
    # "²" (superscript two) passes str.isdigit() but int() rejects it; a malformed
    # TRACKNUMBER like this must read as unparseable rather than raise out of retagging.
    assert tag_number_or_one({"tracknumber": ["²"]}, "tracknumber") == 1


def _formatting(**settings):
    """The formatting config with fixed file templates, plus ``settings``, built as a config file would be."""
    fields = msgspec.structs.asdict(cfg.upload.formatting)
    fields.pop("split_multi_disc_into_folders", None)
    fields.update(
        file_template="{tracknumber}. {artist} - {title}",
        one_album_artist_file_template="{tracknumber}. {title}",
        no_artist_in_filename_if_only_one_album_artist=True,
    )
    fields.update(settings)
    return msgspec.convert(fields, type(cfg.upload.formatting))


def _single_folder(monkeypatch, **settings):
    monkeypatch.setattr(cfg.upload, "formatting", _formatting(split_multi_disc_into_folders=False, **settings))


def _release(root, tracks, others=()):
    """Write a release's files, each holding its own path, and return the tags and metadata of its tracks.

    ``tracks`` maps a track's path to its (disc, track) numbers; a disc of None leaves the tag out.
    """
    tags = {}
    discs = {}
    for name, (disc, track) in tracks.items():
        tags[name] = SimpleNamespace(
            artist=["Some Artist"],
            title=f"Title {disc}-{track}",
            tracknumber=str(track),
            discnumber=None if disc is None else str(disc),
        )
        discs.setdefault(str(disc or 1), {})[str(track)] = {"artists": [("Some Artist", "main")]}
    for name in [*tracks, *others]:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(name)
    return tags, {"tracks": discs}


def _tree(root):
    """Every file and folder under ``root``, each file with the path it was written at."""
    return sorted(
        (path.relative_to(root).as_posix(), None if path.is_dir() else path.read_text()) for path in root.rglob("*")
    )


def _contents(root):
    return sorted(text for _, text in _tree(root) if text is not None)


def _two_discs(first=2, second=1, folder="Disc {}"):
    tracks = {f"{folder.format(1)}/a{n:03d}.flac": (1, n) for n in range(1, first + 1)}
    tracks.update({f"{folder.format(2)}/b{n:03d}.flac": (2, n) for n in range(1, second + 1)})
    return tracks


# Each case: the tracks, the other files, the source, and the names master gives them.
DEFAULT_LAYOUT_CASES = {
    "single-disc": (
        {"a.flac": (1, 1), "b.flac": (1, 2)},
        ["rip.log"],
        "CD",
        ["01. Title 1-1.flac", "02. Title 1-2.flac", "rip.log"],
    ),
    "multi-disc-cd": (
        _two_discs(),
        ["Disc 1/rip.log", "Disc 1/Scans/front.jpg", "Disc 2/rip.log", "cover.jpg"],
        "CD",
        [
            "CD01",
            "CD01/01. Title 1-1.flac",
            "CD01/02. Title 1-2.flac",
            "CD01/Scans",
            "CD01/Scans/front.jpg",
            "CD01/rip.log",
            "CD02",
            "CD02/01. Title 2-1.flac",
            "CD02/rip.log",
            "cover.jpg",
        ],
    ),
    "multi-disc-vinyl": (
        _two_discs(),
        [],
        "Vinyl",
        ["LP01", "LP01/01. Title 1-1.flac", "LP01/02. Title 1-2.flac", "LP02", "LP02/01. Title 2-1.flac"],
    ),
    "multi-disc-web": (
        _two_discs(),
        [],
        "WEB",
        ["Part01", "Part01/01. Title 1-1.flac", "Part01/02. Title 1-2.flac", "Part02", "Part02/01. Title 2-1.flac"],
    ),
    "single-disc-100-tracks": (
        {f"{n:03d}.flac": (1, n) for n in range(1, 102)},
        [],
        "CD",
        sorted(f"{n:02d}. Title 1-{n}.flac" for n in range(1, 102)),
    ),
    "multi-disc-100-tracks": (
        _two_discs(first=101, second=2),
        [],
        "CD",
        sorted(
            ["CD01", "CD02", "CD02/01. Title 2-1.flac", "CD02/02. Title 2-2.flac"]
            + [f"CD01/{n:02d}. Title 1-{n}.flac" for n in range(1, 102)]
        ),
    ),
}


@pytest.mark.parametrize("setting", [{}, {"split_multi_disc_into_folders": True}], ids=["absent", "true"])
@pytest.mark.parametrize("case", DEFAULT_LAYOUT_CASES)
def test_rename_files_names_are_unchanged_by_default(tmp_path, monkeypatch, case, setting) -> None:
    tracks, others, source, expected = DEFAULT_LAYOUT_CASES[case]
    monkeypatch.setattr(cfg.upload, "formatting", _formatting(**setting))
    tags, metadata = _release(tmp_path, tracks, others)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source=source))

    assert [name for name, _ in _tree(tmp_path)] == expected


@pytest.mark.parametrize("case", ["single-disc", "single-disc-100-tracks"])
def test_rename_files_single_folder_setting_leaves_single_disc_releases_alone(tmp_path, monkeypatch, case) -> None:
    tracks, others, source, expected = DEFAULT_LAYOUT_CASES[case]
    _single_folder(monkeypatch)
    tags, metadata = _release(tmp_path, tracks, others)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source=source))

    assert [name for name, _ in _tree(tmp_path)] == expected


def test_rename_files_can_keep_a_multi_disc_release_in_one_folder(tmp_path, monkeypatch) -> None:
    _single_folder(monkeypatch)
    tags, metadata = _release(tmp_path, _two_discs())

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [
        ("1.01. Title 1-1.flac", "Disc 1/a001.flac"),
        ("1.02. Title 1-2.flac", "Disc 1/a002.flac"),
        ("2.01. Title 2-1.flac", "Disc 2/b001.flac"),
    ]


def test_rename_files_single_folder_pads_numbers_to_the_largest(tmp_path, monkeypatch) -> None:
    _single_folder(monkeypatch)
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (1, 100), "c.flac": (10, 1)})

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert [name for name, _ in _tree(tmp_path)] == [
        "01.001. Title 1-1.flac",
        "01.100. Title 1-100.flac",
        "10.001. Title 10-1.flac",
    ]


def test_rename_files_single_folder_names_each_disc_folders_files_for_its_disc(tmp_path, monkeypatch) -> None:
    _single_folder(monkeypatch)
    others = [
        f"Disc {disc}/{name}"
        for disc in (1, 2)
        for name in ("rip.log", "rip.cue", "cover.jpg", "folder.jpg", "Scans/front.jpg", "Scans/back.jpg")
    ]
    tags, metadata = _release(tmp_path, _two_discs(), [*others, "cover.jpg"])
    before = _contents(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _contents(tmp_path) == before
    assert _tree(tmp_path) == [
        ("1.01. Title 1-1.flac", "Disc 1/a001.flac"),
        ("1.02. Title 1-2.flac", "Disc 1/a002.flac"),
        ("2.01. Title 2-1.flac", "Disc 2/b001.flac"),
        ("Scans.1", None),
        ("Scans.1/back.jpg", "Disc 1/Scans/back.jpg"),
        ("Scans.1/front.jpg", "Disc 1/Scans/front.jpg"),
        ("Scans.2", None),
        ("Scans.2/back.jpg", "Disc 2/Scans/back.jpg"),
        ("Scans.2/front.jpg", "Disc 2/Scans/front.jpg"),
        ("cover.1.jpg", "Disc 1/cover.jpg"),
        ("cover.2.jpg", "Disc 2/cover.jpg"),
        ("cover.jpg", "cover.jpg"),
        ("folder.1.jpg", "Disc 1/folder.jpg"),
        ("folder.2.jpg", "Disc 2/folder.jpg"),
        ("rip.1.cue", "Disc 1/rip.cue"),
        ("rip.1.log", "Disc 1/rip.log"),
        ("rip.2.cue", "Disc 2/rip.cue"),
        ("rip.2.log", "Disc 2/rip.log"),
    ]


def test_rename_files_single_folder_leaves_a_file_whose_new_name_is_taken(tmp_path, monkeypatch) -> None:
    _single_folder(monkeypatch)
    tags, metadata = _release(tmp_path, _two_discs(), ["Disc 1/cover.jpg", "Disc 2/cover.jpg", "cover.1.jpg"])
    before = _contents(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    tree = _tree(tmp_path)
    assert _contents(tmp_path) == before
    assert ("cover.1.jpg", "cover.1.jpg") in tree
    assert ("Disc 1/cover.jpg", "Disc 1/cover.jpg") in tree
    assert ("cover.2.jpg", "Disc 2/cover.jpg") in tree
    assert not (tmp_path / "Disc 2").exists()


def test_rename_files_single_folder_keeps_the_names_from_a_folder_of_several_discs(tmp_path, monkeypatch) -> None:
    # One folder holds both discs' tracks, so there is no one disc to name its other files for: they keep
    # their names, and one that would replace a file already in the release folder stays where it is.
    _single_folder(monkeypatch)
    tags, metadata = _release(tmp_path, _two_discs(folder="Audio"), ["Audio/rip.log", "Audio/cover.jpg", "cover.jpg"])
    before = _contents(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    tree = _tree(tmp_path)
    assert _contents(tmp_path) == before
    assert ("rip.log", "Audio/rip.log") in tree
    assert ("cover.jpg", "cover.jpg") in tree
    assert ("Audio/cover.jpg", "Audio/cover.jpg") in tree


def test_rename_files_single_folder_moves_a_folder_of_tracks_inside_another_on_its_own_pass(
    tmp_path, monkeypatch
) -> None:
    # Disc 1/Bonus holds tracks too: Disc 1's pass used to move it whole, and its own pass then found it gone.
    _single_folder(monkeypatch)
    tracks = {"Disc 1/a.flac": (1, 1), "Disc 1/Bonus/b.flac": (1, 2), "Disc 2/c.flac": (2, 1)}
    tags, metadata = _release(tmp_path, tracks, ["Disc 1/rip.log", "Disc 1/Bonus/notes.txt", "Disc 2/rip.log"])
    before = _contents(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _contents(tmp_path) == before
    assert [(name, origin) for name, origin in _tree(tmp_path) if origin is not None] == [
        ("1.01. Title 1-1.flac", "Disc 1/a.flac"),
        ("1.02. Title 1-2.flac", "Disc 1/Bonus/b.flac"),
        ("2.01. Title 2-1.flac", "Disc 2/c.flac"),
        ("notes.1.txt", "Disc 1/Bonus/notes.txt"),
        ("rip.1.log", "Disc 1/rip.log"),
        ("rip.2.log", "Disc 2/rip.log"),
    ]
    assert not [d for d in tmp_path.rglob("*") if d.is_dir() and not any(d.iterdir())]
    assert not (tmp_path / "Disc 1").exists()


def test_delete_empty_folders_removes_an_emptied_chain_and_keeps_the_rest(tmp_path) -> None:
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "keep.txt").write_text("x")

    delete_empty_folders(str(tmp_path))

    assert not (tmp_path / "a").exists()
    assert (tmp_path / "d" / "keep.txt").exists()
    assert tmp_path.exists()


def test_delete_empty_folders_keeps_an_album_folder_left_with_nothing(tmp_path) -> None:
    (tmp_path / "a").mkdir()
    delete_empty_folders(str(tmp_path))

    assert not (tmp_path / "a").exists()
    assert tmp_path.is_dir()


def test_delete_empty_folders_keeps_an_album_folder_with_nothing_in_it(tmp_path) -> None:
    delete_empty_folders(str(tmp_path))

    assert tmp_path.is_dir()


def test_delete_empty_folders_does_not_follow_or_remove_a_symlink(tmp_path) -> None:
    album = tmp_path / "album"
    outside = tmp_path / "outside"
    album.mkdir()
    (outside / "inner").mkdir(parents=True)
    try:
        (album / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privileges here")

    delete_empty_folders(str(album))

    assert (album / "link").is_symlink()
    assert (outside / "inner").is_dir()


@pytest.mark.parametrize(
    ("tracks", "template"),
    [
        pytest.param(_two_discs(first=1, second=1), "{title}", id="same-title-on-two-discs"),
        pytest.param({"CD1/01.flac": (None, 1), "CD2/01.flac": (None, 1)}, None, id="no-disc-numbers"),
    ],
)
def test_rename_files_single_folder_renames_nothing_when_two_tracks_get_one_name(
    tmp_path, monkeypatch, tracks, template
) -> None:
    templates = {"file_template": template, "one_album_artist_file_template": template} if template else {}
    _single_folder(monkeypatch, **templates)
    tags, metadata = _release(tmp_path, tracks, ["CD1/rip.log"])
    metadata["tracks"].setdefault("2", metadata["tracks"]["1"])
    for tagset in tags.values():
        tagset.title = "Intro"
    before = _tree(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == before


def test_rename_files_single_folder_renames_nothing_over_an_existing_file(tmp_path, monkeypatch) -> None:
    _single_folder(monkeypatch)
    tags, metadata = _release(tmp_path, _two_discs(), ["2.01. Title 2-1.flac"])
    before = _tree(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == before


def test_rename_files_single_folder_updates_the_spectral_file_names(tmp_path, monkeypatch) -> None:
    _single_folder(monkeypatch)
    tags, metadata = _release(tmp_path, _two_discs())
    spectral_ids = {1: "Disc 1/a001.flac", 2: "Disc 1/a002.flac", 3: "Disc 2/b001.flac"}

    anyio.run(
        lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=spectral_ids, source="CD")
    )

    assert spectral_ids == {1: "1.01. Title 1-1.flac", 2: "1.02. Title 1-2.flac", 3: "2.01. Title 2-1.flac"}


def test_rename_files_never_replaces_a_file_when_two_folders_go_to_one_disc_folder(tmp_path, monkeypatch) -> None:
    # Two folders of disc 1 tracks both go to CD01: the second folder's cover.jpg used to replace the first's.
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tracks = {"Disc 1/a.flac": (1, 1), "Disc 1 bonus/b.flac": (1, 2), "Disc 2/c.flac": (2, 1)}
    tags, metadata = _release(tmp_path, tracks, ["Disc 1/cover.jpg", "Disc 1 bonus/cover.jpg"])
    before = _contents(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    tree = _tree(tmp_path)
    assert _contents(tmp_path) == before
    assert ("CD01/cover.jpg", "Disc 1/cover.jpg") in tree
    assert ("Disc 1 bonus/cover.jpg", "Disc 1 bonus/cover.jpg") in tree


def test_rename_files_renames_nothing_when_tracks_from_two_folders_get_one_name(tmp_path, monkeypatch) -> None:
    # A single-disc release whose tracks sit in two folders: both are moved into the release folder, and
    # the second one given the same name used to replace the first.
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"CD1/01.flac": (None, 1), "CD2/01.flac": (None, 1)})
    for tagset in tags.values():
        tagset.title = "Intro"
    before = _tree(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == before


def test_rename_files_renames_nothing_over_a_track_already_in_a_disc_folder(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tracks = {"CD01/01. Title 1-1.flac": (1, 1), "Disc 1/dup.flac": (1, 1), "Disc 2/b.flac": (2, 1)}
    tags, metadata = _release(tmp_path, tracks)
    before = _tree(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == before


def test_rename_files_moves_a_file_away_before_another_takes_its_name(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting(one_album_artist_file_template="{tracknumber}"))
    tags, metadata = _release(tmp_path, {"01.flac": (1, 2), "02.flac": (1, 3)})

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [("02.flac", "01.flac"), ("03.flac", "02.flac")]


def test_rename_files_renames_nothing_when_two_files_swap_names(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting(one_album_artist_file_template="{tracknumber}"))
    tags, metadata = _release(tmp_path, {"01.flac": (1, 2), "02.flac": (1, 1)})
    before = _tree(tmp_path)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == before


def test_rename_files_stops_when_a_new_name_is_taken_after_the_check(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (1, 2)})

    async def confirm(*_args, **_kwargs):
        (tmp_path / "02. Title 1-2.flac").write_text("someone else's")
        return True

    monkeypatch.setattr(interaction, "confirm", confirm)

    with pytest.raises(UploadError) as raised:
        anyio.run(
            lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=False, spectral_ids=None, source="CD")
        )

    # The rename made before the stop is put back.
    assert _tree(tmp_path) == [
        ("02. Title 1-2.flac", "someone else's"),
        ("a.flac", "a.flac"),
        ("b.flac", "b.flac"),
    ]
    assert "b.flac" in str(raised.value)


def test_rename_files_stops_at_the_first_failed_rename_and_names_the_files_left(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (1, 2), "c.flac": (1, 3)})
    link = os.link
    calls = []

    def failing_link(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise PermissionError(13, "Permission denied", src)
        link(src, dst)

    # A file is renamed by a hard link; the renames made before the stop are put back.
    monkeypatch.setattr(os, "link", failing_link)

    with pytest.raises(UploadError) as raised:
        anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert len(calls) == 3
    assert [name for name, _ in _tree(tmp_path)] == ["a.flac", "b.flac", "c.flac"]
    message = str(raised.value)
    assert "a.flac" in message
    assert "b.flac" in message
    assert "c.flac" in message
    assert "undone" in message


def _write_flac(path, **tags: str) -> None:
    """A FLAC with no audio: a STREAMINFO block and the given Vorbis comments, key case preserved."""
    streaminfo = struct.pack(">HH", 4096, 4096) + bytes(6)
    streaminfo += ((44100 << 44) | (1 << 41) | (15 << 36)).to_bytes(8, "big") + bytes(16)
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(streaminfo).to_bytes(3, "big") + streaminfo)
    audio = FLAC(path)
    for key, value in tags.items():
        audio[key] = value
    audio.save()


def test_retag_files_writes_uppercase_vorbis_comment_keys(tmp_path):
    """Retagging replaces a comment, and mutagen keeps the case of the name it is given.

    The field map is lowercase, so a file tagged ARTIST came back as artist. Vorbis comment names are
    case-insensitive, but the spec recommends uppercase.
    """
    _write_flac(
        tmp_path / "01.flac",
        ARTIST="Old Artist",
        title="Old Title",
        ALBUM="Old Album",
        CATALOGNUMBER="OLD",
        ENCODER="reference",
    )

    retag_files(
        str(tmp_path),
        {"album": "New Album", "albumartist": "Album Artist", "catno": "CAT-1"},
        {"01.flac": [Change("title", "Old Title", "New Title"), Change("artist", "Old Artist", "New Artist")]},
    )

    audio = FLAC(tmp_path / "01.flac")
    comments = audio.tags
    assert isinstance(comments, VCFLACDict)
    # Iterate the comment, not .keys(): that normalizes every name to lowercase.
    assert {key for key, _value in comments} == {
        "TITLE",
        "ARTIST",
        "ALBUM",
        "ALBUMARTIST",
        "CATALOGNUMBER",
        "ENCODER",
    }
    assert audio["title"] == ["New Title"]
    assert audio["artist"] == ["New Artist"]
    assert audio["album"] == ["New Album"]
    assert audio["albumartist"] == ["Album Artist"]
    assert audio["catalognumber"] == ["CAT-1"]
    assert audio["encoder"] == ["reference"]


def _refuse_confirm(monkeypatch, asked: list[str]) -> None:
    async def confirm(text, **_kwargs):
        asked.append(text)
        return False

    monkeypatch.setattr(interaction, "confirm", confirm)


def test_rename_files_with_defaults_renames_without_asking(tmp_path, monkeypatch) -> None:
    tracks, others, source, expected = DEFAULT_LAYOUT_CASES["single-disc"]
    tags, metadata = _release(tmp_path, tracks, others)
    asked: list[str] = []
    _refuse_confirm(monkeypatch, asked)

    with interaction.assuming_defaults():
        anyio.run(
            lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=False, spectral_ids=None, source=source)
        )

    assert asked == []
    assert [name for name, _ in _tree(tmp_path)] == expected


def test_rename_files_asks_without_defaults(tmp_path, monkeypatch) -> None:
    tracks, others, source, _expected = DEFAULT_LAYOUT_CASES["single-disc"]
    tags, metadata = _release(tmp_path, tracks, others)
    asked: list[str] = []
    _refuse_confirm(monkeypatch, asked)

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=False, spectral_ids=None, source=source))

    assert len(asked) == 1
    assert "rename the files" in asked[0]


@pytest.mark.parametrize("assume", [False, True], ids=["asked", "-yyy"])
def test_tag_files_auto_tag_question(monkeypatch, assume) -> None:
    from salmon.tagger import retagger

    asked: list[str] = []
    written: list[object] = []
    _refuse_confirm(monkeypatch, asked)
    monkeypatch.setattr(retagger, "check_whether_to_tag", lambda tags, metadata: True)
    monkeypatch.setattr(retagger, "collect_album_data", lambda metadata: {})
    monkeypatch.setattr(retagger, "pair_files_with_tracks", lambda tags, metadata, **kw: [])
    monkeypatch.setattr(retagger, "_track_changes", lambda pairs: {"x": []})
    monkeypatch.setattr(retagger, "print_changes", lambda *args, **kwargs: None)
    monkeypatch.setattr(retagger, "retag_files", lambda path, album, tracks, **kwargs: written.append(tracks))

    with interaction.assuming_defaults(assume):
        anyio.run(lambda: tag_files("/unused", {"a.flac": object()}, {}, auto_rename=False))

    assert len(asked) == (0 if assume else 1)
    assert bool(written) is assume


def _one_track(root, artist, main_artists):
    """One file tagged with ``artist``, the tags and metadata of its track by ``main_artists``, and the
    tracks_by_file tag_files would return for it."""
    (root / "a.flac").write_text("a.flac")
    tags = {"a.flac": SimpleNamespace(artist=[artist], title="Song", tracknumber="1", discnumber=None)}
    track = {"artists": [(name, "main") for name in main_artists]}
    return tags, {"tracks": {"1": {"1": track}}}, {"a.flac": track}


@pytest.mark.parametrize(
    ("artist", "main_artists", "various"),
    [
        ("A, B, C, D", "ABCD", True),
        ("Earth, Wind & Fire, Kool & the Gang, X", ["Earth, Wind & Fire", "Kool & the Gang", "X"], False),
    ],
    ids=["at the threshold", "names with separators"],
)
def test_file_name_artist_counts_the_tracks_main_artists(tmp_path, monkeypatch, artist, main_artists, various) -> None:
    # The file name counted "," and "&" in ARTIST: four artists were not enough, and these three were too many.
    monkeypatch.setattr(cfg.upload, "formatting", _formatting(no_artist_in_filename_if_only_one_album_artist=False))
    tags, metadata, tracks_by_file = _one_track(tmp_path, artist, main_artists)

    anyio.run(
        lambda: rename_files(
            str(tmp_path),
            tags,
            metadata,
            auto_rename=True,
            spectral_ids=None,
            source="WEB",
            tracks_by_file=tracks_by_file,
        )
    )

    shown = cfg.upload.formatting.various_artist_word if various else artist
    assert [name for name, _ in _tree(tmp_path)] == [f"01. {shown} - Song.flac"]


def test_file_name_artist_of_a_file_not_retagged_is_its_artist_tag(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting(no_artist_in_filename_if_only_one_album_artist=False))
    tags, metadata, _ = _one_track(tmp_path, "A, B, C, D, E, F", "ABCDEF")

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="WEB"))

    assert [name for name, _ in _tree(tmp_path)] == ["01. A, B, C, D, E, F - Song.flac"]


@pytest.mark.parametrize("agrees", [True, False], ids=["retagged", "declined"])
def test_tag_files_returns_each_retagged_files_track(monkeypatch, agrees) -> None:
    async def confirm(*_args, **_kwargs):
        return agrees

    async def prompt(*_args, **_kwargs):
        # The retag question offers select when two or more tags change (#1240).
        return "y" if agrees else "n"

    monkeypatch.setattr(interaction, "confirm", confirm)
    monkeypatch.setattr(interaction, "prompt", prompt)
    monkeypatch.setattr("salmon.tagger.retagger.retag_files", lambda *_args, **_kwargs: None)
    track = _trackmeta("New", "1", "1")
    metadata = {
        "title": "Some Album",
        "edition_title": None,
        "genres": [],
        "group_year": None,
        "label": None,
        "catno": None,
        "artists": [("Some Artist", "main")],
        "upc": None,
        "comment": None,
        "tracks": {"1": {"1": track}},
    }
    tags = {"a.flac": _tagset("Old", tracknumber="1", discnumber=None)}

    tracks_by_file = anyio.run(lambda: tag_files("/unused", tags, metadata, auto_rename=False))

    assert tracks_by_file == ({"a.flac": track} if agrees else None)


def test_file_name_artist_counts_the_tracks_main_artists_in_one_folder(tmp_path, monkeypatch) -> None:
    # A multi-disc release kept in one folder is named through generate_file_name's other call
    _single_folder(monkeypatch, no_artist_in_filename_if_only_one_album_artist=False)
    tags, metadata = _release(tmp_path, _two_discs(first=1, second=1))
    for tagset in tags.values():
        tagset.artist = ["A, B, C, D"]
    track = {"artists": [(name, "main") for name in "ABCD"]}

    anyio.run(
        lambda: rename_files(
            str(tmp_path),
            tags,
            metadata,
            auto_rename=True,
            spectral_ids=None,
            source="CD",
            tracks_by_file=dict.fromkeys(tags, track),
        )
    )

    word = cfg.upload.formatting.various_artist_word
    assert [name for name, _ in _tree(tmp_path)] == [f"1.01. {word} - Title 1-1.flac", f"2.01. {word} - Title 2-1.flac"]


def test_rename_files_says_the_files_are_partly_renamed_when_the_undo_stops_too(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (1, 2)})
    link = os.link

    def link_only_a(src, dst):
        if os.path.basename(src) != "a.flac":
            raise PermissionError(13, "Permission denied", src)
        link(src, dst)

    monkeypatch.setattr(os, "link", link_only_a)

    with pytest.raises(UploadError, match="only partly renamed"):
        anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert [name for name, _ in _tree(tmp_path)] == ["01. Title 1-1.flac", "b.flac"]


def test_rename_files_puts_the_renames_back_when_the_run_is_interrupted(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (1, 2), "c.flac": (1, 3)})
    link = os.link

    def interrupted_link(src, dst):
        if os.path.basename(src) == "b.flac":
            raise KeyboardInterrupt
        link(src, dst)

    monkeypatch.setattr(os, "link", interrupted_link)

    with pytest.raises(KeyboardInterrupt):
        anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    out = capsys.readouterr().out
    assert [name for name, _ in _tree(tmp_path)] == ["a.flac", "b.flac", "c.flac"]
    assert "undone" in out


def test_rename_files_renames_nothing_onto_a_second_hard_link_to_the_track(tmp_path, monkeypatch, capsys) -> None:
    # os.rename onto another link to the same file does nothing: the file would go up under both names.
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1)})
    os.link(tmp_path / "a.flac", tmp_path / "01. Title 1-1.flac")

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert "these files would overwrite another file" in capsys.readouterr().out
    assert [name for name, _ in _tree(tmp_path)] == ["01. Title 1-1.flac", "a.flac"]


def _new_titles(changes) -> dict[str, str]:
    return {
        name: change.new for name, file_changes in changes.items() for change in file_changes if change.tag == "title"
    }


def test_numbered_names_that_put_a_pinned_file_elsewhere_are_not_an_order():
    # 1.flac's own tag says track 3: names that start with a number are no order when they move a file off its tag.
    tags = {
        "1.flac": _tagset("Old 1", tracknumber="3", discnumber=None),
        "2.flac": _tagset("Old 2", tracknumber=None, discnumber=None),
        "3.flac": _tagset("Old 3", tracknumber=None, discnumber=None),
    }
    metadata = {"tracks": {"1": {str(n): _trackmeta(f"New {n}", str(n), "1") for n in (1, 2, 3)}}}

    with pytest.raises(AmbiguousTrackOrderError, match="DISCNUMBER and TRACKNUMBER"):
        create_track_changes(tags, metadata)


def test_a_disc_numbered_on_from_the_one_before_keeps_its_pinned_files_in_place():
    # Disc 2 runs 4, 5, 6: 04.flac's tag 4 is its own track, not one off its place in the folder.
    tags = {
        "04.flac": _tagset("Old 4", tracknumber="4", discnumber=None),
        "05.flac": _tagset("Old 5", tracknumber=None, discnumber=None),
        "06.flac": _tagset("Old 6", tracknumber="6", discnumber=None),
    }
    metadata = {"tracks": {"2": {str(n): _trackmeta(f"New {n}", str(n), "2") for n in (4, 5, 6)}}}

    changes = create_track_changes(tags, metadata)

    assert _new_titles(changes) == {"04.flac": "New 4", "05.flac": "New 5", "06.flac": "New 6"}


def test_track_keys_with_letters_are_listed_in_natural_order():
    metadata = {"1": {key: {"title": key} for key in ("A1", "A10", "A2", "B1")}}

    titles = [track["title"] for track in metadata_to_track_list(metadata)]

    assert titles == ["A1", "A2", "A10", "B1"]


def test_a_metadata_tracks_key_reads_its_disc_and_track_numbers_as_before():
    # Compared with a file's (disc, track) tag numbers, so "02" and "09" must read as 2 and 9.
    assert _track_key({"disc#": "02", "track#": "09"}) == (2, 9)


def test_a_metadata_track_without_an_isrc_is_compared_without_one():
    # Hand-edited metadata can leave an optional field out altogether.
    track = _trackmeta("New", "1", "1")
    del track["isrc"]

    changes = create_track_changes(
        {"01.flac": _tagset("Old", tracknumber="1", discnumber=None)}, {"tracks": {"1": {"1": track}}}
    )

    assert Change("title", "Old", "New") in changes["01.flac"]


def test_tracks_the_metadata_lists_out_of_order_still_pair_by_their_numbers():
    # Hand-edited metadata can list a disc's tracks in any order.
    tags = {
        "01.flac": _tagset("Old 1", tracknumber="1", discnumber=None),
        "02.flac": _tagset("Old 2", tracknumber="2", discnumber=None),
    }
    metadata = {"tracks": {"1": {"2": _trackmeta("New 2", "2", "1"), "1": _trackmeta("New 1", "1", "1")}}}

    changes = create_track_changes(tags, metadata)

    assert _new_titles(changes) == {"01.flac": "New 1", "02.flac": "New 2"}


@pytest.mark.parametrize(
    ("first", "second"),
    [("1", " 2"), ("1", "2 "), ("1", "2 / 2"), ("0", "2")],
    ids=["disc with a space before", "disc with a space after", "disc with its total", "disc 0"],
)
def test_rename_files_still_files_these_discs_as_before(tmp_path, monkeypatch, first, second) -> None:
    # As master did: tag_number_or_one strips spaces as int() did, and "or 1" files a disc 0 with the first.
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (2, 1)})
    tags["a.flac"].discnumber, tags["b.flac"].discnumber = first, second

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [
        ("CD01", None),
        ("CD01/01. Title 1-1.flac", "a.flac"),
        ("CD02", None),
        ("CD02/01. Title 2-1.flac", "b.flac"),
    ]


def test_rename_files_names_a_file_with_a_superscript_track_number(tmp_path, monkeypatch) -> None:
    # isdigit() is true for a superscript "2", which int() refuses: the number is used as written.
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1)})
    tags["a.flac"].tracknumber = "1²"

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [("1². Title 1-1.flac", "a.flac")]


def test_create_track_changes_reads_a_track_number_with_spaces():
    # As int() does: " 1" is track 1, not a number that can't be read.
    tags = {
        "a.flac": _tagset("Old A", tracknumber="2", discnumber="1"),
        "b.flac": _tagset("Old B", tracknumber=" 1", discnumber="1"),
    }
    metadata = {"tracks": {"1": {"1": _trackmeta("New 1", "1", "1"), "2": _trackmeta("New 2", "2", "1")}}}

    changes = create_track_changes(tags, metadata)

    assert Change("title", "Old B", "New 1") in changes["b.flac"]
    assert Change("title", "Old A", "New 2") in changes["a.flac"]


@pytest.mark.parametrize(
    ("first", "second"), [("CD1", "CD2"), ("A", "B"), ("1", "Disc 2")], ids=["CD1 and CD2", "sides", "one of them"]
)
def test_rename_files_leaves_a_release_whose_disc_numbers_arent_numbers(tmp_path, monkeypatch, capsys, first, second):
    # Filed with the first disc, they would merge the discs; master raised ValueError (#910).
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (2, 1)})
    tags["a.flac"].discnumber, tags["b.flac"].discnumber = first, second

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [("a.flac", "a.flac"), ("b.flac", "b.flac")]
    out = capsys.readouterr().out
    assert "Set DISCNUMBER to a plain number" in out
    assert f"a.flac: {first}" in out or f"b.flac: {second}" in out


@pytest.mark.parametrize("total", [None, "1"], ids=["no disc total", "a disc total of 1"])
@pytest.mark.parametrize("disc", [None, "", "  "], ids=["no disc number", "an empty one", "only spaces"])
def test_rename_files_still_renames_one_disc_in_one_folder_without_disc_numbers(
    tmp_path, monkeypatch, disc, total
) -> None:
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (1, 2)})
    tags["a.flac"].discnumber = tags["b.flac"].discnumber = disc
    tags["a.flac"].disctotal = tags["b.flac"].disctotal = total

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [("01. Title 1-1.flac", "a.flac"), ("02. Title 1-2.flac", "b.flac")]


@pytest.mark.parametrize("disc", [None, "", "  "], ids=["no disc number", "an empty one", "only spaces"])
@pytest.mark.parametrize("without", [["a.flac"], ["a.flac", "b.flac"]], ids=["one file", "two files"])
def test_rename_files_leaves_a_multi_disc_release_with_a_file_without_a_disc_number(
    tmp_path, monkeypatch, capsys, disc, without
) -> None:
    # Filed with the first disc, they could merge the discs; master raised (#910).
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (2, 1), "c.flac": (2, 2)})
    for name in without:
        tags[name].discnumber = disc

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [("a.flac", "a.flac"), ("b.flac", "b.flac"), ("c.flac", "c.flac")]
    out = capsys.readouterr().out
    assert "Set DISCNUMBER to a plain number" in out
    assert all(f"{name}: no disc number" in out for name in without)


def test_rename_files_leaves_a_release_whose_disc_total_says_several_when_a_disc_number_is_missing(
    tmp_path, monkeypatch, capsys
) -> None:
    # Both read as disc 1, so the release looks like one disc; its DISCTOTAL says two.
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (None, 2)})
    tags["a.flac"].disctotal = tags["b.flac"].disctotal = "2"

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [("a.flac", "a.flac"), ("b.flac", "b.flac")]
    assert "b.flac: no disc number" in capsys.readouterr().out


@pytest.mark.parametrize("disc", ["1", None, "CD1"], ids=["disc 1", "no disc number", "CD1"])
def test_rename_files_still_renames_one_disc_of_several_as_before(tmp_path, monkeypatch, disc) -> None:
    # Every file has the same disc tag under a disc total over 1: one disc as far as the files tell, so renamed
    # as master did (whether to refuse the contradiction is #922's).
    monkeypatch.setattr(cfg.upload, "formatting", _formatting())
    tags, metadata = _release(tmp_path, {"a.flac": (1, 1), "b.flac": (1, 2)})
    tags["a.flac"].discnumber = tags["b.flac"].discnumber = disc
    tags["a.flac"].disctotal = tags["b.flac"].disctotal = "2"

    anyio.run(lambda: rename_files(str(tmp_path), tags, metadata, auto_rename=True, spectral_ids=None, source="CD"))

    assert _tree(tmp_path) == [("01. Title 1-1.flac", "a.flac"), ("02. Title 1-2.flac", "b.flac")]
