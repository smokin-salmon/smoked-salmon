"""salmon cross-upload with the same tracker twice (#1221, ADR 0009): a FLAC torrent's missing conversions, uploaded
into its own group and edition, and nothing else.

One local fake tracker plays both SOURCE and TARGET; the image hosts and seedbox are in-process fakes. The release is
tests/fixtures/cross_upload's made-up OPS WEB FLAC, torrent 600012 in group 500002, filed as 2023 / SAMPLE GARDEN /
000000000002.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from helpers.album_files import hybrid_mp3s
from helpers.cross_upload import (
    FOLDER,
    SESSIONS,
    TORRENT_ID,
    FakeTracker,
    Run,
    _album,
    _converted,
    _cross_upload,
    _ops_answer,
    _snapshot,
    _transcode,
)
from helpers.uploader_fakes import stub_uploader
from helpers.user_scripts import Script, configure
from torf import Torrent

from salmon import cfg
from salmon.converter import transcoding as tc
from salmon.cross_upload import Release
from salmon.errors import UploadError
from salmon.same_tracker_conversions import most_requests
from salmon.trackers import base
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi

GROUP_ID = 500002
# The fields of a torrent in a torrentgroup answer that decide its edition and format.
_LISTED = (
    "id",
    "media",
    "format",
    "encoding",
    "remasterYear",
    "remasterTitle",
    "remasterRecordLabel",
    "remasterCatalogueNumber",
)
# The question before anything is uploaded.
CONFIRM = "Upload these conversions to OPS?"


@pytest.fixture
def dirs(monkeypatch, tmp_path) -> SimpleNamespace:
    """A download_directory, a dot_torrents_dir and a library, configured."""
    paths = SimpleNamespace(
        downloads=tmp_path / "downloads", torrents=tmp_path / "torrents", library=tmp_path / "library"
    )
    for folder in vars(paths).values():
        folder.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(paths.downloads))
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [str(paths.library)])
    return paths


@pytest.fixture(autouse=True)
def settings(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload, "yes_all", False)
    monkeypatch.setattr(cfg.upload, "upload_to_seedbox", True)
    monkeypatch.setattr(cfg.upload, "torrent_name_normalization", "")
    monkeypatch.setattr(cfg.upload.description, "copy_uploaded_url_to_clipboard", False)
    monkeypatch.setattr(base, "_LOST_UPLOAD_FIRST_WAIT", 0)
    monkeypatch.setattr(base, "_LOST_UPLOAD_SECOND_WAIT", 0)


def _in_edition(torrent_id: int, format_: str, encoding: str, **changes: Any) -> dict[str, Any]:
    """A torrent of the group, filed under the source's edition unless changes say otherwise."""
    return {
        "id": torrent_id,
        "media": "WEB",
        "format": format_,
        "encoding": encoding,
        "remasterYear": 2023,
        "remasterTitle": "",
        "remasterRecordLabel": "SAMPLE GARDEN",
        "remasterCatalogueNumber": "000000000002",
        **changes,
    }


V0_UP = _in_edition(600021, "MP3", "V0 (VBR)")
MP3_320_UP = _in_edition(600020, "MP3", "320")


def _put(tracker: FakeTracker, album: Path, torrent_id: int, held: tuple[dict[str, Any], ...], change=None) -> None:
    """The tracker has torrent_id, the source torrent of album, in a group of its own holding it and `held`."""
    answer = _ops_answer(album, torrent_id)
    if change is not None:
        change(answer)
    tracker.torrents[torrent_id] = answer
    source = {key: answer["torrent"].get(key) for key in _LISTED}
    tracker.groups[answer["group"]["id"]] = {"group": answer["group"], "torrents": [source, *held]}


def _holding(album: Path, *held: dict[str, Any], change=None):
    """prepare: the tracker has the source torrent of album, in a group holding it and `held`."""

    def prepare(tracker: FakeTracker, _same: FakeTracker) -> None:
        _put(tracker, album, TORRENT_ID, held, change)

    return prepare


def _same_tracker(monkeypatch, dirs, args: list[str], *, prepare, input: str = "\n", transcode=_transcode) -> Run:
    return _cross_upload(
        monkeypatch, dirs, args, input=input, source="OPS", target="OPS", prepare=prepare, transcode=transcode
    )


