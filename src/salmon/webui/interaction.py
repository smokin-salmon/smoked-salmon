"""A salmon web job's questions, put to the browser (ADR 0004, section 2).

The job's implementation of ``salmon.interaction``: each ``prompt``, ``confirm`` and ``edit`` becomes a question the
browser answers, while the job waits in its own thread. Its text comes without the terminal's colour codes, as the
job's log does. An answer is checked as the terminal checks it: the ``type`` or ``value_proc`` conversion, yes or no,
the default for an empty answer; a wrong one is asked again with the error. ``show_spectrals`` serves the job's
spectral images to the browser and waits until the user is done with them. Ported from the fork's
``WebInteraction`` (styx-techno, chodeus), which patched asyncclick instead.

A ``prompt`` with ``options`` (ADR 0006) is sent with its description and what its default preselects. The browser
answers with a ``Picked``, which is checked against the description and turned into the line a terminal user would
have typed: that line is what the call site's parser reads. Any other text is refused, except an empty answer,
which takes the default as before.

An ``edit`` with a ``Sheet`` (ADR 0006 as amended by #1259) is sent with the sheet as plain JSON. The browser answers
the text, as before, or the edited blocks (``EditedBlock``), a line left as it was sent by its place in the block: the
server takes it from its own copy, so it comes back byte for byte whatever the browser or the secret filter did to
it. The blocks are written out as the text the call site parses. A line whose key or value the secret filter masks
is sent as fixed, and the text itself is not offered when the filter masks any of it: its mask would go back into
the user's files.
"""

import inspect
import os
import re
from collections.abc import Callable, Iterator
from typing import Any, Protocol

import asyncclick as click
import msgspec

from salmon import interaction
from salmon.common.strings import numeric_id
from salmon.interaction import Options
from salmon.sheet import Sheet, SheetBlock, SheetLine, key_problem

# An http:// or https:// URL, in one piece: the only link a card shows, and the only text a typed question takes
# besides an ID.
_WEB_URL = re.compile(r"https?://[^\s\x00-\x1f\x7f/?#]+[^\s\x00-\x1f\x7f]*", re.IGNORECASE)


class Asker(Protocol):
    """Where a job's questions go: the job manager."""

    async def ask(self, question: dict[str, Any]) -> Any:
        """Put `question` to the browser and return the answer sent back."""
        ...

    def show_spectrals(self, folder: str, files: list[str]) -> None:
        """Serve these images of `folder` to the browser, as this job's spectrals."""
        ...

    def redacts(self, text: str) -> bool:
        """Whether salmon web's secret filter changes `text` on its way to the browser."""
        ...


class NoAnswerError(click.Abort):
    """A question went unanswered for too long: the job stops."""


class Picked(msgspec.Struct, forbid_unknown_fields=True):
    """The browser's answer to a question with options: the keys picked, the texts typed, and the one marked."""

    picks: list[str] = []
    texts: list[str] = []
    mark: str | None = None


class EditedLine(msgspec.Struct, forbid_unknown_fields=True):
    """A line of an edited block: `keep`, the place of a line of the sheet's block left as it was, or a key and a
    value."""

    keep: int | None = None
    key: str | None = None
    value: str | None = None


class EditedBlock(msgspec.Struct, forbid_unknown_fields=True):
    """A block of the sheet as the browser sends it back: its place in the sheet (the heading is the server's), then
    its lines in order. A line left out is removed."""

    block: int
    lines: list[EditedLine] = []


_SHEET_TEXT = "Edit the lines, then save them."
_HIDDEN_NOTE = "Some values are hidden by salmon web's secret filter: edit them in the terminal."


def _shown_sheet(sheet: Sheet, hidden: set[tuple[int, int]]) -> dict[str, Any]:
    """The sheet as plain JSON, a line the secret filter masks made fixed, and a note saying so first."""
    # Through JSON, which makes the tuples lists.
    shown = msgspec.json.decode(msgspec.json.encode(sheet))
    for block, line in hidden:
        shown["blocks"][block]["lines"][line]["kind"] = "fixed"
    if hidden:
        shown["notes"] = [_HIDDEN_NOTE, *shown["notes"]]
    return shown


def _strings(sheet: Sheet) -> Iterator[str]:
    """Every string of the sheet: its notes, its headings, and each line's key and value."""
    yield from sheet.notes
    for block in sheet.blocks:
        yield block.heading
        for line in block.lines:
            yield line.key
            yield line.value


