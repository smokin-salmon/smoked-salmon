"""Every `AudioResampler` is made with `threads=1` (#1323).

One that converts otherwise starts a pool of threads, about one per CPU, which ends only when the garbage collector
frees the resampler, not when the file is closed. Over a few hundred files the process runs out of threads, and
cambia, which starts its own next, ends it. The walk reads every call of `AudioResampler` in `src/salmon`. What it
cannot see: the class bound to another name.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "salmon"


def resampler_calls(source: str) -> list[tuple[int, bool]]:
    """The (line, whether it passes `threads=1`) of each `AudioResampler(...)` call."""
    found: list[tuple[int, bool]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name != "AudioResampler":
            continue
        single = any(
            keyword.arg == "threads" and isinstance(keyword.value, ast.Constant) and keyword.value.value == 1
            for keyword in node.keywords
        )
        found.append((node.lineno, single))
    return sorted(found)


def test_every_resampler_in_salmon_uses_one_thread() -> None:
    calls = [
        (path.relative_to(SRC).as_posix(), line, single)
        for path in sorted(SRC.rglob("*.py"))
        for line, single in resampler_calls(path.read_text(encoding="utf-8"))
    ]
    assert calls, "no AudioResampler call found in src/salmon: has the class been renamed?"
    found = [f"src/salmon/{file}:{line}" for file, line, single in calls if not single]
    assert found == [], (
        "pass threads=1 to AudioResampler: its threads outlive the file until the garbage collector runs (#1323):\n"
        + "\n".join(found)
    )


def test_the_walk_finds_resampler_calls() -> None:
    source = """
av.AudioResampler(format="s16", threads=1)
av.audio.resampler.AudioResampler(format="s16")
AudioResampler(threads=0)
AudioResampler(threads=count)
resampler.resample(frame)
"""
    assert resampler_calls(source) == [(2, True), (3, False), (4, False), (5, False)]