def _formats(run: Run) -> list[tuple[str, str]]:
    return [(post.fields["format"][0], post.fields["bitrate"][0]) for post in run.target.posts()]


_READS = {
    "GET ajax.php?action=index": 1,
    "GET ajax.php?action=torrent": 1,
    "GET ajax.php?action=torrentgroup": 1,
}
# Read only when something is to be uploaded: the .torrent, whose pieces the files are checked against, and OPS's
# group page, for whether it approved the torrent as lossy (with a session cookie).
_TO_UPLOAD = {"GET ajax.php?action=download": 1, "GET torrents.php": 1}


@pytest.mark.parametrize(
    ("held", "steps", "uploaded"),
    [
        ((), {**_READS, **_TO_UPLOAD, "POST ajax.php?action=upload": 2}, ["320", "V0"]),
        ((MP3_320_UP,), {**_READS, **_TO_UPLOAD, "POST ajax.php?action=upload": 1}, ["V0"]),
        ((MP3_320_UP, V0_UP), _READS, []),
        # Up under another catalogue number: another pressing than the source's, so not this edition's.
        (
            ({**MP3_320_UP, "remasterCatalogueNumber": "OTHER-1"},),
            {**_READS, **_TO_UPLOAD, "POST ajax.php?action=upload": 2},
            ["320", "V0"],
        ),
    ],
    ids=["both-missing", "320-up", "both-up", "320-up-in-another-edition"],
)
def test_one_torrent_id_sends_its_reads_then_one_upload_per_missing_format(
    monkeypatch, dirs, held: tuple[dict[str, Any], ...], steps: dict[str, int], uploaded: list[str]
) -> None:
    album = _album(dirs.downloads / FOLDER)
    run = _same_tracker(monkeypatch, dirs, [str(TORRENT_ID), "--conversions", "V0,320"], prepare=_holding(album, *held))

    assert run.result.exit_code == 0, run.output
    assert run.target.steps() == steps
    # The source's own format never goes up again: only its missing conversions.
    encodings = {"320": "320", "V0": "V0 (VBR)"}
    assert _formats(run) == [("MP3", encodings[bitrate]) for bitrate in uploaded]
    source_url = f"{run.target.url}/torrents.php?torrentid={TORRENT_ID}"
    for post in run.target.posts():
        # Into the source's group, under its edition word for word.
        assert post.fields["groupid"] == [str(GROUP_ID)]
        assert (
            post.fields["remaster_year"],
            post.fields["remaster_record_label"],
            post.fields["remaster_catalogue_number"],
        ) == (["2023"], ["SAMPLE GARDEN"], ["000000000002"])
        # No edition title, as up sends one: the field is left out.
        assert "remaster_title" not in post.fields
        # Citing the source FLAC on the same tracker, and no cross-upload header.
        assert post.fields["release_desc"][0].startswith(f"[b]Source:[/b] {source_url}\n")
        assert "Cross-uploaded" not in post.fields["release_desc"][0]
    # Each conversion is seeded from its own folder; the album already seeds the source torrent.
    assert run.seeded == [("/seed", f"{FOLDER} [{bitrate}]") for bitrate in uploaded]
    assert sorted(path.name for path in dirs.downloads.iterdir()) == [
        FOLDER,
        *(f"{FOLDER} [{bitrate}]" for bitrate in uploaded),
    ]
    if uploaded:
        # Two GETs for an upload whose answer is lost, then the run stops.
        assert f"at most 2 GET and {len(uploaded)} POST to OPS" in run.output
        assert CONFIRM in run.output
    else:
        # Nothing to upload: no question, and no failure.
        assert "OPS already has MP3 320 and MP3 V0 in this edition: nothing to upload." in run.output
        assert CONFIRM not in run.output
    if held and len(uploaded) == 1:
        assert "already up: MP3 320 (torrentid=600020)" in run.output


