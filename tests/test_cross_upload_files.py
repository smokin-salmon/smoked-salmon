"""Which files of the album folder a cross-upload takes (#1232): the source torrent's, every other one left out, and
one salmon would read refused. ``decide`` makes each decision; the cases, then its rules as properties."""

import os
import random
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers.tracker_dirs import tracker_dirs
from torf import Torrent

from salmon import interaction, placement
from salmon.cross_upload_files import Found, SourceFiles, Verdict, decide, foreign_refusal, left_out_note, read_folder
from salmon.uploader.conversion_upload import _holds_foreign_files
from salmon.uploader.upload import collect_logfiles, generate_torrent

LIMIT = 180
FOLDER = "Artist - Album (2024) [WEB FLAC]"
LISTED = {"01. One.flac": 100, "CD2/01. Two.flac": 200, "cover.jpg": 10}


def _decide(found: dict[str, Found], listed: dict[str, int] | None = None, limit: int = LIMIT):
    return decide(LISTED if listed is None else listed, found, folder_name=FOLDER, max_path_length=limit)


def _the_torrents() -> dict[str, Found]:
    return {"CD2": Found(None), **{name: Found(size) for name, size in LISTED.items()}}


def _verdicts(found: dict[str, Found], listed: dict[str, int] | None = None) -> dict[str, Verdict]:
    return {decision.path: decision.verdict for decision in _decide(found, listed).decisions}


def test_the_torrents_files_are_kept_and_nothing_is_refused() -> None:
    files = _decide(_the_torrents())

    assert files.kept == ("01. One.flac", "CD2/01. Two.flac", "cover.jpg")
    assert files.left_out == ()
    assert files.refusal(Path(FOLDER), "RED") is None


def test_a_file_the_torrent_does_not_list_is_left_out_at_the_top_and_in_a_disc_folder() -> None:
    files = _decide(_the_torrents() | {"origin.yaml": Found(5), "CD2/notes.txt": Found(7)})

    assert files.kept == ("01. One.flac", "CD2/01. Two.flac", "cover.jpg")
    assert files.left_out == ("CD2/notes.txt", "origin.yaml")
    assert files.refusal(Path(FOLDER), "RED") is None


@pytest.mark.parametrize(
    ("extra", "verdict"),
    [
        ("02. Extra.flac", Verdict.DIFFERS),
        ("CD2/02. Extra.FLAC", Verdict.DIFFERS),
        ("bonus.m4a", Verdict.DIFFERS),
        ("track.dsf", Verdict.DIFFERS),
        # Read by the converters' check only, which takes the torrent's files alone in a cross-upload.
        ("bonus.opus", Verdict.LEFT_OUT),
        ("CD2/bonus.OGG", Verdict.LEFT_OUT),
        ("rip.log", Verdict.DIFFERS),
        ("CD2/Rip.LOG", Verdict.DIFFERS),
        # macOS's metadata files: salmon reads none of them, as get_audio_files and the log checks skip them.
        ("._01. One.flac", Verdict.LEFT_OUT),
        ("._rip.log", Verdict.LEFT_OUT),
        ("rip.log.txt", Verdict.LEFT_OUT),
        ("flac", Verdict.LEFT_OUT),
    ],
)
def test_an_unlisted_audio_or_log_file_salmon_would_read_is_refused(extra: str, verdict: Verdict) -> None:
    files = _decide(_the_torrents() | {extra: Found(3)})

    assert _verdicts(_the_torrents() | {extra: Found(3)})[extra] is verdict
    refusal = files.refusal(Path(FOLDER), "RED")
    if verdict is Verdict.DIFFERS:
        assert refusal == (
            f"the files at {FOLDER} are not the torrent's: not in the torrent: {extra} (an audio or log file salmon "
            "would read)"
        )
    else:
        assert refusal is None


def test_a_listed_file_missing_or_of_another_size_is_refused_as_before() -> None:
    found = _the_torrents()
    del found["cover.jpg"]
    found["01. One.flac"] = Found(101)

    refusal = _decide(found).refusal(Path(FOLDER), "RED")

    assert (
        refusal == f"the files at {FOLDER} are not the torrent's: 01. One.flac is 101 bytes, not 100; missing cover.jpg"
    )


