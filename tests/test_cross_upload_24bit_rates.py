"""Cross-upload's conversions beside 24-bit FLACs at another sample rate (#1300), into another tracker's group and
into the source's own. Against the fake trackers of helpers.cross_upload, never a real one."""

from typing import Any

import pytest
from helpers.cross_upload import (
    FOLDER,
    TORRENT_ID,
    FakeTracker,
    Run,
    _album,
    _converted,
    _cross_upload,
    _ops_answer,
)
from helpers.uploader_24bit import answering
from helpers.uploader_fakes import stub_uploader
from test_cross_upload import TARGET_GROUP_ID, _filed_group, _result, _source_has
from test_cross_upload import dirs as dirs  # A fixture
from test_cross_upload import settings as settings  # A fixture, used by every test
from test_cross_upload_same_tracker import _holding, _in_edition

ASKED = "Which is it?"
HI_RES = ("FLAC", "24bit Lossless")
UNKNOWN = {"id": 700002, "description": "", "filePath": "Album [WEB FLAC]"}
AT_96 = {**UNKNOWN, "filePath": "Album [WEB FLAC 24-96]"}
AT_192 = {**UNKNOWN, "filePath": "Album [WEB FLAC 24-192]"}


@pytest.fixture(autouse=True)
def conversions(monkeypatch) -> None:
    stub_uploader(monkeypatch, {"convert_folder": _converted})


def _formats(run: Run) -> list[tuple[str, str]]:
    return [(post.fields["format"][0], post.fields["bitrate"][0]) for post in run.target.posts()]


def _hi_res(answer: dict[str, Any]) -> None:
    answer["torrent"]["encoding"] = "24bit Lossless"


def _hi_res_answer(folder, torrent_id: int = TORRENT_ID) -> dict[str, Any]:
    answer = _ops_answer(folder, torrent_id)
    _hi_res(answer)
    return answer


class Successive(dict[int, dict[str, Any]]):
    """TARGET's groups, whose one group is answered differently each time: the last answer from then on. None: an
    error."""

    def __init__(self, *answers: dict[str, Any] | None) -> None:
        super().__init__({TARGET_GROUP_ID: {}})
        self._answers = list(answers)

    def get(self, _group_id: int, _default: Any = None) -> Any:
        return self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]


def _group_of(*torrents: dict[str, Any]) -> dict[str, Any]:
    """The group as TARGET gives it, holding these: each a 24-bit FLAC of the edition cross-uploaded."""
    group = _filed_group()
    info = {"name": "Album", "musicInfo": {"artists": [{"name": "Artist"}]}}
    listed = [{**group["torrents"][0], "encoding": "24bit Lossless", **torrent} for torrent in torrents]
    return {"group": {**group["group"], **info}, "torrents": listed}


def _row_of(torrent: dict[str, Any]) -> dict[str, Any]:
    """The torrent as a search gives it, with no more of its rate than its edition title."""
    [listed] = _group_of(torrent)["torrents"]
    return {key: value for key, value in listed.items() if key not in ("description", "filePath", "fileList")}


def _into_another_tracker(monkeypatch, dirs, held: dict[str, Any], *args: str, input: str = "\n" * 10) -> Run:
    """Cross-upload a 24/192 and its 24/96 into a group whose edition has `held` by the time the 24/192 is up."""
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        target.results = [_result([])]
        # Before the FLAC is sent, holding nothing its own question would stop at, then with both.
        target.groups = Successive(_group_of(), _group_of({"id": 700001}, held))

    run = _cross_upload(
        monkeypatch, dirs, [str(TORRENT_ID), "--conversions", "24bit", *args], input=input, prepare=prepare
    )
    assert run.result.exit_code == 0, run.output
    # Read for its editions, then for its formats once the FLAC is up: the rates cost no request.
    assert run.target.steps()["GET ajax.php?action=torrentgroup"] == 2
    return run


def _into_its_own_group(monkeypatch, dirs, held: dict[str, Any], *args: str, input: str = "\n" * 10) -> Run:
    """The 24/96 of a 24/192 on OPS, whose edition there has `held` too."""
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)
    listed = _in_edition(700002, *HI_RES, **{key: value for key, value in held.items() if key != "id"})
    run = _cross_upload(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "--conversions", "24bit", *args],
        input=input,
        source="OPS",
        target="OPS",
        prepare=_holding(album, listed, change=_hi_res),
    )
    assert run.result.exit_code == 0, run.output
    assert run.target.steps()["GET ajax.php?action=torrentgroup"] == 1
    return run