def test_a_complete_release_and_a_missing_one_go_in_one_run(monkeypatch, dirs) -> None:
    complete = _album(dirs.downloads / FOLDER)
    missing = _album(dirs.downloads / "sample3000 - SAMPLE VOL. II (2024) [WEB FLAC]")

    def in_group(group_id: int):
        def change(answer: dict[str, Any]) -> None:
            answer["group"] = {**answer["group"], "id": group_id}

        return change

    def prepare(tracker: FakeTracker, _same: FakeTracker) -> None:
        _put(tracker, complete, TORRENT_ID, (MP3_320_UP,))
        _put(tracker, missing, TORRENT_ID + 1, (), in_group(500003))

    # The fixture's group page has no row for the second torrent: its lossy question is answered no, by default.
    run = _same_tracker(
        monkeypatch, dirs, [str(TORRENT_ID), str(TORRENT_ID + 1), "--transcode", "320"], prepare=prepare, input="\n\n"
    )

    assert run.result.exit_code == 0, run.output
    assert "OPS already has MP3 320 in this edition: nothing to upload." in run.output
    assert run.output.count(CONFIRM) == 1
    plan = run.output[run.output.index("The plan") :]
    assert f"torrentid={TORRENT_ID + 1}" in plan
    assert f"torrentid={TORRENT_ID}\n" not in plan
    assert [post.fields["groupid"] for post in run.target.posts()] == [["500003"]]


HI_RES = "sample3000 - SAMPLE VOL. I (RMX) (2023) [WEB FLAC 24]"


def _failing_for(folder: str | None):
    """transcode_folder, but lame fails on the album named folder."""

    async def transcode(path: str, bitrate: str, *args: Any, **kwargs: Any) -> str:
        if Path(path).name == folder:
            raise UploadError("lame failed")
        return await _transcode(path, bitrate, *args, **kwargs)

    return transcode


@pytest.mark.parametrize(
    ("second_catno", "failing", "made_from"),
    [
        # One edition: the first given makes it, and the second's is not uploaded.
        (None, None, [TORRENT_ID]),
        # The first's could not be made: the second's goes instead.
        (None, FOLDER, [TORRENT_ID + 1]),
        # One edition written two ways: the held check counts them as one (filed_edition), and so does the run.
        ("0000-0000-0002", None, [TORRENT_ID]),
        # Another catalogue number, another edition: each gets its own.
        ("SG-2", None, [TORRENT_ID, TORRENT_ID + 1]),
    ],
    ids=["one-edition", "first-fails", "one-edition-written-two-ways", "editions-apart"],
)
def test_two_flacs_of_one_edition_upload_a_conversion_they_both_miss_once(
    monkeypatch, dirs, second_catno: str | None, failing: str | None, made_from: list[int]
) -> None:
    sixteen = _album(dirs.downloads / FOLDER)
    hi_res = _album(dirs.downloads / HI_RES, 96000, bits=24)

    def prepare(tracker: FakeTracker, _same: FakeTracker) -> None:
        _put(tracker, sixteen, TORRENT_ID, ())
        _put(tracker, hi_res, TORRENT_ID + 1, ())
        second = tracker.torrents[TORRENT_ID + 1]["torrent"]
        second["encoding"] = "24bit Lossless"
        if second_catno is not None:
            second["remasterCatalogueNumber"] = second_catno
        # One group holding both FLACs: each reads it before anything is uploaded.
        listed = [{key: tracker.torrents[id_]["torrent"].get(key) for key in _LISTED} for id_ in tracker.torrents]
        tracker.groups[GROUP_ID]["torrents"] = listed

    run = _same_tracker(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), str(TORRENT_ID + 1), "-yyy", "--transcode", "320"],
        prepare=prepare,
        transcode=_failing_for(failing),
    )

    assert run.result.exit_code == 0, run.output
    sources = [post.fields["release_desc"][0].split("torrentid=")[1].split("\n")[0] for post in run.target.posts()]
    assert sources == [str(torrent_id) for torrent_id in made_from]
    if len(made_from) == 1:
        assert f"MP3 320: torrent {TORRENT_ID}'s goes up first in this run, this one's only if that fails" in run.output
    if made_from == [TORRENT_ID]:
        assert f"Not uploading MP3 320 of torrent {TORRENT_ID + 1}: torrent {TORRENT_ID}'s went up." in run.output


def test_a_24bit_flac_with_all_leaves_out_its_downconversion_already_up(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER, 96000, bits=24)

    def hi_res(answer: dict[str, Any]) -> None:
        answer["torrent"]["encoding"] = "24bit Lossless"

    flac_16bit_up = _in_edition(600020, "FLAC", "Lossless")
    run = _same_tracker(
        monkeypatch, dirs, [str(TORRENT_ID), "--all"], prepare=_holding(album, flac_16bit_up, change=hi_res)
    )

    assert run.result.exit_code == 0, run.output
    assert _formats(run) == [("MP3", "320"), ("MP3", "V0 (VBR)")]
    assert "already up: 16bit 48.0 kHz (torrentid=600020)" in run.output


