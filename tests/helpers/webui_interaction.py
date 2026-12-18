"""Helpers of tests/test_webui_interaction.py that other test modules use too."""

from collections.abc import Iterable
from typing import Any


class Browser:
    """Answers each question from a script, and keeps what it was asked.

    `hidden` are the texts its secret filter masks: a string holding one is changed on its way to it.
    """

    def __init__(self, answers: list[Any], hidden: Iterable[str] = ()) -> None:
        self.answers = list(answers)
        self.hidden = list(hidden)
        self.questions: list[dict[str, Any]] = []

    async def ask(self, question: dict[str, Any]) -> Any:
        self.questions.append(question)
        return self.answers.pop(0)

    def show_spectrals(self, folder: str, files: list[str]) -> None:
        pass

    def redacts(self, text: str) -> bool:
        return any(secret in text for secret in self.hidden)
