"""`salmon descgen` closes every BBCode tag it opens, turns away what is not a store URL, keeps a track's guest, and
gives the track lengths a store gave.

No source is contacted.
"""

import re
from copy import deepcopy

import anyio
import pytest
from asyncclick.testing import CliRunner
from helpers.conversion_descriptions import more_info
from helpers.tagger_combine import stating, stores_stating
from helpers.tagger_metadata_corrections import _scraped

import salmon.commands
import salmon.uploader.description
from salmon import cfg
from salmon.commands import build_description, descgen
from salmon.tagger.sources import METASOURCES
from salmon.tagger.sources.beatport import Scraper as BeatportScraper
from salmon.tagger.sources.discogs import Scraper as DiscogsScraper
from salmon.uploader.description import upload_footer
from salmon.uploader.description_samples import Sample, sample_description

METADATA = {
    "artists": [],
    "tracks": {
        "1": {
            "1": {"artists": [("Artist", "main")], "title": "First"},
            "2": {"artists": [("Artist", "main")], "title": "Second"},
        }
    },
    "comment": None,
    "urls": [],
}


def test_descgen_closes_the_tracklist_heading_size(monkeypatch, capsys) -> None:
    async def fake_run_metadata(url, return_source_name=False, for_merge=False):
        return METADATA, "Qobuz"

    monkeypatch.setattr(salmon.commands, "run_metadata", fake_run_metadata)
    monkeypatch.setattr(salmon.commands, "combine_metadatas", lambda *_: METADATA)
    monkeypatch.setattr(salmon.commands, "clean_metadata", lambda metadata: metadata)
    monkeypatch.setattr(cfg.upload.description, "copy_uploaded_url_to_clipboard", False)
    assert descgen.callback is not None

    anyio.run(descgen.callback, ("https://www.qobuz.com/album/x",))

    out = capsys.readouterr().out
    assert "[b][size=4]Tracklist[/size][/b]" in out
    assert len(re.findall(r"\[size=\d+\]", out)) == len(re.findall(r"\[/size\]", out))


def _run_descgen(monkeypatch, *args: str):
    async def no_scrape(url, return_source_name=False, for_merge=False):
        raise AssertionError(f"descgen scraped {url}")

    monkeypatch.setattr(salmon.commands, "run_metadata", no_scrape)

    async def run():
        return await CliRunner().invoke(descgen, list(args))

    return anyio.run(run)


def test_descgen_given_a_folder_says_it_takes_release_urls(monkeypatch, tmp_path) -> None:
    album = tmp_path / "Artist - Album (2024) [FLAC]"
    album.mkdir()

    result = _run_descgen(monkeypatch, str(album))

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    lines = result.output.strip().splitlines()
    assert len(lines) == 1
    assert f"{album} is a folder; descgen takes release URLs from " in lines[0]
    assert "`salmon up` writes the description itself" in lines[0]
    assert all(name in lines[0] for name in METASOURCES)


def test_descgen_given_an_unsupported_url_lists_the_sources(monkeypatch) -> None:
    url = "https://shop.example.com/releases/123"

    result = _run_descgen(monkeypatch, url, "https://www.qobuz.com/us-en/album/x/abc123")

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output
    lines = result.output.strip().splitlines()
    assert len(lines) == 1
    assert "Argument 1 (shop.example.com) is not a release URL descgen supports" in lines[0]
    assert all(name in lines[0] for name in METASOURCES)


@pytest.mark.parametrize(
    "url",
    [
        "https://tracker.example/12345678901234567890abcdef/announce",
        "https://tracker.example/torrents.php?action=download&id=1&authkey=SECRETKEY&torrent_pass=SECRETPASS",
        "not a url, but SECRETKEY",
    ],
)
def test_descgen_never_echoes_a_refused_url(monkeypatch, url: str) -> None:
    result = _run_descgen(monkeypatch, "https://www.qobuz.com/us-en/album/x/abc123", url)

    assert result.exit_code == 1
    assert "Argument 2 (" in result.output
    assert "SECRET" not in result.output
    assert "announce" not in result.output
    assert "12345678901234567890abcdef" not in result.output