def test_an_original_release_goes_up_as_the_groups_edition_with_a_note(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER)

    def original(answer: dict[str, Any]) -> None:
        answer["group"] = {**answer["group"], "recordLabel": "SAMPLE GARDEN", "catalogueNumber": "SG-1"}
        answer["torrent"].update(
            remastered=False, remasterYear=0, remasterTitle="", remasterRecordLabel="", remasterCatalogueNumber=""
        )

    run = _same_tracker(
        monkeypatch, dirs, [str(TORRENT_ID), "--transcode", "V0"], prepare=_holding(album, change=original)
    )

    assert run.result.exit_code == 0, run.output
    (post,) = run.target.posts()
    assert (post.fields["remaster_year"], post.fields["remaster_record_label"]) == (["2018"], ["SAMPLE GARDEN"])
    assert post.fields["remaster_catalogue_number"] == ["SG-1"]
    assert "filed as an original release on OPS: the conversions go up as edition 2018 / SAMPLE GARDEN / SG-1" in (
        run.output
    )


def test_an_edition_with_the_groups_year_and_no_label_goes_up_as_the_tracker_words_it(monkeypatch, dirs) -> None:
    # OPS sends no remastered flag. Its torrent with the group's year and no title still has an edition of its own:
    # not the group's label and catalogue number, which a cross-upload to another tracker gives it.
    album = _album(dirs.downloads / FOLDER)

    def bare(answer: dict[str, Any]) -> None:
        answer["group"] = {**answer["group"], "recordLabel": "SAMPLE GARDEN", "catalogueNumber": "SG-1"}
        answer["torrent"].update(remasterYear=2018, remasterRecordLabel="", remasterCatalogueNumber="")

    v0_up = _in_edition(
        600021, "MP3", "V0 (VBR)", remasterYear=2018, remasterRecordLabel="", remasterCatalogueNumber=""
    )
    run = _same_tracker(
        monkeypatch, dirs, [str(TORRENT_ID), "--conversions", "V0,320"], prepare=_holding(album, v0_up, change=bare)
    )

    assert run.result.exit_code == 0, run.output
    (post,) = run.target.posts()
    assert _formats(run) == [("MP3", "320")]
    assert post.fields["remaster_year"] == ["2018"]
    assert post.fields.get("remaster_record_label", [""]) == [""]
    assert post.fields.get("remaster_catalogue_number", [""]) == [""]
    assert "original release" not in run.output


def test_conversions_beside_an_edition_filed_with_unknown_years_go_up_with_the_marks(monkeypatch, dirs) -> None:
    # RED files a year nobody knows as 0: its conversions go up with the same marks and a 0, not as a year.
    album = _album(dirs.downloads / FOLDER)

    def unknown(answer: dict[str, Any]) -> None:
        answer["group"] = {**answer["group"], "year": 0}
        answer["torrent"].update(remastered=True, remasterYear=0)

    run = _cross_upload(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "--transcode", "V0"],
        # No lossy report, then yes to the upload.
        input="\n\n",
        source="RED",
        target="RED",
        prepare=_holding(album, change=unknown),
        transcode=_transcode,
    )

    assert run.result.exit_code == 0, run.output
    (post,) = run.target.posts()
    assert post.fields["remaster_year"] == ["0"]
    assert "unknown_edition_year" in post.fields
    assert (post.fields["remaster_record_label"], post.fields["remaster_catalogue_number"]) == (
        ["SAMPLE GARDEN"],
        ["000000000002"],
    )
    assert "(unknown)" in run.output


def test_no_conversions_go_up_beside_an_edition_with_no_year_label_catalogue_number_or_title(monkeypatch, dirs) -> None:
    # Not confirmed that RED files them in that edition: refused, nothing posted.
    album = _album(dirs.downloads / FOLDER)

    def unknown_release(answer: dict[str, Any]) -> None:
        answer["group"] = {**answer["group"], "year": 0}
        answer["torrent"].update(
            remastered=True, remasterYear=0, remasterRecordLabel="", remasterCatalogueNumber="", remasterTitle=""
        )

    run = _cross_upload(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "--transcode", "V0"],
        input="\n\n",
        source="RED",
        target="RED",
        prepare=_holding(album, change=unknown_release),
        transcode=_transcode,
    )

    assert run.target.posts() == []
    assert "has no year, record label, catalogue number or title" in run.output


