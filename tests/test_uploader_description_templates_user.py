"""The user's description templates (upload.description.templates_dir, ADR 0011): a file named like one of salmon's
replaces it, the footer and notes stay salmon's, and a template that fails stops the upload before anything is sent.

The upload runs against the local fake tracker of helpers.uploader_dry_run and a fake image host, never a real one.
"""

import copy
import os
import re
from collections.abc import Callable
from functools import partial
from pathlib import Path

import anyio
import pytest
from helpers.conversion_descriptions import conversion_description, more_info
from helpers.uploader_dry_run import METADATA, _album, _run_up, _track
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see the end-to-end tests)
)

from salmon import cfg, interaction
from salmon.config.validations import UploadDescription
from salmon.uploader.description import tracklist_description, try_user_templates, upload_footer, with_notes
from salmon.uploader.description_context import TracklistLine
from salmon.uploader.description_templates import DescriptionTemplateError, check_templates
from salmon.uploader.spectrals import make_spectral_bbcode

QOBUZ = "https://www.qobuz.com/album/-/x"
LINES = [TracklistLine("01", "One", None, 60), TracklistLine("02", "Two", None, 65)]

Write = Callable[[str, str], Path]


@pytest.fixture
def templates(tmp_path, monkeypatch) -> Write:
    """Make a folder the user's templates folder; the function writes a template into it."""
    folder = tmp_path / "templates"
    folder.mkdir()
    monkeypatch.setattr(cfg.upload.description, "templates_dir", str(folder))

    def write(name: str, text: str) -> Path:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    return write


def test_a_users_group_template_replaces_salmons(templates) -> None:
    templates(
        "group_description.bbcode.j2", "{{ release.title }}:{% for track in tracks %} {{ track.title }}{% endfor %}"
    )

    assert tracklist_description(LINES, None, [], metadata={"title": "Album"}) == "Album: One Two"


def test_the_footer_follows_a_users_torrent_template_and_the_notes_go_above(templates) -> None:
    templates("torrent_description.bbcode.j2", "Mine")

    assert with_notes(conversion_description(None), "My notes") == f"My notes\n\nMine{upload_footer()}"


def test_a_users_links_template_writes_the_links_of_salmons_descriptions(templates) -> None:
    templates(
        "links.bbcode.j2",
        "{% macro source_links(links, options) %}{% for to in links %}<{{ to.name }}>{% endfor %}{% endmacro %}",
    )

    assert more_info([QOBUZ]) == "<Qobuz>"
    assert tracklist_description(LINES, None, [QOBUZ]).endswith("[b]More info:[/b] <Qobuz>")


def test_a_users_spectrals_template_writes_the_spectrals_added_after_an_upload(templates) -> None:
    templates("spectrals.bbcode.j2", "{% macro spectral_images(spectrals) %}{{ spectrals|length }} shown{% endmacro %}")

    assert make_spectral_bbcode({1: "01 - one.flac"}, {1: ["https://images.test/1.png"]}) == "1 shown"


def test_a_users_template_includes_their_own_and_imports_salmons(templates) -> None:
    templates("heading.j2", "My tracklist\n")
    templates(
        "group_description.bbcode.j2",
        '{% from "links.bbcode.j2" import source_links %}{% include "heading.j2" %}{{ source_links(links, options) }}',
    )

    # An included file's last newline is dropped, as a template's own is.
    assert tracklist_description(LINES, None, [QOBUZ]) == f"My tracklist{more_info([QOBUZ])}"


def test_without_a_folder_nothing_is_checked(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.description, "templates_dir", "")

    check_templates()


def test_a_folder_that_is_not_there_stops_the_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.description, "templates_dir", str(tmp_path / "gone"))

    with pytest.raises(DescriptionTemplateError, match="is not a folder"):
        check_templates()


def test_a_template_that_does_not_compile_is_named_with_its_line(templates) -> None:
    # A partial too: it is read only when another template includes it.
    partial_template = templates("partial.j2", "One\n{% if %}\n")

    with pytest.raises(DescriptionTemplateError, match=f"{partial_template}:2: "):
        check_templates()


