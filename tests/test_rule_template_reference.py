"""Every variable a description template gets is in docs/description-templates.md (ADR 0011).

Users write templates against that page: a field added to a description's data and left out of it is one they can't
find, and one renamed there and not in the code is a template that stops. Each object has a "### Name" section listing
its fields, and each built-in template a user may replace is named on the page.
"""

import re
from pathlib import Path

from helpers.description_fields import template_objects

from salmon.uploader.description_templates import BUILT_IN

DOC = Path(__file__).resolve().parents[1] / "docs" / "description-templates.md"


def _sections(text: str) -> dict[str, str]:
    """The page's "### Name" sections, by name."""
    parts = re.split(r"^### (\w+)\s*$", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_every_object_and_field_a_template_gets_is_documented() -> None:
    sections = _sections(DOC.read_text(encoding="utf-8"))
    missing = [
        f"{name}.{field}" if name in sections else f"{name} (no '### {name}' section)"
        for name, fields in sorted(template_objects().items())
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