@pytest.mark.parametrize("name", ["cover.jpg", "origin.yaml", "CD2"])
def test_a_link_out_of_the_album_is_refused_listed_or_not(name: str) -> None:
    found = _the_torrents() | {name: Found(None, links_out=True)}

    assert _decide(found).refusal(Path(FOLDER), "RED") == f"{name} is a link out of the album folder"


def test_more_than_three_differences_are_counted() -> None:
    found = _the_torrents() | {f"0{n}. Extra.flac": Found(1) for n in range(2, 7)}

    refusal = _decide(found).refusal(Path(FOLDER), "RED")

    assert refusal is not None
    assert refusal.endswith(" (and 2 more)")


def test_a_path_over_the_targets_limit_is_refused_once_the_files_are_the_torrents() -> None:
    limit = len(f"{FOLDER}/CD2/01. Two.flac") - 1

    files = _decide(_the_torrents() | {"origin.yaml": Found(5)}, limit=limit)

    assert files.refusal(Path(FOLDER), "RED") == f"1 path(s) are longer than RED's {limit} characters"


def test_a_name_written_decomposed_on_disk_is_the_listed_one_and_kept_as_written() -> None:
    decomposed = unicodedata.normalize("NFD", "Café.flac")

    files = _decide({decomposed: Found(4)}, listed={"Café.flac": 4})

    assert files.kept == (decomposed,)


def test_the_path_length_is_measured_as_the_torrent_writes_it_the_spelling_on_disk() -> None:
    composed = "é" * 20 + ".flac"
    decomposed = unicodedata.normalize("NFD", composed)
    limit = len(f"{FOLDER}/{composed}")  # The decomposed spelling is 20 characters longer

    files = decide({composed: 4}, {decomposed: Found(4)}, folder_name=FOLDER, max_path_length=limit)

    assert files.refusal(Path(FOLDER), "RED") == f"1 path(s) are longer than RED's {limit} characters"


def test_a_second_spelling_of_a_listed_name_is_not_the_torrents() -> None:
    composed = "Café.txt"
    decomposed = unicodedata.normalize("NFD", composed)

    files = _decide({composed: Found(4), decomposed: Found(4)}, listed={composed: 4})

    assert files.kept == (composed,)
    assert files.left_out == (decomposed,)


def test_reading_the_folder_names_each_entry_with_its_size_and_whether_it_links_out(tmp_path: Path) -> None:
    album = tmp_path / "Album"
    (album / "CD1").mkdir(parents=True)
    (album / "CD1" / "01.flac").write_bytes(b"four")
    (album / "inside").symlink_to(album / "CD1" / "01.flac")
    (tmp_path / "secret.txt").write_text("not the album's")
    (album / "outside").symlink_to(tmp_path / "secret.txt")

    assert read_folder(album) == {
        "CD1": Found(None),
        "CD1/01.flac": Found(4),
        "inside": Found(4),
        "outside": Found(None, links_out=True),
    }


@pytest.mark.parametrize(
    ("left_out", "note"),
    [
        ((), None),
        (("origin.yaml",), "left out of the new torrent (not in OPS's): origin.yaml"),
        (("a", "b", "c"), "left out of the new torrent (not in OPS's): a, b, c"),
        (("a", "b", "c", "d", "e"), "left out of the new torrent (not in OPS's): a, b, c and 2 more"),
    ],
)
def test_the_plan_names_the_first_three_left_out(left_out: tuple[str, ...], note: str | None) -> None:
    assert left_out_note(left_out, of="the new torrent", not_in="OPS's") == note


@pytest.mark.parametrize(
    "files",
    [["CD1/01.flac", "cover.jpg"], ["CD1/01.flac"]],
    ids=["across-the-folder", "all-in-one-disc-folder"],
)
def test_a_torrent_of_the_listed_files_only_is_named_for_the_album_folder(tmp_path: Path, files: list[str]) -> None:
    album = tmp_path / "Album"
    (album / "CD1").mkdir(parents=True)
    for name in ("CD1/01.flac", "CD1/notes.txt", "cover.jpg", "origin.yaml"):
        (album / name).write_bytes(name.encode())
    path, torrent = generate_torrent(_site(tmp_path), str(album), normalize=False, files=files)

    # torf's Torrent.filepaths would name the second one CD1, after the files' common folder.
    written = Torrent.read(path)
    assert (written.name, sorted(str(file) for file in written.files)) == ("Album", [f"Album/{f}" for f in files])
    assert torrent.verify(str(album))