MURPHY = ("Sullivan Murphy", "main")
SIMPSON = ("Dierdre Simpson", "guest")
OTHER = ("Other Artist", "main")


def _release(*discs: list[tuple[list[tuple[str, str]], str]], rls_type: str = "Album") -> dict:
    """A store's release: each disc a list of a track's (credits, title)."""
    tracks = {
        str(dnum): {
            str(tnum): {"artists": list(credits), "title": title} for tnum, (credits, title) in enumerate(disc, 1)
        }
        for dnum, disc in enumerate(discs, 1)
    }
    return {
        "rls_type": rls_type,
        "tracks": tracks,
        "comment": None,
        "urls": [],
    }


def _description(monkeypatch, metadata: dict, guests_in_track_title: bool) -> str:
    async def fake_run_metadata(url, return_source_name=False, for_merge=False):
        return metadata, "Qobuz"

    monkeypatch.setattr(cfg.upload.formatting, "guests_in_track_title", guests_in_track_title)
    monkeypatch.setattr(salmon.commands, "run_metadata", fake_run_metadata)
    monkeypatch.setattr(salmon.commands, "combine_metadatas", lambda *_: metadata)
    monkeypatch.setattr(salmon.commands, "clean_metadata", lambda metadata: metadata)
    return anyio.run(build_description, ["https://www.qobuz.com/album/x"])


HEADING = "[b][size=4]Tracklist[/size][/b]\n"


def test_the_template_gets_the_release_and_each_tracks_credits(monkeypatch) -> None:
    # As in salmon up, so a user's template reads release.* and track.credits in descgen too.
    given = []
    monkeypatch.setattr(salmon.uploader.description, "render", lambda _template, context: given.append(context) or "")
    release = _release([([MURPHY, SIMPSON], "Song 1")], rls_type="EP")

    _description(monkeypatch, release, guests_in_track_title=False)

    (context,) = given
    assert context.release.release_type == "EP"
    assert [(credit.name, credit.role) for credit in context.tracks[0].credits] == [MURPHY, SIMPSON]


def test_as_before_descgen_does_not_wrap_artists_in_tags(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.description, "artist_tags_in_tracklist", True)
    release = _release([([MURPHY, SIMPSON], "Song 1")], rls_type="Compilation")

    description = _description(monkeypatch, release, guests_in_track_title=False)

    assert "[artist]" not in description


def test_as_before_guest_goes_in_the_title_on_a_line_that_names_the_artist(monkeypatch) -> None:
    # The artist string leaves the guest to the title, and only a retag put it there, so the guest was lost.
    release = _release([([MURPHY], "Song 1"), ([OTHER, SIMPSON], "Song 2")])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description == (
        f"{HEADING}[b]01.[/b] Sullivan Murphy - Song 1\n[b]02.[/b] Other Artist - Song 2 (feat. Dierdre Simpson)\n"
    )


@pytest.mark.parametrize("guests_in_track_title", [True, False], ids=["setting on", "setting off"])
def test_guest_of_the_album_artist_goes_after_the_title(monkeypatch, guests_in_track_title: bool) -> None:
    # #971 item 6: only the album's artist goes, as on every other line; the guest stays on the line.
    release = _release([([MURPHY], "Song 1"), ([MURPHY, SIMPSON], "Song 2")])

    description = _description(monkeypatch, release, guests_in_track_title=guests_in_track_title)

    assert description == f"{HEADING}[b]01.[/b] Song 1\n[b]02.[/b] Song 2 (feat. Dierdre Simpson)\n"