def _mp3(answer: dict[str, Any]) -> None:
    answer["torrent"].update(format="MP3", encoding="320")


def test_a_file_the_torrent_does_not_list_is_left_out_of_its_conversion_and_left_alone(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER)

    def prepare(tracker: FakeTracker, same: FakeTracker) -> None:
        _holding(album)(tracker, same)
        (album / "origin.yaml").write_text("the user's own")

    async def encode(items: list[Any], bitrate: str) -> None:
        for item in items:
            Path(item.dst).write_bytes(bitrate.encode() * 100)

    monkeypatch.setattr(tc, "_transcode_audio_files", encode)
    run = _same_tracker(monkeypatch, dirs, [str(TORRENT_ID), "--conversions", "V0"], prepare=prepare, transcode=None)

    assert run.result.exit_code == 0, run.output
    assert "   left out of the conversions (not in the torrent): origin.yaml\n" in run.output
    transcode = Path(tc._build_output_path(str(album), "V0", str(dirs.downloads)))
    assert sorted(path.name for path in transcode.iterdir()) == ["01. ALFA.mp3", "02. BRAVO.mp3", "cover.jpg"]
    assert (album / "origin.yaml").read_text() == "the user's own"


@pytest.mark.parametrize(
    ("change", "asked", "said"),
    [
        (_mp3, ["--transcode", "V0"], "only a FLAC can be transcoded or downconverted"),
        # A 16-bit FLAC has no 16-bit downconversion.
        (None, ["--conversions", "16bit"], "none of the conversions asked for can be made of this FLAC"),
    ],
    ids=["not-a-flac", "nothing-it-can-give"],
)
def test_a_release_with_nothing_to_make_is_refused_before_its_group_is_read(
    monkeypatch, dirs, change, asked: list[str], said: str
) -> None:
    album = _album(dirs.downloads / FOLDER)
    run = _same_tracker(monkeypatch, dirs, [str(TORRENT_ID), "-yyy", *asked], prepare=_holding(album, change=change))

    assert run.result.exit_code == 1, run.output
    assert said in run.output
    assert "GET ajax.php?action=torrentgroup" not in run.target.steps()
    assert run.target.posts() == []


async def _no_v0(path: str, bitrate: str, *args: Any, **kwargs: Any) -> str:
    """transcode_folder, but lame fails for the V0."""
    if bitrate == "V0":
        raise UploadError("lame failed")
    return await _transcode(path, bitrate, *args, **kwargs)


def test_a_conversion_that_could_not_be_made_fails_the_run_once_the_others_are_up(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER)
    run = _same_tracker(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "-yyy", "--conversions", "V0,320"],
        prepare=_holding(album),
        transcode=_no_v0,
    )

    assert run.result.exit_code == 1, run.output
    assert _formats(run) == [("MP3", "320")]
    assert f"Not uploaded: MP3 V0 of {TORRENT_ID}." in run.output


# The lossy report


def test_each_conversion_of_a_lossy_approved_flac_is_reported_once_quoting_it(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER)

    def prepare(tracker: FakeTracker, _same: FakeTracker) -> None:
        # The fixture's group page labels torrent 600011 Lossy Master Approved.
        _put(tracker, album, 600011, ())

    run = _same_tracker(monkeypatch, dirs, ["600011", "-yyy", "--transcode", "320"], prepare=prepare)

    assert run.result.exit_code == 0, run.output
    assert [sent.step for sent in run.target.posts()] == [
        "POST ajax.php?action=upload",
        "POST reportsv2.php?action=takereport",
    ]
    (report,) = run.target.reports()
    assert report.fields["torrentid"] == ["700001"]
    page = f"{run.target.url}/torrents.php?torrentid=600011"
    assert report.fields["extra"][0].startswith(
        f"Transcode of {page}\n[hide=Lossy comment of original torrent]Approved as lossy on OPS: {page}"
    )
    # The tracker shows the approval itself: no comment is asked for.
    assert "Comment for the lossy report" not in run.output
    # The lookup of a lost upload, and the two pages the report redirects to.
    assert "at most 4 GET and 2 POST to OPS" in run.output


