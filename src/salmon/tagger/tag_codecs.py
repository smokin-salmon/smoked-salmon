"""Every tag of a FLAC, MP3 or DSD file as (key, value) lines, and the edited lines written back (#1259).

A FLAC's lines are its Vorbis comments, keys as stored. An MP3's or a DSD's are its ID3 frames under the key mutagen
files them by: ``TIT2``, ``TXXX:<description>``, ``COMM:<description>:<language>``, ``USLT:<description>:<language>``,
``WXXX:<description>``, and a URL frame's id (``WOAR``) with one line per URL. A text frame or a comment gives one line
per value.

What the form can't write back as it was is fixed: shown, never written. Pictures, binary and paired frames, and any
tag whose key or value a text line would change (a control character, a description holding ``=``). A key with one
fixed value is fixed whole, so writing its other values can never drop that one.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from mutagen import File as MutagenFile
from mutagen import flac, id3
from mutagen._vorbis import is_valid_key

from salmon.sheet import key_problem, quoted
from salmon.tagger.tagfile import ID3_FILES, TAG_FIELDS

Format = Literal["FLAC", "ID3"]
# (key, value) lines, in order.
Editable = tuple[tuple[str, str], ...]

# Vorbis comments that hold a picture: never edited as text.
_PICTURE_COMMENTS = frozenset({"METADATA_BLOCK_PICTURE", "COVERART"})
# What an ID3 timestamp frame takes (mutagen drops anything else when it saves).
# mutagen reads a time after a space and writes one given after a T or a space.
_TIMESTAMP = re.compile(r"\d{4}(-\d\d(-\d\d([T ]\d\d(:\d\d(:\d\d)?)?)?)?)?")
# The ID3v2.3 frames mutagen turns into v2.4 ones when it reads a file: one written would be gone on the next read.
_V23_ONLY = {"TYER": "TDRC", "TDAT": "TDRC", "TIME": "TDRC", "TRDA": "TDRC", "TORY": "TDOR", "IPLS": "TIPL"}
_V23_ONLY_NO_V24 = frozenset({"TSIZ"})
# The picture types a file usually holds (ID3 and FLAC number them alike).
_PICTURE_TYPES = {0: "other picture", 1: "file icon", 3: "front cover", 4: "back cover", 5: "leaflet", 6: "media"}
_LANGUAGE = re.compile(r"[A-Za-z]{3}")
# The longest key a fixed line shows.
_LABEL = 60
# The names the ID3 legend gives; any other frame is named by its mutagen docstring.
_FRAME_NAMES = {
    "TIT2": "title",
    "TPE1": "artist",
    "TPE2": "album artist",
    "TALB": "album",
    "TDRC": "date",
    "TCON": "genre",
    "TCOM": "composer",
    "TPE3": "conductor",
    "TPE4": "remixer",
    "TRCK": "track number",
    "TPOS": "disc number",
    "TPUB": "label",
    "TSRC": "ISRC",
    "TXXX": "custom text",
    "COMM": "comment",
    "USLT": "lyrics",
    "WXXX": "custom URL",
}
_REQUIRED = {"FLAC": ("TITLE", "ARTIST", "ALBUM", "TRACKNUMBER"), "ID3": ("TIT2", "TPE1", "TALB", "TRCK")}
_COMPOSER = {"FLAC": "COMPOSER", "ID3": "TCOM"}
# The album fields the upload form is built from, and their tags (ID3 has no catalogue number frame of salmon's).
_UPLOAD_FORM = {
    "FLAC": {
        "ALBUM": "album",
        "ALBUMARTIST": "albumartist",
        "DATE": "date",
        "LABEL": "label",
        "CATALOGNUMBER": "catno",
        "GENRE": "genre",
        "COMMENT": "comment",
    },
    "ID3": {"TALB": "album", "TPE2": "albumartist", "TDRC": "date", "TPUB": "label", "TCON": "genre"},
}


@dataclass(frozen=True)
class FileTags:
    """One file's tags as the form shows them."""

    format: Format
    # The tags the form edits.
    editable: Editable
    # What it shows but never writes: (label, summary).
    fixed: tuple[tuple[str, str], ...]
    # The normal keys of its fixed tags: a value typed under one would replace what the form can't show.
    locked: frozenset[str] = frozenset()


def normal_key(format: Format, key: str) -> str:
    """The key as two lines are compared: a Vorbis comment name ignores case."""
    return key.upper() if format == "FLAC" else key