def test_guest_goes_in_the_title_on_each_disc(monkeypatch) -> None:
    release = _release([([MURPHY], "Song 1")], [([MURPHY, SIMPSON], "Song 2")])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description == (f"{HEADING}[b]01-01.[/b] Song 1\n[b]02-01.[/b] Song 2 (feat. Dierdre Simpson)\n")


def test_guest_in_the_title_comes_before_a_remix_as_a_retag_puts_it(monkeypatch) -> None:
    release = _release([([MURPHY], "Song 1"), ([MURPHY, SIMPSON], "Song 2 (Remi Xer Remix)")])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert "[b]02.[/b] Sullivan Murphy - Song 2 (feat. Dierdre Simpson) (Remi Xer Remix)\n" in description


@pytest.mark.parametrize(
    ("discs", "expected"),
    [
        (
            [[([MURPHY], "Song 1"), ([OTHER, SIMPSON], "Song 2")]],
            "[b]01.[/b] Sullivan Murphy - Song 1\n[b]02.[/b] Other Artist (feat. Dierdre Simpson) - Song 2\n",
        ),
        (
            [[([MURPHY], "Song 1")], [([OTHER, SIMPSON], "Song 2")]],
            "[b]01-01.[/b] Sullivan Murphy - Song 1\n[b]02-01.[/b] Other Artist (feat. Dierdre Simpson) - Song 2\n",
        ),
    ],
    ids=["one disc", "two discs"],
)
def test_as_before_with_the_setting_off_the_guest_follows_the_artist(monkeypatch, discs, expected: str) -> None:
    description = _description(monkeypatch, _release(*discs), guests_in_track_title=False)

    assert description == f"{HEADING}{expected}"


def test_as_before_with_the_setting_on_a_track_with_no_guest_is_unchanged(monkeypatch) -> None:
    other = ("Other Artist", "main")
    release = _release([([MURPHY], "Song 1"), ([MURPHY], "Song 2"), ([other], "Song 3")])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description.removeprefix(HEADING).splitlines() == [
        "[b]01.[/b] Sullivan Murphy - Song 1",
        "[b]02.[/b] Sullivan Murphy - Song 2",
        "[b]03.[/b] Other Artist - Song 3",
    ]


def test_as_before_with_the_setting_on_a_track_by_the_album_alone_names_no_artist(monkeypatch) -> None:
    release = _release([([MURPHY], "Song 1"), ([MURPHY], "Song 2")])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description == f"{HEADING}[b]01.[/b] Song 1\n[b]02.[/b] Song 2\n"


@pytest.mark.parametrize(
    "title", ["Song 2 (feat. Dierdre Simpson)", "Song 2 (Feat. Dierdre Simpson)", "Song 2 [ft. Dierdre Simpson]"]
)
def test_a_title_already_crediting_the_guest_gains_no_second_credit(monkeypatch, title: str) -> None:
    # Qobuz keeps the credit in its titles and reads the guest from it too.
    release = _release([([MURPHY], "Song 1"), ([MURPHY, SIMPSON], title)])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description == f"{HEADING}[b]01.[/b] Song 1\n[b]02.[/b] {title}\n"


def test_guest_named_in_a_with_bracket_gains_no_second_credit(monkeypatch) -> None:
    # Was "Sullivan Murphy - Song 1 (with Dierdre Simpson) (feat. Dierdre Simpson)"
    release = _release([([MURPHY, SIMPSON], "Song 1 (with Dierdre Simpson)")])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description == f"{HEADING}[b]01.[/b] Song 1 (with Dierdre Simpson)\n"


def test_a_with_bracket_naming_someone_else_gains_the_guest(monkeypatch) -> None:
    release = _release([([MURPHY, SIMPSON], "Song 1 (with Strings)")])

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description == f"{HEADING}[b]01.[/b] Song 1 (with Strings) (feat. Dierdre Simpson)\n"


