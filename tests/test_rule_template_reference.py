"""Every variable a description template gets is in docs/description-templates.md (ADR 0011).

Users write templates against that page: a field added to a description's data and left out of it is one they can't
find, and one renamed there and not in the code is a template that stops. Each object has a "### Name" section listing
its fields, and each built-in template a user may replace is named on the page.
"""

import dataclasses
import re
import typing
from pathlib import Path

import msgspec

from salmon.uploader.description_context import GroupDescription, TorrentDescription
from salmon.uploader.description_templates import BUILT_IN

DOC = Path(__file__).resolve().parents[1] / "docs" / "description-templates.md"


def _fields(cls: object) -> list[str] | None:
    """The field names of a dataclass, NamedTuple or msgspec Struct; None for any other type."""
    if dataclasses.is_dataclass(cls):
        return [field.name for field in dataclasses.fields(cls)]
    if isinstance(cls, type) and issubclass(cls, tuple) and hasattr(cls, "_fields"):
        return list(cls._fields)  # pyright: ignore[reportAttributeAccessIssue]
    if isinstance(cls, type) and issubclass(cls, msgspec.Struct):
        return list(cls.__struct_fields__)
    return None


def _objects(roots: tuple[type, ...]) -> dict[str, list[str]]:
    """Each object reachable from the roots' fields, by its class name, with its field names."""
    found: dict[str, list[str]] = {}
    todo: list[object] = list(roots)
    while todo:
        cls = todo.pop()
        names = _fields(cls)
        if names is None or not isinstance(cls, type) or cls.__name__ in found:
            continue
        found[cls.__name__] = names
        for hint in typing.get_type_hints(cls).values():
            todo.extend([hint, *_inner(hint)])
    return found


def _inner(hint: object) -> list[object]:
    """The types a hint names: tuple[Credit, ...] and Audio | None name Credit and Audio."""
    inner: list[object] = []
    for argument in typing.get_args(hint):
        inner.extend([argument, *_inner(argument)])
    return inner


def _sections(text: str) -> dict[str, str]:
    """The page's "### Name" sections, by name."""
    parts = re.split(r"^### (\w+)\s*$", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_every_object_and_field_a_template_gets_is_documented() -> None:
    sections = _sections(DOC.read_text(encoding="utf-8"))
    missing = [
        f"{name}.{field}" if name in sections else f"{name} (no '### {name}' section)"
        for name, fields in sorted(_objects((GroupDescription, TorrentDescription)).items())
        for field in (fields if name in sections else fields[:1])
        if name not in sections or f"| `{field}` |" not in sections[name]
    ]
    assert not missing, (
        f"Not in {DOC.name}: {', '.join(missing)}. Document each new variable there, in its object's section, as a row "
        "of its table; a renamed one is a breaking change for users' templates (ADR 0011)."
    )


def test_every_template_a_user_may_replace_is_named() -> None:
    text = DOC.read_text(encoding="utf-8")
    assert [name for name in BUILT_IN if f"`{name}`" not in text] == []
