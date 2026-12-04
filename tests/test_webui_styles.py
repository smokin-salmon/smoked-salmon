"""salmon web's text boxes: every kind the pages type into is styled, in all three rules of app.css.

The Search page's Tracks box (`type="number"`) showed as a grey browser-default input because only text and password
were named there.
"""

import re
from pathlib import Path

import pytest

WEBUI = Path(__file__).resolve().parents[1] / "webui" / "src"
NOT_TYPED_INTO = {"checkbox", "radio", "button", "submit", "reset"}
RULES = {
    "base": r"^input\[type='text'\][^{]*\{\s*background",
    "focus": r"^input\[type='text'\]:focus[^{]*\{",
    "16px on a phone": r"^\s+input\[type='text'\][^{]*\{ font-size: 16px",
}


def _typed_kinds() -> set[str]:
    kinds: set[str] = set()
    for page in WEBUI.rglob("*.svelte"):
        kinds.update(re.findall(r"<input\b[^>]*?\btype=\"([a-z]+)\"", page.read_text(encoding="utf-8"), re.DOTALL))
    return kinds - NOT_TYPED_INTO


def test_the_scan_finds_the_number_box() -> None:
    assert {"text", "password", "number"} <= _typed_kinds()


@pytest.mark.parametrize("rule", RULES)
def test_every_typed_input_kind_is_styled(rule: str) -> None:
    css = (WEBUI / "app.css").read_text(encoding="utf-8")
    found = re.search(RULES[rule], css, re.MULTILINE)
    assert found, f"app.css has no {rule} rule for the text boxes: update RULES in this test"
    selector = css[found.start() : css.index("{", found.start())]
    for kind in sorted(_typed_kinds()):
        assert f"input[type='{kind}']" in selector, f"input[type='{kind}'] is missing from app.css' {rule} rule"
