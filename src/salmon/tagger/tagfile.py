import struct
from typing import Any

import asyncclick as click
from mutagen import File as MutagenFile
from mutagen import dsdiff, dsf, flac, id3, mp3, mp4
from mutagen._vorbis import VCommentDict
from mutagen.id3 import ID3Tags
from mutagen.mp4 import MP4Tags

# The files whose tags are ID3, read and written through TAG_FIELDS["MP3"]: MP3, and DSD's two containers (#919).
ID3_FILES = (mp3.MP3, dsf.DSF, dsdiff.DSDIFF)

TAG_FIELDS = {
    "FLAC": {
        "album": "album",
        "date": "date",
        "upc": "upc",
        "label": "label",
        "catno": "catalognumber",
        "genre": "genre",
        "composer": "composer",
        "conductor": "conductor",
        "remixer": "remixer",
        "tracknumber": "tracknumber",
        "discnumber": "discnumber",
        "tracktotal": "tracktotal",
        "disctotal": "disctotal",
        "artist": "artist",
        "artists": "artists",
        "albumartists": "albumartists",
        "title": "title",
        "replay_gain": "replaygain_track_gain",
        "peak": "replaygain_track_peak",
        "isrc": "isrc",
        "comment": "comment",
        "albumartist": "albumartist",
    },
    "MP3": {
        "album": ["TALB"],
        "date": ["TDRC", "TYER"],
        "label": ["TPUB"],
        "genre": ["TCON"],
        "composer": ["TCOM"],
        "conductor": ["TPE3"],
        "remixer": ["TPE4"],
        "tracknumber": ["TRCK"],  # Special
        "tracktotal": ["TRCK"],
        "discnumber": ["TPOS"],
        "disctotal": ["TPOS"],
        "artist": ["TPE1"],
        "artists": ["TXXX:ARTISTS"],
        "albumartists": ["TXXX:ALBUMARTISTS"],
        "title": ["TIT2"],
        "isrc": ["TSRC"],
        "comment": ["COMM"],
        "albumartist": ["TPE2"],
    },
    "AAC": {
        "album": ["\xa9alb"],
        "date": ["\xa9day"],
        "genre": ["\xa9gen"],
        "composer": ["\xa9wrt"],
        "tracknumber": ["trkn"],
        "tracktotal": ["trkn"],
        "discnumber": ["disk"],
        "disctotal": ["disk"],
        "artist": ["\xa9ART"],
        "title": ["\xa9nam"],
        "comment": ["\xa9cmt"],
        "albumartist": ["aART"],
    },
}


def _salmon_comments(tags: id3.ID3) -> list[Any]:
    """The COMM frames with an empty description, in any language: salmon's comment on an MP3.

    A frame with a description (iTunNORM, iTunSMPB, ID3v1 Comment) belongs to another program and is left alone.
    """
    return [f for f in tags.getall("COMM") if f.desc == ""]


# mutagen fixes up only the first moof when saving tags grows the metadata, which breaks every later fragment:
# https://github.com/quodlibet/mutagen/issues/748 (drop this once it is fixed)
def is_fragmented_mp4(path: str | None) -> bool:
    """Whether the M4A has more than one top-level moof atom.

    Fail closed: no path, no top-level moov atom, or atoms mutagen cannot parse also give True. An OSError
    (the file cannot be read) is not a verdict and propagates.
    """
    if path is None:
        return True
    try:
        with open(path, "rb") as fh:
            names = [atom.name for atom in mp4.Atoms(fh).atoms]
        return b"moov" not in names or names.count(b"moof") > 1
    except (mp4.AtomError, mp4.error, struct.error, EOFError, ValueError):  # not OSError: a read failure is no verdict
        return True


