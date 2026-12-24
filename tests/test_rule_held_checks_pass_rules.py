"""Every check of what an edition holds is given the tracker's rules (#1300).

Without them a 24-bit FLAC at any rate counts as the same format: the group question and the uploads after it would
disagree, and a duplicate, or a skipped upload, is what comes of that. DIC's rules are given too: they say nothing.
"""

import ast
from pathlib import Path

SOURCE = Path(__file__).parents[1] / "src" / "salmon"
CHECKS = {
    "held_in_group",
    "edition_holdings",
    "held_formats",
    "held_sources",
    "holdings_for_turn",
    "_held_conversions",
    "choose_source_flac",
    "source_flac_to_cite",
}


def _calls_without_rules(source: str) -> list[tuple[int, str]]:
    return [
        (node.lineno, name)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and (name := getattr(node.func, "id", getattr(node.func, "attr", ""))) in CHECKS
        and not any(keyword.arg == "rules" for keyword in node.keywords)
    ]


def test_every_call_of_a_held_check_passes_the_trackers_rules() -> None:
    missing = [
        f"{path.relative_to(SOURCE)}:{line}: {name}"
        for path in sorted(SOURCE.rglob("*.py"))
        for line, name in _calls_without_rules(path.read_text(encoding="utf-8"))
    ]

    assert not missing, "Pass rules= (the tracker's TAG_RULES) to these calls:\n" + "\n".join(missing)


def test_a_call_without_rules_is_found() -> None:
    calls = "held_in_group(group, release)\nx.held_formats(a, b, rules=r)"

    assert _calls_without_rules(calls) == [(1, "held_in_group")]