def _site(tmp_path: Path) -> Any:
    return SimpleNamespace(
        announce="https://tracker.test/announce", dot_torrents_dir=str(tmp_path), site_string="TEST", site_code="RED"
    )


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs file permissions that bind (not root)")
def test_a_file_left_out_that_salmon_may_not_read_is_never_read_for_the_torrent(tmp_path: Path) -> None:
    album = tmp_path / "Album"
    album.mkdir()
    (album / "01.flac").write_bytes(b"one")
    (album / "origin.yaml").write_bytes(b"root's")
    (album / "origin.yaml").chmod(0)
    try:
        _path, torrent = generate_torrent(_site(tmp_path), str(album), normalize=False, files=["01.flac"])
    finally:
        (album / "origin.yaml").chmod(0o644)

    assert [str(file) for file in torrent.files] == ["Album/01.flac"]


def test_the_logs_sent_with_a_torrent_of_the_listed_files_are_its_own(tmp_path: Path) -> None:
    album = tmp_path / "Album"
    (album / "CD1").mkdir(parents=True)
    for name in ("CD1/rip.log", "rerip.log"):
        (album / name).write_bytes(name.encode())

    async def collect() -> list[tuple[str, bytes]]:
        return await collect_logfiles(str(album), files={"CD1/rip.log"})

    assert anyio.run(collect) == [("rip.log", b"CD1/rip.log")]


def test_the_copy_question_counts_only_what_is_copied(monkeypatch, tmp_path: Path) -> None:
    album = tmp_path / "Album"
    (album / "Scans").mkdir(parents=True)
    (album / "01.flac").write_bytes(b"x" * 3_000_000)
    (album / "Scans" / "big.tif").write_bytes(b"x" * 5_000_000)
    asked: list[str] = []

    async def confirm(text: str, **_kwargs: Any) -> bool:
        asked.append(text)
        return True

    monkeypatch.setattr(interaction, "confirm", confirm)
    anyio.run(placement._agree_to_copy, str(album), "/elsewhere/Album", "why", placement.only(str(album), ["01.flac"]))

    assert f"{album} (3 MB)" in asked[0]


def test_a_folder_a_run_placed_with_other_files_is_not_used_again(monkeypatch, tmp_path: Path) -> None:
    """Two torrents of one album folder, the second listing a booklet the first leaves out."""
    dirs = tracker_dirs(monkeypatch, tmp_path)
    album = dirs.ops / "Album"
    album.mkdir(parents=True)
    for name in ("01.flac", "booklet.pdf"):
        (album / name).write_bytes(name.encode())
    placed = placement.PlacedFolders(str(album))

    async def run() -> None:
        first = await placed.place(str(album), "RED", files=("01.flac",))
        assert sorted(os.listdir(first)) == ["01.flac"]
        assert await placed.place(str(album), "RED", files=("01.flac",)) == first
        with pytest.raises(placement.PlacementDeclined, match="this run made it with other files"):
            await placed.place(str(album), "RED", files=("01.flac", "booklet.pdf"))

    anyio.run(run)


# decide's rules, as properties over generated folders (AGENTS.md, #1154).

_NAMES = ["01.flac", "02.FLAC", "notes.txt", "origin.yaml", "rip.log", "cover.jpg", "._01.flac", "Scans", "a.m4a"]
_FOLDERS = ["", "CD1/", "CD2/", "Scans/"]


def _generated(count: int):
    """A torrent's file list, and a folder holding some of its files (some of another size) and others."""
    rng = random.Random(1232)
    for _ in range(count):
        paths = list(dict.fromkeys(rng.choice(_FOLDERS) + rng.choice(_NAMES) for _ in range(rng.randint(1, 8))))
        listed = {path: rng.randint(1, 3) for path in paths if rng.random() < 0.6}
        found: dict[str, Found] = {}
        for path in paths:
            if path in listed and rng.random() < 0.1:
                continue  # Missing
            size = listed.get(path, rng.randint(1, 3))
            found[path] = Found(size + (1 if rng.random() < 0.1 else 0), links_out=rng.random() < 0.03)
        yield listed, found