@pytest.mark.parametrize(
    ("torrent_id", "posts"),
    [
        (TORRENT_ID, ["POST ajax.php?action=upload"]),
        # The fixture's group page labels torrent 600011 Lossy Master Approved.
        (600011, ["POST ajax.php?action=upload", "POST reportsv2.php?action=takereport"]),
    ],
    ids=["not-lossy", "lossy"],
)
def test_a_hybrid_conversion_is_reported_only_when_its_flac_is_lossy(monkeypatch, dirs, torrent_id, posts) -> None:
    album = _album(dirs.downloads / FOLDER, 44100, 48000)

    def prepare(tracker: FakeTracker, _same: FakeTracker) -> None:
        _put(tracker, album, torrent_id, ())

    run = _same_tracker(
        monkeypatch,
        dirs,
        [str(torrent_id), "-yyy", "--transcode", "320"],
        prepare=prepare,
        transcode=hybrid_mp3s(_transcode),
    )

    assert run.result.exit_code == 0, run.output
    assert [sent.step for sent in run.target.posts()] == posts
    assert f"and {len(posts)} POST to OPS" in run.output
    assert "approval report" not in run.output
    assert not any("Hybrid" in report.fields["extra"][0] for report in run.target.reports())


@pytest.mark.parametrize(
    ("args", "input", "reports"),
    [(["-yyy"], "", 0), ([], "\n\n", 0), ([], "y\n\n", 1)],
    ids=["yyy", "default-no", "yes"],
)
def test_an_approval_that_cannot_be_told_is_asked_about(monkeypatch, dirs, args, input: str, reports: int) -> None:
    album = _album(dirs.downloads / FOLDER)

    def prepare(tracker: FakeTracker, _same: FakeTracker) -> None:
        _put(tracker, album, TORRENT_ID, ())
        tracker.group_page = "<html></html>"  # No row for the torrent: its label cannot be read

    run = _same_tracker(monkeypatch, dirs, [str(TORRENT_ID), *args, "--transcode", "320"], prepare=prepare, input=input)

    assert run.result.exit_code == 0, run.output
    assert len(run.target.reports()) == reports
    page = f"{run.target.url}/torrents.php?torrentid={TORRENT_ID}"
    if args:
        assert f"lossy approval unknown on OPS: no lossy report, check {page}" in run.output
    else:
        assert "Report its conversions as lossy on OPS?" in run.output


def test_without_a_session_cookie_the_plan_promises_and_counts_no_report(monkeypatch, dirs) -> None:
    monkeypatch.setitem(SESSIONS, "OPS", "")
    album = _album(dirs.downloads / FOLDER)
    # Without a cookie OPS's group page is not read, so the approval is asked about: yes, then the plan.
    run = _same_tracker(
        monkeypatch, dirs, [str(TORRENT_ID), "--transcode", "320"], prepare=_holding(album), input="y\ny\n"
    )

    assert run.result.exit_code == 0, run.output
    assert "no lossy report is sent: each one is printed after its upload, to file by hand" in run.output
    assert "each conversion is reported after its upload" not in run.output
    # The lookup of a lost upload alone: no report, and none of the pages one redirects to.
    assert "at most 2 GET and 1 POST to OPS" in run.output
    assert [sent.step for sent in run.target.posts()] == ["POST ajax.php?action=upload"]
    assert "No lossy master report was sent for" in run.output


def test_a_dry_run_reads_the_tracker_and_sends_nothing(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER)
    before = _snapshot(album)
    run = _same_tracker(
        monkeypatch, dirs, [str(TORRENT_ID), "-yyy", "--dry-run", "--transcode", "320"], prepare=_holding(album)
    )

    assert run.result.exit_code == 0, run.output
    assert run.target.posts() == []
    assert run.target.steps()["GET ajax.php?action=torrentgroup"] == 1
    assert run.output.count("Dry run: not uploading to OPS.") == 1
    assert run.seeded == run.copied == []
    assert list(dirs.torrents.iterdir()) == []
    assert sorted(path.name for path in dirs.downloads.iterdir()) == [".salmon-staging", FOLDER]
    assert _snapshot(album) == before


