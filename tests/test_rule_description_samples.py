"""Every variable a description template gets holds something in one of `salmon descgen --sample`'s samples (#1287).

The samples are how a template's author sees all their template can write: a field added to a description's data
(uploader/description_context.py) and filled by no sample is one they can't preview. Fill it in
uploader/description_samples.py. `options` is the user's own config, not the samples', and is not checked.
"""

from typing import Any

from helpers.description_fields import fields_of, template_objects

from salmon.constants import ARTIST_IMPORTANCES
from salmon.uploader.description_samples import SAMPLES, sample_contexts, sample_group

# The user's [upload.description] settings, given as they are.
USERS_OWN = {"UploadDescription"}


def _holds(value: object) -> bool:
    """Whether a field holds something: false is a value, none, "" and an empty list are not."""
    return value is not None and value != "" and not (isinstance(value, list | tuple) and not value)


def _filled(value: object, found: dict[str, set[str]]) -> None:
    """Add to found, by class name, every field of value, and of the objects in it, that holds something."""
    names = fields_of(type(value))
    if names is None:
        if isinstance(value, list | tuple):
            for item in value:
                _filled(item, found)
        return
    if type(value).__name__ in USERS_OWN:
        return
    for name in names:
        field: Any = getattr(value, name)
        if _holds(field):
            found.setdefault(type(value).__name__, set()).add(name)
        _filled(field, found)


def test_every_field_a_template_gets_is_filled_by_a_sample() -> None:
    found: dict[str, set[str]] = {}
    for context in sample_contexts().values():
        _filled(context, found)
    every = {
        f"{name}.{field}" for name, fields in template_objects().items() if name not in USERS_OWN for field in fields
    }
    filled = {f"{name}.{field}" for name, fields in found.items() for field in fields}
    assert sorted(every - filled) == [], (
        "Filled by no sample of salmon descgen --sample: fill each in uploader/description_samples.py, so a "
        "template's author can see it."
    )


def test_there_is_a_sample_of_each_description() -> None:
    assert set(sample_contexts()) == set(SAMPLES) == {"group", "torrent", "encode", "hybrid", "dsd"}


def test_the_group_sample_credits_every_role() -> None:
    group = sample_group()
    credited = {credit.role for credit in group.release.artists} | {
        credit.role for line in group.tracks for credit in line.credits
    }
    assert credited == set(ARTIST_IMPORTANCES)