# Its title says 96 kHz, and its folder 192.
DISAGREES = {**AT_192, "remasterTitle": "24-96"}


RUNS = pytest.mark.parametrize(
    ("into", "flac"), [(_into_another_tracker, [HI_RES]), (_into_its_own_group, [])], ids=["another", "its-own"]
)


@RUNS
def test_the_24_96_goes_up_beside_a_24_192(monkeypatch, dirs, into, flac) -> None:
    run = into(monkeypatch, dirs, AT_192, "-yyy")
    assert ASKED not in run.output
    assert _formats(run) == [*flac, HI_RES]


@RUNS
def test_the_24_96_is_left_out_beside_another_24_96(monkeypatch, dirs, into, flac) -> None:
    run = into(monkeypatch, dirs, AT_96, "-yyy")
    assert ASKED not in run.output
    assert _formats(run) == flac


@RUNS
def test_an_unknown_rate_is_left_out_with_yyy_and_said(monkeypatch, dirs, into, flac) -> None:
    run = into(monkeypatch, dirs, UNKNOWN, "-yyy")
    assert ASKED not in run.output
    assert _formats(run) == flac
    assert "neither its description nor its folder name gives its sample rate" in run.output


@RUNS
@pytest.mark.parametrize(("place", "goes_up"), [("1", False), ("2", True), ("u", False)])
def test_an_unknown_rate_is_asked_once(monkeypatch, dirs, into, flac, place: str, goes_up: bool) -> None:
    answers = iter([place])

    async def prompt(self, text: str, *, default: Any = None, **_kwargs: Any) -> Any:
        if ASKED in text:
            return next(answers)
        return "y" if "upload this torrent to this group" in text else default

    monkeypatch.setattr("salmon.interaction.TerminalInteraction.prompt", prompt)
    run = into(monkeypatch, dirs, UNKNOWN)

    left = next(answers, None)
    assert left is None  # Asked
    assert _formats(run) == [*flac, *([HI_RES] if goes_up else [])]


def test_a_torrent_of_our_very_files_leaves_the_24_96_missing_whatever_rate_it_names(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        ours = {**AT_96, "fileList": source.torrents[TORRENT_ID]["torrent"]["fileList"]}
        target.results = [_result([])]
        target.groups = Successive(_group_of(), _group_of({"id": 700001}, ours))

    given = [str(TORRENT_ID), "--conversions", "24bit", "-yyy"]
    run = _cross_upload(monkeypatch, dirs, given, input="\n" * 10, prepare=prepare)

    assert run.result.exit_code == 0, run.output
    assert _formats(run) == [HI_RES, HI_RES]


def test_the_group_question_knows_the_albums_own_rate(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        group = _filed_group()
        group["torrents"] = [{**group["torrents"][0], **AT_96, "encoding": "24bit Lossless"}]
        info = {"name": "Album", "musicInfo": {"artists": [{"name": "Artist"}]}}
        target.groups[TARGET_GROUP_ID] = {**group, "group": {**group["group"], **info}}

    run = _cross_upload(
        monkeypatch, dirs, [str(TORRENT_ID), "--group-id", str(TARGET_GROUP_ID)], input="\n" * 10, prepare=prepare
    )

    assert run.result.exit_code == 0, run.output
    assert "DUPE RISK" not in run.output
    assert "Not a dupe: this edition's 2023 / Label / CAT-1 / WEB / FLAC / 24bit Lossless is at 96 kHz" in run.output
    assert _formats(run) == [HI_RES]


@pytest.mark.parametrize(("answer", "sent"), [("", []), ("y", [HI_RES])], ids=["abort, the default", "yes"])
def test_the_group_question_finds_the_very_files_of_the_source_torrent(monkeypatch, dirs, answer, sent) -> None:
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)
    asked = answering(monkeypatch, "Upload to this group anyway?", False)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        files = source.torrents[TORRENT_ID]["torrent"]["fileList"]
        group = _filed_group()
        ours = {**AT_96, "encoding": "24bit Lossless", "remasterTitle": "24-96", "fileList": files}
        group["torrents"] = [{**group["torrents"][0], **ours}]
        info = {"name": "Album", "musicInfo": {"artists": [{"name": "Artist"}]}}
        target.groups[TARGET_GROUP_ID] = {**group, "group": {**group["group"], **info}}

    run = _cross_upload(
        monkeypatch, dirs, [str(TORRENT_ID), "--group-id", str(TARGET_GROUP_ID)], input=f"{answer}\n", prepare=prepare
    )

    assert (
        "DUPE RISK: this edition already has 2023 / 24-96 / Label / CAT-1 / WEB / FLAC / 24bit Lossless" in run.output
    )
    assert "Not a dupe" not in run.output
    assert asked == []  # That question read the group in full
    assert _formats(run) == sent


@pytest.mark.parametrize(
    ("args", "answer", "questions"),
    [(("-yyy",), False, 0), ((), False, 1), ((), True, 1)],
    ids=["-yyy", "no", "yes"],
)
@pytest.mark.parametrize("our_files", [True, False], ids=["our very files", "a folder that disagrees"])
def test_a_group_picked_from_the_search_is_read_in_full_before_the_upload(
    monkeypatch, dirs, our_files: bool, args: tuple[str, ...], answer: bool, questions: int
) -> None:
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)
    asked = answering(monkeypatch, "Upload to this group anyway?", answer)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        # The search row gives the edition title alone, which says ours can go beside it.
        files = source.torrents[TORRENT_ID]["torrent"]["fileList"]
        held = {**AT_96, "remasterTitle": "24-96", "fileList": files} if our_files else DISAGREES
        target.results = [_result([_row_of(held)])]
        target.groups = Successive(_group_of(held))

    run = _cross_upload(monkeypatch, dirs, [str(TORRENT_ID), *args], input="\n" * 10, prepare=prepare)

    no_dupe, _, dupe = run.output.partition("DUPE RISK: this edition already has 2023")
    assert "Not a dupe: this edition's" in no_dupe
    assert dupe, run.output
    assert len(asked) == questions
    assert _formats(run) == ([HI_RES] if answer else [])
    assert run.target.steps()["GET ajax.php?action=torrentgroup"] == 1