def grouped(format: Format, tags: Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    """The values of each key, in order, under its normal key."""
    values: dict[str, list[str]] = {}
    for key, value in tags:
        values.setdefault(normal_key(format, key), []).append(value)
    return values


def _writable_value(value: str) -> bool:
    """Whether a text line gives the value back as it is: no control character but tab, LF and CR."""
    return not any((ord(char) < 0x20 and char not in "\t\n\r") or ord(char) == 0x7F for char in value)


def _kb(size: int) -> str:
    return f"{max(1, round(size / 1024))} KB"


def _picture_type(number: int) -> str:
    return _PICTURE_TYPES.get(int(number), f"picture type {int(number)}")


def _fixed_label(key: str) -> str:
    """A key as a fixed line shows it: on one line, with no ": " (the sheet splits a fixed line there) and short."""
    shown = "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in key).replace(": ", ":")
    return shown if len(shown) <= _LABEL else f"{shown[: _LABEL - 3]}..."


def _split_fixed(
    format: Format, lines: list[tuple[str, str, str | None]]
) -> tuple[Editable, list[tuple[str, str]], frozenset[str]]:
    """(key, value, why fixed or None) lines into the editable, the fixed and the fixed keys, a key with one fixed value
    fixed whole."""
    locked = frozenset(normal_key(format, key) for key, _, summary in lines if summary is not None)
    editable = tuple((key, value) for key, value, _ in lines if normal_key(format, key) not in locked)
    fixed = [
        (_fixed_label(key), summary if summary is not None else quoted(value))
        for key, value, summary in lines
        if normal_key(format, key) in locked
    ]
    return editable, fixed, locked


def _flac_tags(mut: flac.FLAC) -> FileTags:
    lines: list[tuple[str, str, str | None]] = []
    for key, value in mut.tags if isinstance(mut.tags, flac.VCFLACDict) else []:
        if key.upper() in _PICTURE_COMMENTS:
            lines.append((key, value, f"picture in a comment, {_kb(len(value))}"))
        elif key_problem(key) or not is_valid_key(key) or not _writable_value(value):
            lines.append((key, value, quoted(value)))
        else:
            lines.append((key, value, None))
    editable, fixed, locked = _split_fixed("FLAC", lines)
    for picture in mut.pictures:
        size = f"{picture.width}x{picture.height}, " if picture.width and picture.height else ""
        fixed.append(("picture", f"{_picture_type(picture.type)}, {picture.mime}, {size}{_kb(len(picture.data))}"))
    return FileTags("FLAC", editable, tuple(fixed), locked)


# A frame is classified by its class, never narrowed with isinstance: mutagen declares a frame's fields at runtime, so
# a narrowed frame would hide them from the type checker.


def _id3_form_key(frame: Any) -> str | None:
    """The key an editable frame is shown under, or None for a frame the form never edits."""
    frame_id = frame.FrameID
    if frame_id in ("TXXX", "WXXX"):
        return frame.HashKey
    if frame_id in ("COMM", "USLT"):
        return None if ":" in frame.desc else frame.HashKey
    if issubclass(type(frame), id3.TextFrame | id3.UrlFrame):
        return frame_id
    return None


def _id3_values(frame: Any) -> list[str]:
    if issubclass(type(frame), id3.UrlFrame):
        return [frame.url]
    if frame.FrameID == "USLT":
        return [frame.text]
    return [str(text) for text in frame.text]


def _id3_summary(frame: Any) -> str:
    if frame.FrameID == "APIC":
        return f"{_picture_type(frame.type)}, {frame.mime}, {_kb(len(frame.data))}"
    if issubclass(type(frame), id3.PairedTextFrame):
        return quoted(", ".join(f"{role}: {name}" for role, name in frame.people))
    try:
        # mutagen's own short form of a frame.
        return quoted(frame._pprint())
    except Exception:
        return "binary"


def _id3_tags(mut: Any) -> FileTags:
    lines: list[tuple[str, str, str | None]] = []
    for frame in (mut.tags or {}).values():
        key = _id3_form_key(frame)
        if key is None:
            # A PRIV frame's HashKey holds its binary data: its owner names it.
            label = f"PRIV:{frame.owner}" if frame.FrameID == "PRIV" else frame.HashKey
            lines.append((label, "", _id3_summary(frame)))
            continue
        for value in _id3_values(frame):
            unwritable = key_problem(key) or not _writable_value(value)
            lines.append((key, value, quoted(value) if unwritable else None))
    editable, fixed, locked = _split_fixed("ID3", lines)
    return FileTags("ID3", editable, tuple(fixed), locked)


def read_file_tags(path: str) -> FileTags | None:
    """Every tag of the file, or None for a file that is neither a FLAC nor an MP3 or a DSD (an M4A)."""
    mut = MutagenFile(path)
    if isinstance(mut, flac.FLAC):
        return _flac_tags(mut)
    if isinstance(mut, ID3_FILES):
        return _id3_tags(mut)
    return None


def _changed_keys(format: Format, before: Editable, after: Editable) -> set[str]:
    old, new = grouped(format, before), grouped(format, after)
    return {key for key in old.keys() | new.keys() if old.get(key, []) != new.get(key, [])}


def _write_flac(mut: flac.FLAC, changed: set[str], after: Editable) -> None:
    if not isinstance(mut.tags, flac.VCFLACDict):
        mut.add_tags()
    tags = mut.tags
    assert isinstance(tags, flac.VCFLACDict)
    for key in changed:
        if key in tags:
            del tags[key]
    for key, value in after:
        if key.upper() in changed:
            tags.append((key, value))


def _id3_frames(key: str, values: list[str]) -> list[Any]:
    """New frames holding a key's values, text in UTF-8."""
    frame_id, _, desc = key.partition(":")
    utf8 = id3.Encoding.UTF8
    if frame_id == "TXXX":
        return [id3.TXXX(encoding=utf8, desc=desc, text=values)]
    if frame_id in ("COMM", "USLT"):
        desc, _, lang = desc.rpartition(":")
        if frame_id == "COMM":
            return [id3.COMM(encoding=utf8, desc=desc, lang=lang, text=values)]
        return [id3.USLT(encoding=utf8, desc=desc, lang=lang, text=value) for value in values]
    if frame_id == "WXXX":
        return [id3.WXXX(encoding=utf8, desc=desc, url=value) for value in values]
    frame_class = id3.Frames[frame_id]
    if issubclass(frame_class, id3.UrlFrame):
        return [frame_class(url=value) for value in values]
    return [frame_class(encoding=utf8, text=values)]


def _write_id3(mut: Any, changed: set[str], after: Editable) -> None:
    if mut.tags is None:
        mut.add_tags()
    tags = mut.tags
    assert isinstance(tags, id3.ID3Tags)
    for hash_key in list(tags.keys()):
        if _id3_form_key(tags[hash_key]) in changed:
            del tags[hash_key]
    for key, values in grouped("ID3", after).items():
        if key in changed:
            for frame in _id3_frames(key, values):
                tags.add(frame)


def write_file_tags(path: str, before: FileTags, after: Editable) -> None:
    """Write `after` over the editable tags `before` read: only the keys whose values changed, nothing else.

    Nothing is written when no value changed. A write that fails raises what mutagen raised.
    """
    changed = _changed_keys(before.format, before.editable, after)
    if not changed:
        return
    mut = MutagenFile(path)
    if before.format == "FLAC" and isinstance(mut, flac.FLAC):
        _write_flac(mut, changed, after)
    elif before.format == "ID3" and isinstance(mut, ID3_FILES):
        _write_id3(mut, changed, after)
    else:
        raise ValueError(f"{path} is no longer a {before.format} file")
    mut.save()


def _id3_key_error(key: str) -> str | None:
    frame_id, colon, desc = key.partition(":")
    frame_class = id3.Frames.get(frame_id)
    if frame_class is None:
        return f"{frame_id} is not an ID3 frame"
    if (v24 := _V23_ONLY.get(frame_id)) is not None:
        return f"{frame_id} is an ID3v2.3 frame, which salmon reads as {v24}: write {v24}"
    if frame_id in _V23_ONLY_NO_V24:
        return f"{frame_id} is an ID3v2.3 frame that ID3v2.4 dropped"
    if frame_id in ("TXXX", "WXXX"):
        return None if colon else f"{frame_id} takes a name: {frame_id}:<name>"
    if frame_id in ("COMM", "USLT"):
        name, _, lang = desc.rpartition(":")
        if not colon or ":" in name or not _LANGUAGE.fullmatch(lang) or not desc.count(":"):
            return f"{frame_id} is written {frame_id}:<name>:<language>, the language in three letters (eng)"
        return None
    if issubclass(frame_class, id3.TextFrame | id3.UrlFrame):
        return f"{frame_id} takes no name after it" if colon else None
    return f"{frame_id} can't be edited here"


def key_error(format: Format, key: str) -> str | None:
    """Why the format can't hold `key` as typed in the form, if it can't."""
    if format == "FLAC":
        if not is_valid_key(key):
            return "a Vorbis comment name takes ASCII letters, digits and punctuation but = and ~"
        if key.upper() in _PICTURE_COMMENTS:
            return "pictures can't be edited here"
        return None
    return _id3_key_error(key)


def _url_error(key: str, values: list[str]) -> str | None:
    if len(set(values)) < len(values):
        return f"{key} holds each URL once"
    if "" in values:
        return f"{key} can't be empty: delete the line to remove the tag"
    for value in values:
        try:
            value.encode("latin-1")
        except UnicodeEncodeError:
            # ID3 keeps a URL in Latin-1: mutagen would fail on saving the file.
            return f"{key} holds a character a URL frame can't, outside Latin-1: '{quoted(value)}'"
    return None


def value_error(format: Format, key: str, values: list[str]) -> str | None:
    """Why the format can't hold these values of `key`, if it can't: the file would not give them back as they are."""
    if any(not _writable_value(value) for value in values):
        return f"{key} holds a control character, which salmon doesn't write"
    if format != "ID3":
        return None
    frame_id = key.partition(":")[0]
    frame_class = id3.Frames.get(frame_id)
    if frame_id in ("USLT", "WXXX") and len(values) > 1:
        return f"{key} holds one value"
    if frame_class is not None and issubclass(frame_class, id3.UrlFrame):
        return _url_error(key, values)
    # mutagen drops an empty value of a text frame, or the frame: USLT holds one text, kept as it is.
    if frame_id != "USLT" and "" in values:
        return f"{key} can't be empty in an MP3: delete the line to remove the tag"
    if frame_class is not None and issubclass(frame_class, id3.TimeStampTextFrame):
        wrong = next((value for value in values if not _TIMESTAMP.fullmatch(value)), None)
        if wrong is not None:
            return f"{key} takes a date like 2021 or 2021-05-14, not '{quoted(wrong)}'"
    return None


def _salmon_ranks() -> dict[str, dict[str, int]]:
    # Imported here: salmon.tagger.tags imports this package's modules.
    from salmon.tagger.tags import TAG_PRINT_ORDER

    ranks: dict[str, dict[str, int]] = {"FLAC": {}, "ID3": {}}
    for rank, field in enumerate(TAG_PRINT_ORDER):
        if field in TAG_FIELDS["FLAC"]:
            ranks["FLAC"].setdefault(TAG_FIELDS["FLAC"][field].upper(), rank)
        for frame in TAG_FIELDS["MP3"].get(field, []):
            ranks["ID3"].setdefault(frame, rank)
    return ranks


def salmon_rank(format: Format, key: str) -> int | None:
    """The key's place in the order salmon prints its tags, or None for a key salmon never writes."""
    ranks = _salmon_ranks()[format]
    if format == "ID3" and key.startswith("COMM::"):
        # salmon's comment is the one with no description, in any language.
        return ranks["COMM"]
    if format == "ID3" and key == "COMM":
        return None
    return ranks.get(normal_key(format, key))


def is_salmon_key(format: Format, key: str) -> bool:
    """Whether salmon writes this key (it is among TAG_FIELDS' for the format)."""
    return salmon_rank(format, key) is not None


def required_keys(format: Format, *, classical: bool) -> tuple[str, ...]:
    """The normal keys every file must keep: the tags check_required_tags looks for."""
    return (*_REQUIRED[format], _COMPOSER[format]) if classical else _REQUIRED[format]


def upload_form_field(format: Format, key: str) -> str | None:
    """The album field of the upload form `key` holds (collect_album_data's name), if it holds one."""
    if format == "ID3" and key.startswith("COMM::"):
        return "comment"
    return _UPLOAD_FORM[format].get(normal_key(format, key))


def legend(keys: Iterable[str]) -> str:
    """The names of the ID3 frames among `keys`, each once, in order: "TIT2 title, TPE1 artist"."""
    names: dict[str, str] = {}
    for key in keys:
        frame_id = key.partition(":")[0]
        frame_class = id3.Frames.get(frame_id)
        if frame_id in names or frame_class is None:
            continue
        doc = (frame_class.__doc__ or frame_id).strip().splitlines()[0]
        names[frame_id] = _FRAME_NAMES.get(frame_id, doc.lower())
    return ", ".join(f"{frame_id} {name}" for frame_id, name in names.items())
