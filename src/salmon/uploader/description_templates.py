"""Writes a description from its template: the user's, in upload.description.templates_dir, or salmon's own, in
salmon/data/templates (ADR 0011). What it says is decided before, in description_context and description; the template
only lays it out, in BBCode."""

import os
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from salmon import cfg
from salmon.common.strings import clock
from salmon.errors import UploadError
from salmon.uploader.description_context import format_tracklist_artists, khz

if TYPE_CHECKING:
    from jinja2 import Environment

TEMPLATES = Path(__file__).resolve().parent.parent / "data" / "templates"
GROUP_TEMPLATE = "group_description.bbcode.j2"
TORRENT_TEMPLATE = "torrent_description.bbcode.j2"
LINKS_TEMPLATE = "links.bbcode.j2"
SPECTRALS_TEMPLATE = "spectrals.bbcode.j2"
# The templates a file of the user's may replace, by its name.
BUILT_IN = (GROUP_TEMPLATE, TORRENT_TEMPLATE, LINKS_TEMPLATE, SPECTRALS_TEMPLATE)
# The macros salmon's templates import, and salmon calls (spectral_images, after an upload), with the arguments they
# are given: a user's copy keeps them, taking at least as many.
MACROS = {
    LINKS_TEMPLATE: {"link": ("to", "options"), "source_links": ("links", "options")},
    SPECTRALS_TEMPLATE: {"spectral_images": ("spectrals",)},
}


class DescriptionTemplateError(UploadError):
    """A template could not be read, compiled or rendered. The message names its file and line where it can."""


def _templates_dir() -> str:
    return cfg.upload.description.templates_dir


def _new_environment(templates_dir: str) -> "Environment":
    # Imported here, not on import: jinja2 is slow to import, and `salmon --help` loads none of it
    # (tests/test_cli_startup.py).
    from jinja2 import FileSystemLoader, StrictUndefined
    from jinja2.sandbox import SandboxedEnvironment

    # The user's folder first: a file in it named like a built-in replaces it, also where another template imports it.
    search_path = [templates_dir, TEMPLATES] if templates_dir else [TEMPLATES]
    environment = SandboxedEnvironment(
        loader=FileSystemLoader(search_path),
        autoescape=False,  # BBCode, not HTML: a "&" or "<" in a title is written as it is.
        undefined=StrictUndefined,  # A misspelt name stops the template, rather than writing nothing.
        trim_blocks=True,
        lstrip_blocks=True,
    )
    environment.filters.update(clock=clock, khz=khz, artist_names=format_tracklist_artists)
    return environment


@cache
def _environment(templates_dir: str) -> "Environment":
    """The environment every render shares, and what it has read."""
    return _new_environment(templates_dir)


# An environment of one context's own, set by templates_read_anew: None, the shared one.
_own_environment: ContextVar["Environment | None"] = ContextVar("own_template_environment", default=None)


def _current_environment() -> "Environment":
    own = _own_environment.get()
    return own if own is not None else _environment(_templates_dir())


@contextmanager
def templates_read_anew() -> Iterator[None]:
    """Within it, the templates are read anew from their files, by an environment of this context's own (a salmon web
    job's): what every other render shares, an upload's beside it, keeps what it read (see read_templates_again)."""
    token = _own_environment.set(_new_environment(_templates_dir()))
    try:
        yield
    finally:
        _own_environment.reset(token)


def read_templates_again() -> None:
    """Forget every template read so far, so that the next render reads each file anew.

    jinja2 reads again a template whose file changed when it is loaded, but not what an unchanged template imported:
    a fix two imports down would go unseen until the run ends.
    """
    _environment.cache_clear()


def _where(error: Exception) -> str:
    """The template file and line an error was raised at, as "file:line: "; "" when no template's frame is known."""
    from jinja2 import TemplateSyntaxError

    if isinstance(error, TemplateSyntaxError) and error.filename:
        return f"{error.filename}:{error.lineno}: "
    # jinja2 rewrites the traceback of an error a template raised so that its frames are the templates' own lines.
    frames = [frame for frame in traceback.extract_tb(error.__traceback__) if frame.filename.endswith(".j2")]
    return f"{frames[-1].filename}:{frames[-1].lineno}: " if frames else ""


@contextmanager
def _reported(template: str) -> Iterator[None]:
    """Raise a template's error as DescriptionTemplateError, naming the template and line, or the template salmon was
    reading (by its name, as salmon looks it up) when no line is known."""
    from jinja2 import TemplateError

    try:
        yield
    except DescriptionTemplateError:
        raise
    except TemplateError as e:
        raise DescriptionTemplateError(f"Description template error: {_where(e)}{e.message or e}") from e
    except (OSError, UnicodeDecodeError) as e:  # A file that can't be read, or isn't text.
        raise DescriptionTemplateError(f"Description template error: could not read {template}: {e}") from e
    except Exception as e:  # A filter given what it can't take, say: the template's fault all the same.
        where = _where(e)
        if not where:
            raise
        raise DescriptionTemplateError(f"Description template error: {where}{type(e).__name__}: {e}") from e