def _block_lines(block: SheetBlock, lines: list[EditedLine]) -> tuple[tuple[SheetLine, ...], str | None]:
    """A block's lines as the browser sent them back, or the error to ask again with."""
    kept: set[int] = set()
    out: list[SheetLine] = []
    for line in lines:
        if (line.keep is None) == (line.key is None and line.value is None):
            return (), "a line is either kept or given a key and a value"
        if line.keep is not None:
            if not 0 <= line.keep < len(block.lines):
                return (), f"line {line.keep} is not one of the block's"
            if line.keep in kept:
                return (), f"line {line.keep} is kept twice"
            kept.add(line.keep)
            out.append(block.lines[line.keep])
            continue
        if line.key is None:
            return (), "a line with a value has no key"
        if problem := key_problem(line.key):
            return (), f"{line.key!r}: {problem}"
        if line.value is None:
            return (), f"{line.key} has no value"
        out.append(SheetLine(line.key, line.value))
    return tuple(out), None


def _sheet_text(sheet: Sheet, answer: list[EditedBlock]) -> tuple[str, str | None]:
    """The text the edited blocks give, written as the terminal's editor would have saved it, or the error."""
    by_index: dict[int, tuple[SheetLine, ...]] = {}
    for edited in answer:
        if not 0 <= edited.block < len(sheet.blocks):
            return "", f"block {edited.block} is not one of the sheet's"
        heading = sheet.blocks[edited.block].heading
        if edited.block in by_index:
            return "", f"[{heading}] is sent twice"
        lines, error = _block_lines(sheet.blocks[edited.block], edited.lines)
        if error is not None:
            return "", f"in [{heading}], {error}"
        by_index[edited.block] = lines
    missing = next((block.heading for i, block in enumerate(sheet.blocks) if i not in by_index), None)
    if missing is not None:
        return "", f"send every block: [{missing}] is missing"
    blocks = tuple(SheetBlock(block.heading, by_index[i]) for i, block in enumerate(sheet.blocks))
    return Sheet(sheet.notes, blocks).text(), None


def _shown_options(options: Options) -> dict[str, Any]:
    """The description as plain JSON (the egress filter walks dicts and lists), without a card's or a comparison's
    link that is not http:// or https://: store data is not trusted."""
    # Through JSON, which makes the tuples lists.
    shown = msgspec.json.decode(msgspec.json.encode(options))
    comparison = shown.pop("comparison")
    for linked in (*(item["card"] for item in shown["items"]), comparison):
        if linked is not None and linked["link"] is not None and not _WEB_URL.fullmatch(linked["link"]):
            linked["link"] = None
    # A question with nothing to compare reaches the browser without the key.
    if comparison is not None:
        shown["comparison"] = comparison
    return shown


def _preselected(options: Options, default: Any) -> dict[str, Any]:
    """What the call site's default picks, read as the terminal reads a typed line (ADR 0006, section 2)."""
    chosen: list[tuple[str, str]] = []  # ("pick" or "text", value), in the default's order
    mark: str | None = None
    if default is not None:
        tokens = str(default).split()
        if not tokens:
            chosen += [("pick", option.key) for option in options.items if option.empty]
        keys = {option.key.lower(): option.key for option in options.items}
        for token in tokens:
            marked = options.mark is not None and token.startswith(options.mark.prefix)
            if options.mark is not None and marked:
                token = token[len(options.mark.prefix) :]
            if token.lower() in keys:
                value = ("pick", keys[token.lower()])
            elif token and options.free_text is not None:
                value = ("text", token)
            else:
                continue
            if value in chosen:
                continue
            chosen.append(value)
            if marked and mark is None:
                mark = value[1]
    alone = {option.key for option in options.items if option.alone}
    if not options.several:
        chosen = chosen[:1]
    elif first_alone := next((value for value in chosen if value[0] == "pick" and value[1] in alone), None):
        chosen = [first_alone]
    picks = [value for kind, value in chosen if kind == "pick"]
    texts = [value for kind, value in chosen if kind == "text"]
    return {"picks": picks, "texts": texts, "mark": mark if mark in picks + texts else None}