class TagFile:
    mut: flac.FLAC | mp3.MP3 | dsf.DSF | dsdiff.DSDIFF | mp4.MP4 | None

    def __init__(self, filepath: str) -> None:
        super().__setattr__("mut", MutagenFile(filepath))

    def __getattr__(self, attr: str) -> Any:
        mut = self.mut
        if mut is None:
            return None
        try:
            if isinstance(mut, flac.FLAC):
                # A Vorbis comment can repeat a field with the same value (TRACKNUMBER=1 twice); read it once.
                values = list(dict.fromkeys(mut[TAG_FIELDS["FLAC"][attr]]))
                if attr in {"artist", "artists", "albumartists", "remixer", "genre"}:
                    return values
                return "; ".join(values) or None
            elif isinstance(mut, ID3_FILES):
                if attr == "comment":
                    return self._mp3_comment()
                field = TAG_FIELDS["MP3"][attr][0]
                if field.startswith("TXXX:") and isinstance(mut.tags, ID3Tags):
                    return _txxx_values(mut.tags, field)
                return self.parse_tag(attr, "MP3")
            elif isinstance(mut, mp4.MP4):
                tag = self.parse_tag(attr, "AAC")
                return tag
        except KeyError:
            return None
        return None

    def _mp3_comment(self) -> str | None:
        tags = self.mut.tags if self.mut is not None else None
        if not isinstance(tags, id3.ID3):
            return None
        values = [str(text) for frame in _salmon_comments(tags) for text in frame.text]
        return "; ".join(values) or None

    def parse_tag(self, attr: str, format: str) -> Any:
        """Parse a tag value from MP3 or AAC format.

        Args:
            attr: The attribute name to parse (e.g., 'artist', 'tracknumber').
            format: The format type ('MP3' or 'AAC').

        Returns:
            The parsed tag value, or None if not found.
        """
        mut = self.mut
        if mut is None:
            return None
        raw_tags = mut.tags
        if raw_tags is None:
            return None
        # Verify tags type based on format
        if not isinstance(raw_tags, (ID3Tags, MP4Tags)):
            return None
        tags: ID3Tags | MP4Tags = raw_tags
        fields = TAG_FIELDS[format][attr]
        for field in fields:
            try:
                if attr in {"tracknumber", "tracktotal", "discnumber", "disctotal"}:
                    try:
                        # MP3: ID3 frames have .text attribute
                        frame = tags[field]
                        val = str(frame.text[0])
                        if "number" in attr:
                            return val.split("/")[0]
                        # "3" alone holds no total.
                        return val.split("/")[1] if "/" in val else None
                    except (AttributeError, KeyError):
                        # AAC: MP4 keeps (number, total) as ints, 0 for none; return text, as FLAC and MP3 do (#908).
                        tag_val = tags[field]
                        number, total = tag_val[0]
                        value = number if "number" in attr else total
                        return str(value) if value else None
                try:
                    if attr in {"artist", "artists", "albumartists", "remixer", "genre"}:
                        try:
                            # MP3: ID3 frames have .text attribute
                            frame = tags[field]
                            return list(frame.text) or []
                        except AttributeError:
                            # AAC: MP4 tags are lists directly
                            tag_val = tags[field]
                            return list(tag_val) or []
                    try:
                        # MP3: ID3 frames have .text attribute
                        frame = tags[field]
                        return "; ".join(frame.text) or None
                    except AttributeError:
                        # AAC: MP4 tags are lists directly
                        tag_val = tags[field]
                        return tag_val[0] or None
                except TypeError:
                    # Handle ID3TimeStamp which has get_text() method
                    frame = tags[field]
                    return frame.text[0].get_text()
            except KeyError:
                pass
        return None

    def __setattr__(self, key: str, value: Any) -> None:
        mut = self.mut
        if mut is None:
            super().__setattr__(key, value)
            return
        try:
            if isinstance(mut, flac.FLAC):
                # A FLAC may have no Vorbis comment block at all: it gets one, as an MP3 gets an ID3 tag.
                if mut.tags is None:
                    mut.add_tags()
                raw_tags = mut.tags
                if isinstance(raw_tags, VCommentDict):
                    # Vorbis comment names are case-insensitive; the spec recommends uppercase.
                    # Mutagen keeps the case it is given, so a lowercase map name would replace ARTIST with artist.
                    raw_tags[TAG_FIELDS["FLAC"][key].upper()] = value
            elif isinstance(mut, ID3_FILES):
                self.set_mp3_tag(key, value)
            elif isinstance(mut, mp4.MP4):
                self.set_aac_tag(key, value)
        except KeyError:
            super().__setattr__(key, value)

    def set_mp3_tag(self, key: str, value: Any) -> None:
        mut = self.mut
        if mut is None or not isinstance(mut, ID3_FILES):
            return
        if mut.tags is None:
            # add_tags, not ID3(): a DSF's or DSDIFF's tag has a save of its own, and a plain ID3 would be written at
            # the start of the file, before its header.
            mut.add_tags()
        tags = mut.tags
        if not isinstance(tags, id3.ID3):
            return
        if key in {"tracknumber", "discnumber"}:
            tag_key = TAG_FIELDS["MP3"][key][0]
            try:
                _, total = tags[tag_key].text[0].split("/")
                value = f"{value}/{total}"
            except (ValueError, KeyError, AttributeError):
                pass
            frame = getattr(id3, tag_key)(text=value)
            tags.delall(tag_key)
            tags.add(frame)
        elif key in {"tracktotal", "disctotal"}:
            tag_key = TAG_FIELDS["MP3"][key][0]
            try:
                track, _ = tags[tag_key].text[0].split("/")
            except ValueError:
                track = tags[tag_key].text[0]
            except (KeyError, AttributeError):  # Well fuck...
                return
            frame = getattr(id3, tag_key)(text=f"{track}/{value}")
            tags.delall(tag_key)
            tags.add(frame)
        elif key == "comment":
            for stale in _salmon_comments(tags):
                tags.delall(stale.HashKey)
            tags.add(id3.COMM(text=value))
        else:
            try:
                tag_key, desc = TAG_FIELDS["MP3"][key][0].split(":")
                # A TXXX description is case-sensitive in the frame's key, so a stale "artists" frame would
                # sit next to the new "ARTISTS" one.
                for stale in [f for f in tags.getall(tag_key) if f.desc.lower() == desc.lower()]:
                    tags.delall(stale.HashKey)
                frame = getattr(id3, tag_key)(encoding=3, desc=desc, text=value)
                tags.add(frame)
            except ValueError:
                tag_key = TAG_FIELDS["MP3"][key][0]
                frame = getattr(id3, tag_key)(text=value)
                tags.delall(tag_key)
                tags.add(frame)

    def set_aac_tag(self, key: str, value: Any) -> None:
        mut = self.mut
        if mut is None or not isinstance(mut, mp4.MP4):
            return
        tag_key = TAG_FIELDS["AAC"][key][0]
        # A QuickTime-brand file may have no tags at all: it gets them, only for a tag M4A has a field for.
        if mut.tags is None:
            mut.add_tags()
        tags = mut.tags
        if not isinstance(tags, MP4Tags):
            return
        if key in {"tracknumber", "discnumber"}:
            try:
                _, total = tags[tag_key][0]
            except (ValueError, KeyError):
                total = 0
            try:
                tags[tag_key] = [(int(value), int(total))]
            except ValueError as e:
                click.secho("Can't have non-numeric AAC number tags, sorry!")
                raise e
        elif key in {"tracktotal", "disctotal"}:
            try:
                track, _ = tags[tag_key][0]
            except (ValueError, KeyError):  # fack
                return
            try:
                tags[tag_key] = [(int(track), int(value))]
            except ValueError as e:
                click.secho("Can't have non-numeric AAC number tags, sorry!")
                raise e
        else:
            tags[tag_key] = value

    def has_field(self, key: str) -> bool:
        """Whether this file's format has a field for the TAG_FIELDS key (it may hold no value for it)."""
        mut = self.mut
        if isinstance(mut, flac.FLAC):
            return key in TAG_FIELDS["FLAC"]
        if isinstance(mut, ID3_FILES):
            return key in TAG_FIELDS["MP3"]
        if isinstance(mut, mp4.MP4):
            return key in TAG_FIELDS["AAC"]
        return False

    def remove(self, key: str) -> None:
        """Remove a tag by its TAG_FIELDS key. An unmapped key, or a file without tags, is a no-op."""
        mut = self.mut
        if mut is None:
            return
        try:
            if isinstance(mut, flac.FLAC):
                raw_tags = mut.tags
                if raw_tags is not None and isinstance(raw_tags, VCommentDict):
                    name = TAG_FIELDS["FLAC"][key]
                    if name in raw_tags:  # Vorbis comment names are case-insensitive
                        del raw_tags[name]
            elif isinstance(mut, ID3_FILES):
                tags = mut.tags
                if not isinstance(tags, id3.ID3):
                    return
                if key == "comment":
                    for stale in _salmon_comments(tags):
                        tags.delall(stale.HashKey)
                    return
                for field in TAG_FIELDS["MP3"][key]:
                    if ":" in field:
                        frame_type, desc = field.split(":", 1)
                        for stale in [f for f in tags.getall(frame_type) if f.desc.lower() == desc.lower()]:
                            tags.delall(stale.HashKey)
                    else:
                        tags.delall(field)
            elif isinstance(mut, mp4.MP4):
                tags = mut.tags
                if tags is None:
                    return
                for field in TAG_FIELDS["AAC"][key]:
                    if field in tags:
                        del tags[field]
        except KeyError:
            return

    def save(self) -> bool:
        """Write the tags. False when the file was left as it is (no tags object, or a fragmented M4A)."""
        mut = self.mut
        if mut is None:
            return False
        if isinstance(mut, mp4.MP4) and is_fragmented_mp4(mut.filename):
            click.secho(
                f"Left {mut.filename}'s tags as they are: it is a fragmented M4A, "
                "and writing tags to one can break its audio.",
                fg="yellow",
            )
            return False
        if isinstance(mut, mp4.MP4) and mut.tags is None:  # mutagen writes nothing without a tags object
            return False
        mut.save()
        return True


def _txxx_values(tags: ID3Tags, field: str) -> list[str] | None:
    """A TXXX field's values from every case of its description, as players read it and set_mp3_tag replaces it."""
    desc = field.split(":", 1)[1].lower()
    return [value for frame in tags.getall("TXXX") if frame.desc.lower() == desc for value in frame.text] or None
