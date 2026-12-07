"""Which files of the album folder a cross-upload takes: the source torrent's, and only those (#1232).

The new torrent is made from the source torrent's file list, not from the whole folder. A file the torrent doesn't
list (an origin.yaml kept for archival, say) is left out of it, of its conversions and of any copy of the folder salmon
makes, and is never moved, changed or deleted. One that salmon reads from the whole folder refuses the release, as
it could change what is sent: an audio file (the track data) or a log (the log check and the log upload).

``decide`` makes every decision, each with its reason, from what it is given; ``read_folder`` reads the folder for
it. A new rule (#1026's ``._`` files the source lists, say) is one more check in ``decide``.
"""

import os
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from salmon.checks.tag_rules import in_torrent_path
from salmon.common.constants import AUDIO_EXTENSIONS
from salmon.common.files import is_apple_double
from salmon.containment import is_within

# The differences a refusal names, then how many more.
_SHOWN = 3


class Verdict(Enum):
    """What happens to a file of the album folder, or to one the torrent lists."""

    KEPT = "kept"  # In the new torrent
    LEFT_OUT = "left out"  # In nothing the run makes, and left where it is
    LINK_OUT = "a link out of the album folder"  # Refused
    DIFFERS = "not the torrent's"  # Refused: missing, of another size, or one salmon would read
    TOO_LONG = "too long"  # Refused: its path in the torrent is over TARGET's limit


@dataclass(frozen=True)
class SourceFiles:
    """The source torrent's files, the only ones a cross-upload takes from the album folder.

    Attributes:
        paths: By path in the folder as written on disk ("CD1/01.flac").
        tracker: Whose torrent it is, as its name is shown: "OPS".
    """

    paths: frozenset[str]
    tracker: str


@dataclass(frozen=True)
class Found:
    """What the album folder holds at a path.

    Attributes:
        size: A file's size; None for anything else (a folder).
        links_out: It is a link out of the album folder; its size is not read.
    """

    size: int | None
    links_out: bool = False


@dataclass(frozen=True)
class Decision:
    """One file's fate, and why.

    Attributes:
        path: By path in the album folder as it is written on disk; a listed file that is not there, as the torrent
            lists it.
        reason: Short; a refusal's is worded as the refusal names it.
    """

    path: str
    verdict: Verdict
    reason: str


@dataclass(frozen=True)
class FolderFiles:
    """Every decision about an album folder's files, and what follows from them."""

    decisions: tuple[Decision, ...]
    max_path_length: int

    @property
    def kept(self) -> tuple[str, ...]:
        """The torrent's files, by path in the folder: the only ones the run takes from it."""
        return tuple(sorted(d.path for d in self.decisions if d.verdict is Verdict.KEPT))

    @property
    def left_out(self) -> tuple[str, ...]:
        """The files the torrent doesn't list that the run leaves where they are, by path in the folder."""
        return tuple(sorted(d.path for d in self.decisions if d.verdict is Verdict.LEFT_OUT))

    def refusal(self, folder: Path, target: str) -> str | None:
        """Why the release cannot go, as the cross-upload says it; None when it can.

        A link out of the folder is named alone. Then the first differences from the torrent, and only once there are
        none, the paths over TARGET's limit.

        Args:
            target: TARGET's name, as its limit is named.
        """
        if link := next((d for d in self.decisions if d.verdict is Verdict.LINK_OUT), None):
            return link.reason
        differences = [d.reason for d in self.decisions if d.verdict is Verdict.DIFFERS]
        if differences:
            more = f" (and {len(differences) - _SHOWN} more)" if len(differences) > _SHOWN else ""
            return f"the files at {folder} are not the torrent's: {'; '.join(differences[:_SHOWN])}{more}"
        if too_long := [d for d in self.decisions if d.verdict is Verdict.TOO_LONG]:
            return f"{len(too_long)} path(s) are longer than {target}'s {self.max_path_length} characters"
        return None


def decide(
    listed: Mapping[str, int], found: Mapping[str, Found], *, folder_name: str, max_path_length: int
) -> FolderFiles:
    """Decide what happens to each file of the album folder, and to each one the torrent lists that it lacks.

    A folder's entry that is no file and no link out gets no decision: it is only where files are.

    Args:
        listed: The torrent's files, by path in its folder (NFC), with their sizes.
        found: What the folder holds, by path in it as written on disk (read_folder).
        folder_name: The album folder's name, the first part of each path in the torrent.
        max_path_length: TARGET's longest path in a torrent, the folder's name included.
    """
    decisions: list[Decision] = []
    matched: set[str] = set()
    # The names written as the torrent lists them (NFC) first: of two spellings of a listed name, that one is its file.
    for path in sorted(found, key=lambda path: (unicodedata.normalize("NFC", path) != path, path)):
        entry = found[path]
        name = unicodedata.normalize("NFC", path)
        if entry.links_out:
            if name in listed:
                matched.add(name)
            decisions.append(Decision(path, Verdict.LINK_OUT, f"{path} is a link out of the album folder"))
        elif entry.size is None:
            continue
        elif name in listed and name not in matched:
            matched.add(name)
            decisions.append(_listed(path, name, entry.size, listed[name], folder_name, max_path_length))
        elif _read_by_salmon(path):
            reason = f"not in the torrent: {path} (an audio or log file salmon would read)"
            decisions.append(Decision(path, Verdict.DIFFERS, reason))
        else:
            decisions.append(Decision(path, Verdict.LEFT_OUT, "not in the torrent, and salmon does not read it"))
    decisions += [Decision(name, Verdict.DIFFERS, f"missing {name}") for name in listed if name not in matched]
    return FolderFiles(tuple(decisions), max_path_length)