def check_templates() -> None:
    """Check that the user's templates, if upload.description.templates_dir is set, are there and compile, and that a
    copy of links.bbcode.j2 or spectrals.bbcode.j2 keeps its macros, before a run reads or sends anything. A misspelt
    variable shows only when a template renders: see description.try_user_templates.

    Raises:
        DescriptionTemplateError: The folder can't be read, or a template in it does not compile, naming its line,
            or lacks a macro salmon uses.
    """
    templates_dir = _templates_dir()
    if not templates_dir:
        return
    if not os.path.isdir(templates_dir):
        raise DescriptionTemplateError(f"upload.description.templates_dir: {templates_dir} is not a folder.")
    environment = _current_environment()
    names = _template_names(templates_dir)
    for name in names:
        with _reported(os.path.join(templates_dir, name)):
            environment.get_template(name)
    for template, macros in MACROS.items():
        if template in names:
            for macro, arguments in macros.items():
                _macro_of(template, macro, arguments)


def _template_names(templates_dir: str) -> list[str]:
    """Every template of the folder and its subfolders, the user's partials too (one is read only when another
    includes it), by the name a template gives it: its path in the folder, with "/".

    A linked subfolder is walked too, as the loader follows the link, once: a folder reached again (a link to one
    above it, say) is not walked again.

    Raises:
        DescriptionTemplateError: A folder can't be listed.
    """

    def unreadable(error: OSError) -> None:
        raise DescriptionTemplateError(f"upload.description.templates_dir: could not list {error.filename}: {error}")

    names: list[str] = []
    walked = {os.path.realpath(templates_dir)}
    for folder, folders, files in os.walk(templates_dir, onerror=unreadable, followlinks=True):
        # Pruned in place, so that os.walk goes into each real folder once.
        folders[:] = [name for name in folders if _first_visit(os.path.join(folder, name), walked)]
        names += [
            os.path.relpath(os.path.join(folder, name), templates_dir).replace(os.sep, "/")
            for name in files
            if name.endswith(".j2")
        ]
    return sorted(names)


def _first_visit(folder: str, walked: set[str]) -> bool:
    """Whether folder, by its real path, is not in walked yet; it is added."""
    real = os.path.realpath(folder)
    if real in walked:
        return False
    walked.add(real)
    return True


def render(template: str, context: Any) -> str:
    """What the template writes from context, a description_context dataclass, each of its fields a variable.

    Raises:
        DescriptionTemplateError: The template failed, naming its line.
    """
    variables = {field.name: getattr(context, field.name) for field in fields(context)}
    with _reported(template):
        return _current_environment().get_template(template).render(variables)


def _macro_of(template: str, name: str, arguments: tuple[str, ...] = ()) -> Any:
    """A macro of one of the templates, to call from Python with these arguments, as they are named in salmon's.

    Raises:
        DescriptionTemplateError: The template failed, or has no such macro, or one that takes fewer arguments (a
            user's copy that dropped or changed it).
    """
    from jinja2.runtime import Macro

    with _reported(template):
        macro = getattr(_current_environment().get_template(template).module, name, None)
    keep = f"keep it, taking ({', '.join(arguments)}), in your copy (docs/description-templates.md)."
    if macro is None:
        raise DescriptionTemplateError(f"Description template error: {template} has no macro {name}: {keep}")
    if not isinstance(macro, Macro):  # A {% set %} of that name, say.
        raise DescriptionTemplateError(f"Description template error: {template}'s {name} is not a macro: {keep}")
    if len(macro.arguments) < len(arguments) and not macro.catch_varargs:
        raise DescriptionTemplateError(
            f"Description template error: {template}'s macro {name} takes {len(macro.arguments)} argument(s), and "
            f"salmon gives {len(arguments)}: {keep}"
        )
    return macro


def _macro(template: str, name: str, *arguments: Any) -> str:
    """What a macro of one of the templates writes, called from Python. Its arguments are checked before the call (a
    copy that takes fewer would raise a bare TypeError, maybe after the upload, for spectral_images)."""
    macro = _macro_of(template, name, MACROS[template][name])
    with _reported(template):
        return macro(*arguments)


def render_links(links: Any, options: Any) -> str:
    """The links as the descriptions list them (links.bbcode.j2's source_links)."""
    return _macro(LINKS_TEMPLATE, "source_links", links, options)


def render_spectrals(spectrals: Any) -> str:
    """The spectrals as the torrent description writes them (spectrals.bbcode.j2's spectral_images)."""
    return _macro(SPECTRALS_TEMPLATE, "spectral_images", spectrals)