def _line(options: Options, answer: Any) -> tuple[str, str | None]:
    """The line a terminal user would have typed for `answer`, or the error to ask again with (ADR 0006, section 2)."""
    if not isinstance(answer, Picked):
        return "", "Pick from the options."
    by_key = {option.key: option for option in options.items}
    for i, pick in enumerate(answer.picks):
        if pick not in by_key:
            return "", f"{pick} is not one of the options."
        if pick in answer.picks[:i]:
            return "", f"{by_key[pick].label} is picked twice."
    for pick in answer.picks:
        option = by_key[pick]
        if (option.action or option.alone) and (len(answer.picks) > 1 or answer.texts or answer.mark is not None):
            return "", f"{option.label} goes on its own."
    if options.several:
        if not answer.picks and not answer.texts:
            return "", "Pick at least one option."
    elif len(answer.picks) + len(answer.texts) != 1:
        return "", "Pick one option." if options.free_text is None else "Pick one option, or type one answer."
    if answer.texts and options.free_text is None:
        return "", "This question takes no typed answer: pick from the options."
    for text in answer.texts:
        if error := _text_error(options, text):
            return "", error
    if answer.mark is not None:
        if options.mark is None:
            return "", "This question takes no mark."
        if [*answer.picks, *answer.texts].count(answer.mark) != 1:
            return "", f"Mark one of the answers sent as {options.mark.label}."
    tokens = [option.key for option in options.items if option.key in answer.picks] + answer.texts
    if options.mark is not None and answer.mark is not None:
        tokens = [options.mark.prefix + token if token == answer.mark else token for token in tokens]
    return " ".join(tokens), None


def _text_error(options: Options, text: str) -> str | None:
    """Why `text` cannot be sent as a typed answer, if it cannot: it must never read as one of the keys."""
    if _WEB_URL.fullmatch(text):
        return None
    if options.free_text is None or not options.free_text.ids:
        return f"{text} is not a URL: paste one that starts with http:// or https://."
    number = numeric_id(text)
    if number is None:
        return f"{text} is neither a URL nor an ID."
    numbered = [key for option in options.items if (key := numeric_id(option.key)) is not None]
    if number > 0 and number > max(numbered, default=0):
        return None
    if number in numbered:
        return f"{number} is result {number} above: pick it there, or paste the URL."
    return f"An ID is a number above {max(numbered, default=0)}: paste the URL, or pick from the options."


def _text(answer: Any) -> str:
    """An answer as the line the user typed."""
    if answer is None:
        return ""
    return answer if isinstance(answer, str) else str(answer)


def _shown_default(default: Any) -> str | bool | None:
    if default is None or isinstance(default, bool | str):
        return default
    return str(default)