def _listed(path: str, name: str, size: int, listed_size: int, folder_name: str, limit: int) -> Decision:
    """The decision about a file the torrent lists, found at path (name, as the torrent lists it)."""
    if size != listed_size:
        return Decision(path, Verdict.DIFFERS, f"{name} is {size} bytes, not {listed_size}")
    # As the torrent writes it: the spelling on disk, which a cross-upload does not normalize.
    if len(written := in_torrent_path(folder_name, path)) > limit:
        return Decision(path, Verdict.TOO_LONG, f"{written} is longer than {limit} characters")
    return Decision(path, Verdict.KEPT, "in the torrent")


def _read_by_salmon(path: str) -> bool:
    """Whether salmon reads a file of this name from the whole folder: an audio file, as get_audio_files takes one
    (the track data), or a log in any case, as the log check and the log upload do. Never a macOS metadata file.

    The converters' check for lossy files takes the torrent's files only: a lossy one left out is never read."""
    name = os.path.basename(path)
    return name.lower().endswith((*AUDIO_EXTENSIONS, ".log")) and not is_apple_double(name)


def read_folder(folder: Path) -> dict[str, Found]:
    """What the album folder holds, for decide: each entry below it by its path there, as written on disk.

    A link to a folder is not followed, as Path.rglob does not.
    """
    found: dict[str, Found] = {}
    for entry in sorted(folder.rglob("*")):
        path = entry.relative_to(folder).as_posix()
        if not is_within(str(entry.resolve()), str(folder)):
            found[path] = Found(None, links_out=True)
        else:
            found[path] = Found(entry.stat().st_size if entry.is_file() else None)
    return found


def left_out_note(left_out: Sequence[str], *, of: str, not_in: str) -> str | None:
    """The plan's line naming the files left out, the first three of them; None for none.

    Args:
        of: What they are left out of: "the new torrent".
        not_in: Whose file list they are not in: "OPS's".
    """
    if not left_out:
        return None
    return f"left out of {of} (not in {not_in}): {_named(left_out)}"


def _named(names: Sequence[str]) -> str:
    """The first three names, then how many more: "a, b, c and 2 more"."""
    more = f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else ""
    return ", ".join(names[:_SHOWN]) + more


def foreign_refusal(
    conversion: str, folder: str, files: SourceFiles, uploaded_for: frozenset[str] | None = None
) -> str | None:
    """Why a conversion cannot go up for the source torrent; None when it can.

    One this run uploaded for the torrent's files goes again, with whatever pre_torrent added. One it uploaded for
    another torrent of the folder, which lists other files, does not: it seeds that upload. Any other (found on disk,
    made by `salmon up` from the whole album, say, or made by this run and not uploaded) goes unless it holds files
    the torrent doesn't list, which its torrent would take. Each is left as it is.

    Args:
        conversion: Its name, as the run says it: "MP3 V0".
        folder: The conversion folder.
        files: The source torrent's files. Audio and hidden files are not compared: a conversion's audio has names
            of its own, and torf puts no hidden file in a torrent. Empty ones are: torf leaves them out only when run
            from the folder's parent (torf 4.3 tests the path relative to it).
        uploaded_for: The source torrent's files this run uploaded it for; None: it has not.
    """
    if uploaded_for == files.paths:
        return None
    if uploaded_for is not None:
        return (
            f"Not uploading {conversion}: this run uploaded {folder} for another {files.tracker} torrent, which lists "
            "other files; it seeds that upload, and is left as it is."
        )
    foreign = []
    # As torf walks it, following links to folders, so the check sees every file the torrent would take. torf takes
    # every name that is not a folder, a broken link included, which it then fails to read: that one is named too.
    for root, dirs, names in os.walk(folder, followlinks=True):
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        for name in names:
            path = Path(root, name).relative_to(folder).as_posix()
            if name.startswith(".") or path.lower().endswith(tuple(AUDIO_EXTENSIONS)) or path in files.paths:
                continue
            foreign.append(path)
    foreign.sort()
    if not foreign:
        return None
    return (
        f"Not uploading {conversion}: {folder} holds {_named(foreign)} that {files.tracker}'s torrent does not list; "
        "remove them, or the folder so salmon makes it again."
    )