def _timed(*lengths: int | None, **release) -> dict:
    """A one-artist album with one track per length; a length of None leaves the key out."""
    metadata = _release([([MURPHY], f"Song {n}") for n in range(1, len(lengths) + 1)], **release)
    for track, length in zip(metadata["tracks"]["1"].values(), lengths, strict=True):
        if length is not None:
            track["duration"] = length
    return metadata


def test_no_blank_line_follows_the_heading(monkeypatch) -> None:
    description = _description(monkeypatch, _timed(None, None), guests_in_track_title=False)

    assert description.startswith("[b][size=4]Tracklist[/size][/b]\n[b]01.[/b] ")


def test_every_track_with_a_length_shows_it_and_the_total(monkeypatch) -> None:
    description = _description(monkeypatch, _timed(200, 65), guests_in_track_title=False)

    assert description == (
        f"{HEADING}[b]01.[/b] Song 1 [i](3:20)[/i]\n[b]02.[/b] Song 2 [i](1:05)[/i]\n\n[b]Total length: [/b]4:25\n"
    )


def test_a_single_track_shows_its_length_and_no_total(monkeypatch) -> None:
    description = _description(monkeypatch, _timed(200), guests_in_track_title=False)

    assert description == f"{HEADING}[b]01.[/b] Song 1 [i](3:20)[/i]\n"


@pytest.mark.parametrize("extra", [{}, {"duration": None}, {"duration": 0}], ids=["no key", "None", "a store's 0"])
def test_a_track_without_a_length_shows_none_and_there_is_no_total(monkeypatch, extra: dict) -> None:
    # A total of some of the tracks would be wrong.
    release = _timed(200, None)
    release["tracks"]["1"]["2"].update(extra)

    description = _description(monkeypatch, release, guests_in_track_title=False)

    assert description == f"{HEADING}[b]01.[/b] Song 1 [i](3:20)[/i]\n[b]02.[/b] Song 2\n"


def test_the_length_follows_a_guest_put_in_the_title(monkeypatch) -> None:
    release = _release([([MURPHY], "Song 1"), ([MURPHY, SIMPSON], "Song 2")])
    release["tracks"]["1"]["2"]["duration"] = 65

    description = _description(monkeypatch, release, guests_in_track_title=True)

    assert description == (f"{HEADING}[b]01.[/b] Song 1\n[b]02.[/b] Song 2 (feat. Dierdre Simpson) [i](1:05)[/i]\n")


def test_the_total_counts_every_disc(monkeypatch) -> None:
    release = _release([([MURPHY], "Song 1")], [([MURPHY], "Song 2")])
    release["tracks"]["1"]["1"]["duration"] = 200
    release["tracks"]["2"]["1"]["duration"] = 65

    description = _description(monkeypatch, release, guests_in_track_title=False)

    assert description == (
        f"{HEADING}[b]01-01.[/b] Song 1 [i](3:20)[/i]\n[b]02-01.[/b] Song 2 [i](1:05)[/i]\n"
        "\n[b]Total length: [/b]4:25\n"
    )


def test_the_comment_and_links_come_after_the_total(monkeypatch) -> None:
    url = "https://www.discogs.com/release/1"
    release = {**_timed(200, 65), "comment": "A note", "urls": [url]}

    description = _description(monkeypatch, release, guests_in_track_title=False)

    assert description == (
        f"{HEADING}[b]01.[/b] Song 1 [i](3:20)[/i]\n[b]02.[/b] Song 2 [i](1:05)[/i]\n"
        f"\n[b]Total length: [/b]4:25\n\nA note\n\n[b]More info:[/b] {more_info([url])}"
    )


def _through_descgen(monkeypatch, tracks: dict, source: str) -> str:
    """The description of a store's parsed tracks, through the real merge and clean."""
    release = {**_scraped([("Sullivan Murphy", "main")]), "tracks": tracks}

    async def fake_run_metadata(url, return_source_name=False, for_merge=False):
        return release, source

    monkeypatch.setattr(salmon.commands, "run_metadata", fake_run_metadata)
    return anyio.run(build_description, ["https://www.qobuz.com/album/x"])


