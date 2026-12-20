"""The objects a description template gets (ADR 0011): each one reachable from GroupDescription's and
TorrentDescription's fields, with its field names."""

import dataclasses
import typing

import msgspec

from salmon.uploader.description_context import GroupDescription, TorrentDescription


def fields_of(cls: object) -> list[str] | None:
    """The field names of a dataclass, NamedTuple or msgspec Struct; None for any other type."""
    if dataclasses.is_dataclass(cls):
        return [field.name for field in dataclasses.fields(cls)]
    if isinstance(cls, type) and issubclass(cls, tuple) and hasattr(cls, "_fields"):
        return list(cls._fields)  # pyright: ignore[reportAttributeAccessIssue]
    if isinstance(cls, type) and issubclass(cls, msgspec.Struct):
        return list(cls.__struct_fields__)
    return None


def template_objects(roots: tuple[type, ...] = (GroupDescription, TorrentDescription)) -> dict[str, list[str]]:
    """Each object reachable from the roots' fields, by its class name, with its field names."""
    found: dict[str, list[str]] = {}
    todo: list[object] = list(roots)
    while todo:
        cls = todo.pop()
        names = fields_of(cls)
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