def test_a_group_typed_at_the_search_is_asked_about_once(monkeypatch, dirs) -> None:
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)
    asked = answering(monkeypatch, "Upload to this group anyway?", False)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        target.groups = Successive(_group_of(DISAGREES))

    run = _cross_upload(monkeypatch, dirs, [str(TORRENT_ID)], input=f"{TARGET_GROUP_ID}\ny\n", prepare=prepare)

    assert run.output.count("DUPE RISK: this edition already has 2023") == 1, run.output
    assert asked == []
    assert _formats(run) == [HI_RES]


BESIDE = {**AT_96, "remasterTitle": "24-96"}
NEW = {**AT_192, "id": 700003, "remasterTitle": "24-192"}


@pytest.mark.parametrize(
    ("answers", "args", "says"),
    [
        # Uploaded by another between the search and the read: the question can't have named it.
        ((_group_of(BESIDE, NEW),), (), "may hold this upload already"),
        ((_group_of(BESIDE), _group_of(BESIDE, NEW)), ("--group-id", str(TARGET_GROUP_ID)), "may hold this upload"),
        # The title alone put it beside ours, and nothing more can be read.
        ((None,), (), "could not be read"),
    ],
    ids=["new since the search", "new since --group-id's question", "not readable"],
)
@pytest.mark.parametrize("yes_all", [True, False])
def test_a_group_that_changed_or_cannot_be_read_since_its_question_is_asked_about(
    monkeypatch, dirs, answers, args: tuple[str, ...], says: str, yes_all: bool
) -> None:
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)
    asked = answering(monkeypatch, "Upload to this group anyway?", False)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        target.results = [_result([_row_of(BESIDE)])]
        target.groups = Successive(*answers)

    given = [str(TORRENT_ID), *args, *(["-yyy"] if yes_all else [])]
    run = _cross_upload(monkeypatch, dirs, given, input="\n" * 10, prepare=prepare)

    assert "Not a dupe: this edition's" in run.output
    assert says in run.output
    assert len(asked) == (0 if yes_all else 1)
    assert _formats(run) == []


@pytest.mark.parametrize(
    ("answers", "args"),
    [
        ((None,), ()),  # The search row lists no torrent of our format
        ((_group_of(BESIDE), None), ("--group-id", str(TARGET_GROUP_ID))),  # Read in full by its question
    ],
    ids=["none in the row", "read by its question"],
)
def test_a_group_that_cannot_be_read_stops_nothing_its_question_was_sure_of(monkeypatch, dirs, answers, args) -> None:
    album = _album(dirs.downloads / FOLDER, 192000, bits=24)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_hi_res_answer)(source, target)
        target.results = [_result([])]
        target.groups = Successive(*answers)

    run = _cross_upload(monkeypatch, dirs, [str(TORRENT_ID), *args, "-yyy"], input="\n" * 10, prepare=prepare)

    assert run.result.exit_code == 0, run.output
    assert "Could not read the editions of group" in run.output
    assert _formats(run) == [HI_RES]
