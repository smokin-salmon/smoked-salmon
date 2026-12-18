"""Helpers of tests/test_tagger_tag_review.py that other test modules use too."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from salmon import interaction
from salmon.sheet import Sheet

Answer = str | None | Callable[[str], str | None]


@dataclass
class Edit:
    text: str
    sheet: Sheet | None


@dataclass
class Asked:
    text: str
    default: bool | None
    labels: tuple[str, str] | None


@dataclass
class Recorder:
    """Answers the step's edits and confirms from scripts, and keeps what it was asked."""

    answers: list[Answer] = field(default_factory=list)
    yes: list[bool] = field(default_factory=list)
    # With the script of yes answers used up: answer every other question with its default, or fail.
    defaults: bool = False
    edits: list[Edit] = field(default_factory=list)
    confirms: list[Asked] = field(default_factory=list)

    async def prompt(self, text: str, **kwargs: Any) -> Any:
        if self.defaults:
            return kwargs.get("default")
        raise AssertionError(f"Not asked by the step: {text}")

    async def confirm(
        self, text: str, *, default: bool | None = False, abort: bool = False, labels: tuple[str, str] | None = None
    ) -> bool:
        self.confirms.append(Asked(text, default, labels))
        if not self.yes and self.defaults:
            return bool(default)
        return self.yes.pop(0)

    async def edit(
        self, text: str, *, editor: str | None = None, extension: str = ".txt", sheet: Sheet | None = None
    ) -> str | None:
        self.edits.append(Edit(text, sheet))
        answer = self.answers.pop(0)
        return answer(text) if callable(answer) else answer

    async def show_spectrals(self, spectrals_path: str, all_spectral_ids: dict[int, str]) -> None:
        raise AssertionError("Not asked by the step.")

    async def assume_defaults(self) -> bool:
        return interaction.run_assumes_defaults()