def _discogs_tracks(*durations: str) -> dict:
    soup = {
        "artists": [{"name": "Sullivan Murphy"}],
        "tracklist": [
            {"type_": "track", "position": str(n), "title": f"Song {n}", "duration": duration}
            for n, duration in enumerate(durations, 1)
        ],
    }
    return anyio.run(DiscogsScraper().parse_tracks, soup)


def _lines_and_total(description: str) -> list[str]:
    return description.split("[b]More info:[/b]")[0].splitlines()


def test_discogs_lengths_show_in_minutes_past_an_hour(monkeypatch) -> None:
    description = _through_descgen(monkeypatch, _discogs_tracks("3:20", "1:02:03"), "Discogs")

    assert _lines_and_total(description) == [
        "[b][size=4]Tracklist[/size][/b]",
        "[b]01.[/b] Song 1 [i](3:20)[/i]",
        "[b]02.[/b] Song 2 [i](62:03)[/i]",
        "",
        "[b]Total length: [/b]65:23",
        "",
    ]


def test_a_discogs_release_with_a_blank_length_has_no_total(monkeypatch) -> None:
    description = _through_descgen(monkeypatch, _discogs_tracks("3:20", ""), "Discogs")

    assert _lines_and_total(description) == [
        "[b][size=4]Tracklist[/size][/b]",
        "[b]01.[/b] Song 1 [i](3:20)[/i]",
        "[b]02.[/b] Song 2",
        "",
    ]


def test_beatport_lengths_show_from_milliseconds(monkeypatch) -> None:
    soup = {
        "tracks": [
            {
                "id": n,
                "name": f"Song {n}",
                "mix_name": "Original Mix",
                "artists": [{"name": "Sullivan Murphy"}],
                "remixers": [],
                "is_available_for_streaming": True,
                "isrc": None,
                "length_ms": length_ms,
            }
            for n, length_ms in enumerate([245_900, 60_000], 1)
        ]
    }
    tracks = anyio.run(BeatportScraper().parse_tracks, soup)

    description = _through_descgen(monkeypatch, tracks, "Beatport")

    assert _lines_and_total(description) == [
        "[b][size=4]Tracklist[/size][/b]",
        "[b]01.[/b] Song 1 [i](4:05)[/i]",
        "[b]02.[/b] Song 2 [i](1:00)[/i]",
        "",
        "[b]Total length: [/b]5:05",
        "",
    ]


def test_as_before_a_store_with_no_lengths_shows_none_and_no_total(monkeypatch) -> None:
    description = _description(monkeypatch, _timed(None, None), guests_in_track_title=False)

    assert "[i](" not in description
    assert "Total length" not in description


def test_as_before_the_comment_and_links_close_the_description(monkeypatch) -> None:
    url = "https://www.discogs.com/release/1"
    release = {**_timed(None), "comment": "A note", "urls": [url]}

    description = _description(monkeypatch, release, guests_in_track_title=False)

    assert description.endswith(f"[b]01.[/b] Song 1\n\nA note\n\n[b]More info:[/b] {more_info([url])}")


DEEZER_URL = "https://www.deezer.com/album/123"
QOBUZ_URL = "https://www.qobuz.com/us-en/album/album/abc123"


def _from_stores(monkeypatch, deezer: list[tuple[str, str]], qobuz: list[tuple[str, str]], guessed=()) -> list[str]:
    """Deezer and Qobuz answering with one track each (and a second, by Alice alone), Qobuz stating its credits and
    Deezer assuming its: run_metadata, the merge and the clean are the real ones."""
    scraped = {
        "Deezer": {**_scraped(deezer, [("Alice", "main")]), "url": DEEZER_URL, "urls": [DEEZER_URL]},
        "Qobuz": stating(_scraped(qobuz, [("Alice", "main")]), *guessed),
    }
    for name, release in scraped.items():

        async def scrape_release(self, url, rls_id=None, release=release):
            return deepcopy(release)

        monkeypatch.setattr(METASOURCES[name].Scraper, "scrape_release", scrape_release)
    stores_stating(monkeypatch, stating=("Qobuz",), assuming=("Deezer",))
    return [DEEZER_URL, QOBUZ_URL]


