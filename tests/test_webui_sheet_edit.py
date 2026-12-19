"""salmon web's side of an edit that carries a sheet (#1259, ADR 0006 as amended): the sheet goes to the browser as
plain JSON, and edited blocks come back as the text the terminal would have given, untouched lines by reference."""

import json
from typing import Any

import anyio
import msgspec
import pytest
from aiohttp.test_utils import TestClient
from helpers.webui_interaction import Browser
from helpers.webui_jobs import AUTH, SECRETS, Params, _finished, _question, _start, _with_app
from test_webui_jobs import (
    kind,  # noqa: F401 (a fixture)
    no_learned_secrets,  # noqa: F401 (an autouse fixture)
    planted,  # noqa: F401 (a fixture)
)

from salmon import interaction
from salmon.sheet import Sheet, SheetBlock, SheetLine, parse_sheet
from salmon.webui.interaction import EditedBlock, EditedLine, WebInteraction
from salmon.webui.jobs import JobManager

SHEET = Sheet(
    notes=("Every tag",),
    common="all files",
    blocks=(
        SheetBlock("all files", (SheetLine("ALBUM", "Night Ferry"), SheetLine("picture", "front", "fixed"))),
        SheetBlock("01.flac", (SheetLine("TITLE", "One"), SheetLine("LYRICS", "a\r\nb"))),
    ),
)


def _edit(browser: Browser, sheet: Sheet = SHEET) -> str | None:
    async def ask() -> str | None:
        return await WebInteraction(browser).edit(sheet.text(), sheet=sheet)

    return anyio.run(ask)


def _kept(sheet: Sheet = SHEET) -> list[EditedBlock]:
    """Every line of every block sent back as it was."""
    return [
        EditedBlock(index, [EditedLine(keep=line) for line in range(len(block.lines))])
        for index, block in enumerate(sheet.blocks)
    ]


def test_the_question_carries_the_sheet_as_plain_json() -> None:
    browser = Browser([None])

    assert _edit(browser) is None

    [question] = browser.questions
    assert question["kind"] == "edit"
    assert question["sheet"] == json.loads(msgspec.json.encode(SHEET))
    assert isinstance(question["sheet"]["blocks"], list)
    assert question["text_tab"] is True and question["initial"] == SHEET.text()
    assert question["text"] == "Edit the lines, then save them."


def test_an_edit_without_a_sheet_is_asked_exactly_as_before() -> None:
    browser = Browser(["edited"])

    async def ask() -> str | None:
        return await WebInteraction(browser).edit("text")

    assert anyio.run(ask) == "edited"
    assert browser.questions == [
        {"kind": "edit", "text": "Edit the text, then save it.", "initial": "text", "extension": ".txt", "error": None}
    ]


def test_edited_blocks_come_back_as_the_text_the_terminal_would_give() -> None:
    answer = [
        EditedBlock(0, [EditedLine(keep=0), EditedLine(key="MOOD", value="calm\nquiet"), EditedLine(keep=1)]),
        EditedBlock(1, [EditedLine(keep=1)]),
    ]

    assert _edit(Browser([answer])) == (
        Sheet(
            SHEET.notes,
            (
                SheetBlock(
                    "all files",
                    (
                        SheetLine("ALBUM", "Night Ferry"),
                        SheetLine("MOOD", "calm\nquiet"),
                        SheetLine("picture", "front", "fixed"),
                    ),
                ),
                SheetBlock("01.flac", (SheetLine("LYRICS", "a\r\nb"),)),
            ),
        ).text()
    )


def test_a_kept_line_is_taken_from_the_servers_copy_byte_exact() -> None:
    edited = _edit(Browser([_kept()]))

    assert edited == SHEET.text()
    assert edited is not None and parse_sheet(edited).sheet.blocks[1].lines[1].value == "a\r\nb"


def test_a_hidden_value_is_fixed_and_the_text_tab_is_not_offered() -> None:
    sheet = Sheet(blocks=(SheetBlock("01.flac", (SheetLine("TITLE", "One s3cret"), SheetLine("ARTIST", "B"))),))
    browser = Browser(["TITLE=One [REDACTED]", _kept(sheet)], hidden=["s3cret"])

    edited = _edit(browser, sheet)

    first, second = browser.questions
    assert [line["kind"] for line in first["sheet"]["blocks"][0]["lines"]] == ["fixed", "edit"]
    assert first["sheet"]["notes"][0].startswith("Some values are hidden by salmon web's secret filter")
    assert first["text_tab"] is False and first["initial"] == ""
    assert "send the edited cards" in second["error"]
    assert edited == "[01.flac]\nTITLE=One s3cret\nARTIST=B\n"


def test_a_secret_the_text_writes_escaped_still_withholds_the_text() -> None:
    """The text doubles a backslash: the filter, which knows the secret as it is, would miss it there."""
    secret = "left\\right"
    sheet = Sheet(blocks=(SheetBlock("01.flac", (SheetLine("COMMENT", secret), SheetLine("TITLE", "One"))),))
    assert secret not in sheet.text()
    browser = Browser([None], hidden=[secret])

    _edit(browser, sheet)

    [question] = browser.questions
    assert question["text_tab"] is False and question["initial"] == ""
    assert question["sheet"]["blocks"][0]["lines"][0]["kind"] == "fixed"