def test_the_kept_files_are_the_listed_ones_when_nothing_is_refused() -> None:
    accepted = 0
    for listed, found in _generated(3000):
        files = decide(listed, found, folder_name=FOLDER, max_path_length=LIMIT)
        if files.refusal(Path(FOLDER), "RED") is None:
            accepted += 1
            assert set(files.kept) == set(listed), (listed, found, files)
    assert accepted > 100  # The generator gives folders that go as well as ones that are refused


def test_nothing_listed_is_ever_left_out_and_each_file_gets_one_decision() -> None:
    for listed, found in _generated(3000):
        files = decide(listed, found, folder_name=FOLDER, max_path_length=LIMIT)

        assert not set(files.left_out) & set(listed), (listed, found, files)
        decided = [decision.path for decision in files.decisions]
        assert len(decided) == len(set(decided)), files
        assert {path for path, entry in found.items() if entry.size is not None or entry.links_out} <= set(decided)
        assert all(decision.reason for decision in files.decisions)


def test_a_conversion_found_on_disk_is_compared_with_the_files_its_torrent_would_take(monkeypatch, tmp_path) -> None:
    """torf follows a link to a folder, and takes an empty file unless run from the folder's parent (torf 4.3)."""
    extras = tmp_path / "extras"
    extras.mkdir()
    monkeypatch.chdir(extras)  # not the folder's parent
    (extras / "origin.yaml").write_text("source: elsewhere")
    folder = tmp_path / "Album [V0]"
    folder.mkdir()
    (folder / "01.mp3").write_bytes(b"audio")
    (folder / "cover.jpg").write_bytes(b"cover")
    (folder / "empty.txt").write_bytes(b"")
    (folder / "Extras").symlink_to(extras, target_is_directory=True)
    files = SourceFiles(frozenset({"01.flac", "cover.jpg"}), "OPS")

    torrent = Torrent(folder, private=True)
    assert sorted(path.relative_to(folder).as_posix() for path in torrent.filepaths) == [
        "01.mp3",
        "Extras/origin.yaml",
        "cover.jpg",
        "empty.txt",
    ]
    assert foreign_refusal("MP3 V0", str(folder), files) == (
        f"Not uploading MP3 V0: {folder} holds Extras/origin.yaml, empty.txt that OPS's torrent does not list; remove "
        "them, or the folder so salmon makes it again."
    )


def test_a_conversion_found_on_disk_holding_a_broken_link_is_refused(tmp_path: Path) -> None:
    """torf would fail to read it, after the FLAC is up: the conversion is declined before, naming it."""
    folder = tmp_path / "Album [V0]"
    folder.mkdir()
    (folder / "01.mp3").write_bytes(b"audio")
    (folder / "scan.jpg").symlink_to(tmp_path / "gone.jpg")

    assert foreign_refusal("MP3 V0", str(folder), SourceFiles(frozenset({"01.flac"}), "OPS")) == (
        f"Not uploading MP3 V0: {folder} holds scan.jpg that OPS's torrent does not list; remove them, or the folder "
        "so salmon makes it again."
    )


@pytest.mark.parametrize(
    ("made_from", "still_the_runs", "goes"),
    [
        ({"01.flac"}, True, True),  # What pre_torrent added goes with it
        ({"01.flac", "booklet.pdf"}, True, False),  # Made for another torrent of the folder
        ({"01.flac"}, False, False),  # No longer the run's (removed after a script failed): found on disk
        (None, True, False),  # Made again after a failure: no record, so checked as found on disk
    ],
)
def test_a_conversion_this_run_made_goes_with_what_pre_torrent_added_only_for_the_files_it_was_made_from(
    tmp_path: Path, made_from: set[str] | None, still_the_runs: bool, goes: bool
) -> None:
    folder = tmp_path / "Album [V0]"
    folder.mkdir()
    (folder / "01.mp3").write_bytes(b"audio")
    (folder / "checksums.md5").write_text("added by pre_torrent")
    placed = placement.PlacedFolders()
    if made_from is not None:
        placed.converted_from[str(folder)] = frozenset(made_from)
    if still_the_runs:
        placed.scripted.add(str(folder))

    held = _holds_foreign_files({"name": "MP3 V0"}, str(folder), placed, SourceFiles(frozenset({"01.flac"}), "OPS"))

    assert held is not goes