def test_descgen_weighs_a_store_s_stated_credit_as_salmon_up_does(monkeypatch) -> None:
    urls = _from_stores(monkeypatch, [("Alice", "main"), ("Bob", "guest")], [("Alice", "main"), ("Bob", "main")])

    description = anyio.run(build_description, urls)

    # Bob is a main artist of the album, and the first track, by its main artists alone, is listed without them.
    assert "[b]01.[/b] Song 1\n[b]02.[/b] Alice - Song 2\n" in description


def test_as_before_descgen_weighs_a_stating_store_s_guess_as_a_guess(monkeypatch) -> None:
    urls = _from_stores(
        monkeypatch, [("Alice", "main"), ("Bob", "guest")], [("Alice", "main"), ("Bob", "main")], [("Bob", "main")]
    )

    description = anyio.run(build_description, urls)

    # Bob stays a guest, however the line is laid out.
    first = description.splitlines()[1]
    assert "Song 1" in first
    assert "(feat. Bob)" in first


MUSICBRAINZ_URL = "https://musicbrainz.org/release/00000000-0000-0000-0000-000000000000"


def test_descgen_keeps_two_stores_parts_of_a_name_apart(monkeypatch) -> None:
    """#1188: Deezer states Bob and MusicBrainz guesses Alice and a guest "Alice & Bob": no one store claims both
    parts, so Alice and Bob stay two mains beside the guest, and descgen's own pass over the cleaned credits does not
    join them again. Deezer is the base, so Bob leads."""
    scraped = {
        DEEZER_URL: (_scraped([("Bob", "main")], [("Carol", "main")]), "Deezer"),
        MUSICBRAINZ_URL: (_scraped([("Alice", "main"), ("Alice & Bob", "guest")], [("Carol", "main")]), "MusicBrainz"),
    }

    async def fake_run_metadata(url, return_source_name=False, for_merge=False):
        return deepcopy(scraped[url])

    monkeypatch.setattr(salmon.commands, "run_metadata", fake_run_metadata)
    monkeypatch.setattr(cfg.upload.formatting, "guests_in_track_title", False)
    stores_stating(monkeypatch, stating=("Deezer",), assuming=("MusicBrainz",))

    description = anyio.run(build_description, list(scraped))

    assert "[b]01.[/b] Bob & Alice (feat. Alice & Bob) - Song 1\n" in description


# --- descgen --sample (#1287): the user's templates written from salmon's sample releases, with no URL and no request


def _users_template(monkeypatch, folder, sample: Sample, text: str) -> None:
    """Make folder the user's templates folder, with the template the sample is written by."""
    name = "group_description.bbcode.j2" if sample == "group" else "torrent_description.bbcode.j2"
    (folder / name).write_text(text)
    monkeypatch.setattr(cfg.upload.description, "templates_dir", str(folder))


def test_descgen_sample_prints_the_users_template_and_scrapes_nothing(monkeypatch, tmp_path) -> None:
    _users_template(monkeypatch, tmp_path, "torrent", "{{ release.title }}")
    monkeypatch.setattr(cfg.upload.description, "copy_uploaded_url_to_clipboard", False)

    result = _run_descgen(monkeypatch, "--sample", "torrent")

    assert result.exit_code == 0, result.output
    assert result.output.endswith(f"\nDescription:\n\nSample Album{upload_footer()}\n")