def test_a_library_album_is_read_where_it_is_and_never_written(monkeypatch, dirs) -> None:
    album = _album(dirs.library / "sample3000" / FOLDER)
    before = _snapshot(album)
    run = _same_tracker(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "-yyy", "--path", str(album), "--transcode", "V0"],
        prepare=_holding(album),
    )

    assert run.result.exit_code == 0, run.output
    assert _snapshot(album) == before
    assert sorted(path.name for path in album.parent.iterdir()) == [FOLDER]
    assert sorted(path.name for path in dirs.downloads.iterdir()) == [f"{FOLDER} [V0]"]
    assert run.seeded == [("/seed", f"{FOLDER} [V0]")]


def _release(tasks: int, *, lossy: bool = False) -> Release:
    release = Release(label="1", response={}, path=Path(), data={})
    release.tasks = [{"name": f"task {number}"} for number in range(tasks)]
    release.lossy_report = "Approved as lossy on OPS" if lossy else None
    return release


@pytest.mark.parametrize(
    ("site", "api_key", "tasks", "lossy", "requests"),
    [
        # A lost upload's lookup, then the run stops.
        (OpsApi, "key", 2, False, (2, 2)),
        # Each upload through the upload page, which redirects to the new torrent.
        (OpsApi, "", 2, False, (2 + 2, 2)),
        # On RED, the upload page an upload into an existing group fills its form from, too.
        (RedApi, "", 2, False, (2 + 2 + 2, 2)),
        # A lossy report after each upload, and the two pages it redirects to.
        (OpsApi, "key", 2, True, (2 + 2 * 2, 2 + 2)),
        # Nothing missing: nothing more is sent.
        (OpsApi, "key", 0, False, (0, 0)),
    ],
    ids=["api-key", "upload-page", "red-upload-page", "lossy-report", "nothing-missing"],
)
def test_the_plan_counts_what_the_uploads_can_still_send(site, api_key: str, tasks: int, lossy: bool, requests) -> None:
    tracker = site()
    tracker.api_key = api_key

    assert most_requests(_release(tasks, lossy=lossy), tracker) == requests


# The user's scripts (#1225, ADR 0010)


def test_pre_torrent_runs_on_the_conversions_and_never_on_the_album(monkeypatch, dirs, tmp_path) -> None:
    album = _album(dirs.downloads / HI_RES, 96000, bits=24)
    before = _snapshot(album)
    script = Script(tmp_path / "mine.py", "(folder / 'mine.txt').write_text('mine')")
    configure(monkeypatch, pre_torrent=script.command, pre_upload=[str(tmp_path / "never-run")])
    stub_uploader(monkeypatch, {"convert_folder": _converted})

    run = _same_tracker(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "--conversions", "16bit,V0"],
        prepare=_holding(album, change=lambda answer: answer["torrent"].update(encoding="24bit Lossless")),
    )

    assert run.result.exit_code == 0, run.output
    assert script.folders == [f"{HI_RES} [16-48000]", f"{HI_RES} [V0]"]
    assert [ran["env"]["SALMON_CONVERSION"] for ran in script.runs] == ["16bit", "V0"]
    uploaded = [Torrent.read_stream(post.files["file_input"][0]) for post in run.target.posts()]
    assert [str(torrent.name) for torrent in uploaded] == script.folders
    assert all("mine.txt" in {file.name for file in torrent.files} for torrent in uploaded)
    assert _snapshot(album) == before


@pytest.mark.parametrize(
    ("target", "args", "refused"),
    [
        ("OPS", ("--conversions", "V0"), True),
        ("RED", ("--conversions", "V0"), True),
        ("RED", ("--transcode", "320"), True),
        ("RED", ("--downconvert",), True),
        ("RED", ("--all",), True),
        ("RED", (), False),
    ],
)
def test_a_missing_program_stops_a_run_that_makes_conversions_before_it_reads_anything(
    monkeypatch, dirs, target: str, args: tuple[str, ...], refused: bool
) -> None:
    album = _album(dirs.downloads / FOLDER)
    configure(monkeypatch, pre_torrent=[str(dirs.downloads / "missing.py")])

    run = _cross_upload(
        monkeypatch, dirs, [str(TORRENT_ID), *args], input="n\n", target=target, prepare=_holding(album)
    )

    assert ("upload.scripts.pre_torrent" in str(run.result.exception)) is refused
    assert (run.source.sent == []) is refused