def test_a_secret_learned_between_two_questions_is_hidden_in_the_second() -> None:
    class Learning(Browser):
        async def ask(self, question: dict[str, Any]) -> Any:
            answer = await super().ask(question)
            self.hidden.append("One")
            return answer

    # A block the sheet doesn't have: refused, and asked again.
    browser = Learning([[EditedBlock(9, [])], None])

    edited = _edit(browser)

    first, second = browser.questions
    assert first["text_tab"] is True and second["text_tab"] is False
    assert second["sheet"]["blocks"][1]["lines"][0]["kind"] == "fixed"
    assert edited is None


def _refused(answer: list[EditedBlock]) -> tuple[str | None, list[dict[str, Any]]]:
    browser = Browser([answer, None])
    return _edit(browser), browser.questions


@pytest.mark.parametrize(
    ("answer", "fragment"),
    [
        ([EditedBlock(5, []), EditedBlock(0, []), EditedBlock(1, [])], "block 5"),
        ([EditedBlock(0, []), EditedBlock(0, []), EditedBlock(1, [])], "twice"),
        ([EditedBlock(0, [])], "every block"),
        ([EditedBlock(0, [EditedLine(keep=9)]), EditedBlock(1, [])], "line 9"),
        ([EditedBlock(0, [EditedLine(keep=0), EditedLine(keep=0)]), EditedBlock(1, [])], "twice"),
        ([EditedBlock(0, [EditedLine(keep=0, key="A", value="b")]), EditedBlock(1, [])], "either"),
        ([EditedBlock(0, [EditedLine()]), EditedBlock(1, [])], "either"),
        *[
            ([EditedBlock(0, [EditedLine(key=key, value="v")]), EditedBlock(1, [])], "key")
            for key in ["", "A=B", "A\nB", "#A", "[A", " A"]
        ],
        ([EditedBlock(0, [EditedLine(key="A")]), EditedBlock(1, [])], "value"),
    ],
)
def test_an_answer_that_cannot_be_written_faithfully_is_asked_again(answer: list[EditedBlock], fragment: str) -> None:
    edited, questions = _refused(answer)

    assert edited is None
    assert questions[1]["error"].startswith("Error: ")
    assert fragment in questions[1]["error"]
    assert questions[1]["sheet"] == questions[0]["sheet"]


def test_a_string_answer_passes_through_unchanged() -> None:
    assert _edit(Browser(["[01.flac]\nTITLE=x\n"])) == "[01.flac]\nTITLE=x\n"


def test_picks_are_refused_for_a_sheet() -> None:
    from salmon.webui.interaction import Picked

    edited, questions = _refused(Picked(picks=["1"]))  # type: ignore[arg-type]
    assert edited is None and "edited text or cards" in questions[1]["error"]


def test_the_answer_route_decodes_edited_blocks() -> None:
    from salmon.webui.server import AnswerRequest

    body = b'{"question_id": "q", "value": [{"block": 0, "lines": [{"keep": 0}, {"key": "A", "value": "b"}]}]}'
    assert msgspec.json.decode(body, type=AnswerRequest).value == [
        EditedBlock(0, [EditedLine(keep=0), EditedLine(key="A", value="b")])
    ]
    with pytest.raises(msgspec.ValidationError):
        msgspec.json.decode(
            b'{"question_id": "q", "value": [{"block": 0, "lines": [{"keep": 0, "x": 1}]}]}', type=AnswerRequest
        )


def test_no_secret_in_a_sheet_leaves_the_server_and_a_kept_one_comes_back(kind, planted) -> None:  # noqa: F811
    secret = SECRETS["api_key"]
    sheet = Sheet(blocks=(SheetBlock("01.flac", (SheetLine("TITLE", f"One {secret}"), SheetLine("ARTIST", "B"))),))

    async def run(_params: Params) -> bool:
        edited = await interaction.edit(sheet.text(), sheet=sheet)
        return edited == sheet.text()

    kind("sheet", run)

    async def test(client: TestClient, manager: JobManager) -> None:
        job_id = await _start(client, "sheet")
        question = await _question(manager, job_id)
        sent = await (await client.get(f"/api/jobs/{job_id}", headers=AUTH)).text()
        assert secret not in sent and secret not in json.dumps(question)
        assert question["text_tab"] is False
        assert question["sheet"]["blocks"][0]["lines"][0]["kind"] == "fixed"
        value = [{"block": 0, "lines": [{"keep": 0}, {"keep": 1}]}]
        response = await client.post(
            f"/api/jobs/{job_id}/answer", json={"question_id": question["id"], "value": value}, headers=AUTH
        )
        assert response.status == 200, await response.text()
        assert (await _finished(manager, job_id)).result is True

    _with_app(test)