@pytest.mark.parametrize(
    ("name", "macros", "refusal"),
    [
        ("links.bbcode.j2", "{% macro link(to, options) %}{% endmacro %}", "has no macro source_links"),
        ("spectrals.bbcode.j2", "", "has no macro spectral_images"),
        ("spectrals.bbcode.j2", "{% macro spectral_images() %}{% endmacro %}", "takes 0 argument"),
        ("spectrals.bbcode.j2", '{% set spectral_images = "mine" %}', "spectral_images is not a macro"),
    ],
)
def test_a_copy_that_drops_or_changes_a_macro_salmon_uses_stops_the_run(templates, name, macros, refusal) -> None:
    # spectral_images is called after the upload, where no trial reaches it.
    templates(name, macros)

    with pytest.raises(DescriptionTemplateError, match=f"{name}.* {refusal}"):
        check_templates()


def test_spectrals_added_after_an_upload_name_a_macro_that_takes_fewer_arguments(templates) -> None:
    # As it is called, too: the file may have changed since the run started.
    templates("spectrals.bbcode.j2", "{% macro spectral_images() %}{% endmacro %}")

    with pytest.raises(DescriptionTemplateError, match="spectral_images takes 0 argument"):
        make_spectral_bbcode({1: "01 - one.flac"}, {1: ["https://images.test/1.png"]})


def test_a_linked_subfolder_is_checked_once(templates, tmp_path) -> None:
    # The loader follows a link: the check does too, and a link back up the folder is not walked again and again.
    heading = templates("heading.j2", "My tracklist")
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "broken.j2").write_text("{% if %}")
    (heading.parent / "linked").symlink_to(shared, target_is_directory=True)
    (heading.parent / "linked" / "back").symlink_to(heading.parent, target_is_directory=True)

    # Named by the one way in: walked again through "back", it would be found first as linked/back/linked/broken.j2.
    with pytest.raises(DescriptionTemplateError, match=re.escape(f"{heading.parent}/linked/broken.j2:1: ")):
        check_templates()


def test_a_partial_in_a_subfolder_is_checked_and_included(templates) -> None:
    templates("partials/heading.j2", "My tracklist")
    templates("group_description.bbcode.j2", '{% include "partials/heading.j2" %}')
    assert tracklist_description(LINES, None, []) == "My tracklist"

    broken = templates("partials/deeper/broken.j2", "{% if %}")
    with pytest.raises(DescriptionTemplateError, match=f"{broken}:1: "):
        check_templates()


def test_a_template_that_is_not_text_is_named(templates) -> None:
    template = templates("group_description.bbcode.j2", "")
    template.write_bytes(b"\xff\xfe Tracklist")

    with pytest.raises(DescriptionTemplateError, match=f"could not read {template}"):
        check_templates()


def test_a_misspelt_variable_is_named_with_its_line(templates) -> None:
    template = templates("group_description.bbcode.j2", "Tracklist\n{{ relase.title }}\n")

    with pytest.raises(DescriptionTemplateError, match=f"{template}:2: 'relase' is undefined"):
        tracklist_description(LINES, None, [])


def test_the_sandbox_refuses_what_lies_behind_the_variables(templates) -> None:
    templates("group_description.bbcode.j2", "{{ options.__class__.__init__.__globals__ }}")

    with pytest.raises(DescriptionTemplateError):
        tracklist_description(LINES, None, [])


def _try_templates() -> None:
    track_data = {"01. one.flac": _track(1, "One")}
    anyio.run(partial(try_user_templates, track_data, copy.deepcopy(METADATA), False, None))


def test_a_template_fixed_after_it_failed_is_tried_again(templates, monkeypatch) -> None:
    # The fix is two imports down: the template and the one it imports are unchanged, and hold what they imported.
    templates("torrent_description.bbcode.j2", '{% from "helper.j2" import shown %}{{ shown(spectrals[0]) }}')
    templates(
        "helper.j2", '{% from "mine.j2" import name %}{% macro shown(spectral) %}{{ name(spectral) }}{% endmacro %}'
    )
    partial_template = templates("mine.j2", "{% macro name(spectral) %}{{ spectral.nmae }}{% endmacro %}")
    asked: list[str] = []

    async def confirm(question: str, **_kw) -> bool:
        asked.append(question)
        partial_template.write_text("{% macro name(spectral) %}{{ spectral.name }}{% endmacro %}")
        # Rewritten within the same second, the file would look unchanged to the template's cache.
        later = partial_template.stat().st_mtime + 2
        os.utime(partial_template, (later, later))
        return len(asked) == 1  # Once: a fix that goes unseen fails the test, rather than asking forever.

    monkeypatch.setattr(interaction, "confirm", confirm)

    _try_templates()

    assert len(asked) == 1 and "try it again" in asked[0]


