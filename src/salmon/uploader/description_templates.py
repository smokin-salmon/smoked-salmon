"""Writes a description from its template, in salmon/data/templates. What it says is decided before, in
description_context and description; the template only lays it out, in BBCode."""

from dataclasses import fields
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from salmon.uploader.description_context import clock, format_tracklist_artists, khz

if TYPE_CHECKING:
    from jinja2 import Environment

TEMPLATES = Path(__file__).resolve().parent.parent / "data" / "templates"
GROUP_TEMPLATE = "group_description.bbcode.j2"
TORRENT_TEMPLATE = "torrent_description.bbcode.j2"
LINKS_TEMPLATE = "links.bbcode.j2"
SPECTRALS_TEMPLATE = "spectrals.bbcode.j2"


@cache
def _environment() -> "Environment":
    # Imported here, not on import: jinja2 is slow to import, and `salmon --help` loads none of it
    # (tests/test_cli_startup.py).
    from jinja2 import FileSystemLoader, StrictUndefined
    from jinja2.sandbox import SandboxedEnvironment

    environment = SandboxedEnvironment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=False,  # BBCode, not HTML: a "&" or "<" in a title is written as it is.
        undefined=StrictUndefined,  # A misspelt name stops the template, rather than writing nothing.
        trim_blocks=True,
        lstrip_blocks=True,
    )
    environment.filters.update(clock=clock, khz=khz, artist_names=format_tracklist_artists)
    return environment


def render(template: str, context: Any) -> str:
    """What the template writes from context, a description_context dataclass, each of its fields a variable."""
    variables = {field.name: getattr(context, field.name) for field in fields(context)}
    return _environment().get_template(template).render(variables)


def _macro(template: str, name: str) -> Any:
    """A macro of one of the templates, to call from Python."""
    return getattr(_environment().get_template(template).module, name)


def render_links(links: Any, options: Any) -> str:
    """The links as the descriptions list them (links.bbcode.j2's source_links)."""
    return _macro(LINKS_TEMPLATE, "source_links")(links, options)


def render_spectrals(spectrals: Any) -> str:
    """The spectrals as the torrent description writes them (spectrals.bbcode.j2's spectral_images)."""
    return _macro(SPECTRALS_TEMPLATE, "spectral_images")(spectrals)