class WebInteraction:
    """Asks a job's questions in the browser."""

    def __init__(self, asker: Asker) -> None:
        self._asker = asker

    async def prompt(
        self,
        text: str,
        *,
        default: Any = None,
        type: Any = None,
        value_proc: Callable[[str], Any] | None = None,
        show_default: bool = True,
        hide_input: bool = False,
        options: Options | None = None,
    ) -> Any:
        convert = value_proc if value_proc is not None else click.types.convert_type(type, default)
        choices = [str(choice) for choice in type.choices] if isinstance(type, click.Choice) else None
        error: str | None = None
        while True:
            question: dict[str, Any] = {
                "kind": "prompt",
                "text": click.unstyle(text),
                "default": _shown_default(default) if show_default else None,
                "choices": choices,
                "error": error,
            }
            if hide_input:
                # The page asks in a password field.
                question["hide_input"] = True
            if options is not None:
                question["options"] = _shown_options(options)
                question["preselected"] = _preselected(options, default)
            answer = await self._asker.ask(question)
            value: Any
            refused: str | None = None
            if options is not None and (answer is None or answer == ""):
                # An empty reply takes the call site's own default, as Enter does in the terminal. The page never
                # sends one (it sends picks), but a client of the API may; no text of its own reaches the parser.
                value = ""
                if default is None:
                    refused = "Pick from the options."
            elif options is not None:
                value, refused = _line(options, answer)
            elif isinstance(answer, Picked):
                value, refused = "", "Type the answer."
            else:
                value = _text(answer)
            if refused is not None:
                # A refusal may quote a typed answer: a hidden one stays out of the question and the log.
                error = "Error: invalid input" if hide_input else f"Error: {refused}"
                click.echo(error)
                continue
            if not value:
                if default is None:
                    # The terminal asks again, without a word.
                    continue
                value = default
            try:
                result = convert(value)
                if inspect.isawaitable(result):
                    result = await result
            except click.UsageError as e:
                # A converter may quote the answer: a hidden one stays out of the question and the log.
                error = "Error: invalid input" if hide_input else f"Error: {e.message}"
                click.echo(error)
                continue
            return result

    async def confirm(
        self,
        text: str,
        *,
        default: bool | None = False,
        abort: bool = False,
        labels: tuple[str, str] | None = None,
    ) -> bool:
        error: str | None = None
        while True:
            question: dict[str, Any] = {
                "kind": "confirm",
                "text": click.unstyle(text),
                "default": default,
                "error": error,
            }
            if labels is not None:
                question["labels"] = list(labels)
            answer = await self._asker.ask(question)
            reply = _text(answer).strip().lower()
            if answer is True or reply in ("y", "yes"):
                value = True
            elif answer is False or reply in ("n", "no"):
                value = False
            elif default is not None and reply == "":
                value = default
            else:
                error = "Error: invalid input"
                click.echo(error)
                continue
            break
        if abort and not value:
            raise click.Abort()
        return value

    async def edit(
        self, text: str, *, editor: str | None = None, extension: str = ".txt", sheet: Sheet | None = None
    ) -> str | None:
        if sheet is not None:
            return await self._edit_sheet(text, extension, sheet)
        error: str | None = None
        while True:
            answer = await self._asker.ask(
                {
                    "kind": "edit",
                    "text": "Edit the text, then save it.",
                    "initial": text,
                    "extension": extension,
                    "error": error,
                }
            )
            # None: left unchanged, as when the user quits the editor without saving.
            if answer is None or isinstance(answer, str):
                return answer
            error = "Send the edited text, or nothing to leave it unchanged."

    def _shown(self, text: str, sheet: Sheet) -> tuple[dict[str, Any], bool]:
        """The sheet as this question sends it, and whether it offers the text.

        Worked out for each question: the filter learns secrets as a job runs (an authkey, a passkey).
        """
        hidden = {
            (b, i)
            for b, block in enumerate(sheet.blocks)
            for i, line in enumerate(block.lines)
            if line.kind == "edit" and (self._asker.redacts(line.key) or self._asker.redacts(line.value))
        }
        # The text box would carry the filter's mask back into the user's files. The text writes a value escaped (a
        # backslash doubled), which the filter may not know: every string of the sheet is checked as it is too.
        text_tab = not self._asker.redacts(text) and not any(self._asker.redacts(part) for part in _strings(sheet))
        return _shown_sheet(sheet, hidden), text_tab

    async def _edit_sheet(self, text: str, extension: str, sheet: Sheet) -> str | None:
        error: str | None = None
        while True:
            shown, text_tab = self._shown(text, sheet)
            answer = await self._asker.ask(
                {
                    "kind": "edit",
                    "text": _SHEET_TEXT,
                    "initial": text if text_tab else "",
                    "extension": extension,
                    "error": error,
                    "sheet": shown,
                    "text_tab": text_tab,
                }
            )
            if answer is None or (isinstance(answer, str) and text_tab):
                return answer
            if isinstance(answer, str):
                error = "Error: this text holds a value salmon web hides: send the edited cards."
            elif isinstance(answer, list) and all(isinstance(block, EditedBlock) for block in answer):
                edited, refused = _sheet_text(sheet, answer)
                if refused is None:
                    return edited
                error = f"Error: {refused}."
            else:
                error = "Error: send the edited text or cards, or nothing to leave them unchanged."
            click.echo(error)

    async def show_spectrals(self, spectrals_path: str, all_spectral_ids: dict[int, str]) -> None:
        files = sorted(
            entry.name
            for entry in os.scandir(spectrals_path)
            if entry.name.lower().endswith(".png") and entry.is_file(follow_symlinks=False)
        )
        self._asker.show_spectrals(spectrals_path, files)
        await self._asker.ask(
            {
                "kind": "spectrals",
                "text": "Look at the spectrals, then go on.",
                "files": files,
                "tracks": {f"{spectral_id:02d}": name for spectral_id, name in all_spectral_ids.items()},
            }
        )

    async def assume_defaults(self) -> bool:
        return interaction.run_assumes_defaults()