def test_a_retry_checks_the_folder_again(templates, monkeypatch) -> None:
    # The fix mends the torrent template, and breaks the spectrals macro, which no trial render calls.
    template = templates("torrent_description.bbcode.j2", "{{ nope }}")
    asked: list[str] = []

    async def confirm(question: str, **_kw) -> bool:
        asked.append(question)
        template.write_text("Mine")
        templates("spectrals.bbcode.j2", "")
        return len(asked) == 1

    monkeypatch.setattr(interaction, "confirm", confirm)

    with pytest.raises(DescriptionTemplateError, match="has no macro spectral_images"):
        _try_templates()
    assert len(asked) == 2


@pytest.mark.parametrize("defaults", [True, False], ids=["-yyy", "no"])
def test_a_template_that_fails_stops_the_upload(templates, monkeypatch, defaults) -> None:
    # With its error, as a user's script's failure stops it: a salmon web job fails with what went wrong.
    templates("group_description.bbcode.j2", "{{ nope }}")
    asked: list[str] = []

    async def confirm(question: str, **_kw) -> bool:
        asked.append(question)
        return False

    monkeypatch.setattr(interaction, "confirm", confirm)

    with interaction.assuming_defaults(defaults), pytest.raises(DescriptionTemplateError, match="'nope' is undefined"):
        _try_templates()
    assert len(asked) == (0 if defaults else 1)


@pytest.mark.parametrize(
    "branch",
    [
        "spectrals",
        "lossy_comment",
        'conversion and conversion.kind == "transcode" and conversion.with_source',
        'conversion and conversion.kind == "transcode" and not conversion.with_source',
        'conversion and conversion.kind == "downconversion" and conversion.with_source',
        'conversion and conversion.kind == "downconversion" and not conversion.with_source',
    ],
)
def test_the_trial_reaches_each_form_of_the_torrent_description(templates, branch) -> None:
    templates("torrent_description.bbcode.j2", f"{{% if {branch} %}}{{{{ nope }}}}{{% endif %}}")

    with interaction.assuming_defaults(), pytest.raises(DescriptionTemplateError, match="'nope' is undefined"):
        _try_templates()


def test_salmons_templates_are_not_tried(monkeypatch) -> None:
    monkeypatch.setattr(cfg.upload.description, "templates_dir", "")
    monkeypatch.setattr("salmon.uploader.description._trial_descriptions", pytest.fail)

    _try_templates()


@pytest.mark.parametrize(
    ("given", "refused"), [("templates", True), ("~/templates", False), ("/config/templates", False), ("", False)]
)
def test_the_folder_is_a_full_path(given, refused) -> None:
    if refused:
        with pytest.raises(ValueError, match="full path"):
            UploadDescription(templates_dir=given)
    else:
        assert UploadDescription(templates_dir=given).templates_dir == os.path.expanduser(given)


def _upload_with(templates: Write, tmp_path: Path, monkeypatch, template: str):
    templates("torrent_description.bbcode.j2", template)
    torrents = tmp_path / "torrents"
    torrents.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(tmp_path))
    monkeypatch.setattr(cfg.directory, "tmp_dir", None)
    monkeypatch.setattr(cfg.directory, "library_dirs", [])
    return _run_up(monkeypatch, _album(tmp_path / "Album"), torrents)


@pytest.mark.usefixtures("image_uploads")
def test_an_upload_sends_the_users_torrent_description(templates, tmp_path, monkeypatch) -> None:
    run = _upload_with(templates, tmp_path, monkeypatch, "Mine: {{ release.title }}")

    assert run.result.exit_code == 0, run.result.output
    descriptions = [value for request in run.tracker.sent for name, value in request.fields if name == "release_desc"]
    assert descriptions
    assert all(value.endswith(upload_footer()) for value in descriptions)
    assert f"Mine: Album{upload_footer()}" in descriptions


@pytest.mark.parametrize("template", ["{{ nope }}", "{% if %}"], ids=["misspelt", "does not compile"])
def test_an_upload_whose_template_fails_sends_nothing(
    templates,
    tmp_path,
    monkeypatch,
    image_uploads,  # noqa: F811 (the fixture imported above)
    template,
) -> None:
    run = _upload_with(templates, tmp_path, monkeypatch, template)

    # One that doesn't compile stops the run as it starts; a misspelt variable after the review, which -yyy ends.
    said = f"{run.result.output}{run.result.exception or ''}"
    assert "torrent_description.bbcode.j2:1: " in said, said
    assert not run.tracker.not_gets()
    assert not image_uploads