@pytest.mark.parametrize(
    ("sample", "template", "written"),
    [
        (
            "group",
            "{{ release.title }} {{ total_seconds|clock }} {{ remixed_by|join }}",
            "Sample Album 24:23 Remy Mixer",
        ),
        ("torrent", "{{ encode.bit_depth }} {{ spectrals|length }} {{ conversion.kind }}", "16 5 downconversion"),
        ("encode", "{{ release.format }} {{ encode.bit_depth }} {{ conversion.bitrate }}", "MP3 None V0"),
        (
            "hybrid",
            "{{ hybrid }} {{ highest }} {{ encode }} {{ conversion }}",
            "True (24, 96000) None None",
        ),
        ("dsd", "{{ release.format }} {{ encode.dsd }} {{ encode.bit_depth }} {{ conversion }}", "DSD DSD64 1 None"),
    ],
)
def test_each_sample_is_written_by_the_users_template(
    monkeypatch, tmp_path, sample: Sample, template: str, written: str
) -> None:
    _users_template(monkeypatch, tmp_path, sample, template)

    description = sample_description(sample)

    # A torrent description ends with salmon's line, whatever the template wrote.
    assert description == written + ("" if sample == "group" else upload_footer())


def test_descgen_sample_takes_no_url(monkeypatch) -> None:
    result = _run_descgen(monkeypatch, "--sample", "group", "https://www.qobuz.com/us-en/album/x/abc123")

    assert result.exit_code == 1
    assert "--sample takes no URLs" in result.output
    assert "Description:" not in result.output


@pytest.mark.parametrize(
    ("sample", "parts"),
    [
        (
            "group",
            [
                "[b]01-01.[/b] Opening",
                "01-03.[/b] Sample Artist, Other Artist - Duet",
                "All tracks remixed by",
                "[b]Total length: [/b]24:23",
                "The release's comment",
                "Tidal[/url]",
            ],
        ),
        (
            "torrent",
            [
                "[hide=Spectrals]",
                "[hide=Zoomed]",
                "01-03 Duet _Live_.flac Full",
                "[img]https://i.ibb.co/hPnL0dT/cdq.png[/img] [b]16 bit [color=#2E86C1]44.1[/color] kHz[/b]",
                "Released on [b]2024-05-17[/b]",
                "[u]Lossy Notes:[/u]",
                "Qobuz[/url][/pad]",
                "sox ",
            ],
        ),
        ("encode", ["Encode Specifics: 44.1 kHz", "01-01 Opening [i](4:05)[/i] [256.0kbps]", "lame "]),
        (
            "hybrid",
            [
                "[hide=Spectrals]",
                "01-01 Opening [i](4:05)[/i] [900.0kbps] [16 bit / 44.1 kHz]",
                "01-03 Duet [Live] [i](4:47)[/i] [1500.0kbps] [24 bit / 48.0 kHz]",
                "02-01 Suite No. 1 - I. Allegro [i](7:01)[/i] [2900.0kbps] [24 bit / 96.0 kHz]",
                "[b]Source:[/b] [pad=0|3]",
            ],
        ),
        (
            "dsd",
            [
                "[hide=Spectrals]",
                "01-03 Duet _Live_.dsf Full",
                "[img]https://i.ibb.co/4R16Ktwx/hires.png[/img] [b]DSD64 [color=#2E86C1]2.8224[/color] MHz[/b]",
            ],
        ),
    ],
)
def test_each_sample_writes_every_part_of_salmons_template(monkeypatch, sample: Sample, parts: list[str]) -> None:
    for option in ("bitrates_in_t_desc", "include_tracklist_in_t_desc", "lma_comment_in_t_desc"):
        monkeypatch.setattr(cfg.upload.description, option, True)

    description = sample_description(sample)

    assert [part for part in parts if part not in description] == []
    # Every tag it opens is closed; [img=URL] closes itself.
    for tag in ("b", "i", "u", "url", "hide", "pad", "code", "size", "color"):
        assert len(re.findall(rf"\[{tag}[\]=]", description)) == description.count(f"[/{tag}]"), tag
    assert description.count("[img]") == description.count("[/img]")
