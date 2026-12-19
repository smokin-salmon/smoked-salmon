"""The approval report a tracker wants for a hybrid WEB torrent: one whose files differ in bit depth or sample rate.

Which trackers want it is their TagRules' hybrid_web_report. The note says the store delivers the release that way
and lists the torrent's files by resolution; it goes in the lossy master approval report, before the user's own
comment when the release is a lossy master too, so a torrent gets one report.
"""

from collections.abc import Mapping
from typing import Any

import asyncclick as click

from salmon.tagger.audio_info import gather_audio_info, is_hybrid
from salmon.trackers.base import TagRules

HEAD = "Hybrid WEB release: the store delivers it at more than one bit depth or sample rate. This torrent's files:"


def wants_hybrid_note(rules: TagRules, source: str | None) -> bool:
    """Whether the tracker wants the note for a hybrid torrent of this media: whether one is, its files say."""
    return rules.hybrid_web_report and source == "WEB"


def hybrid_web_note(rules: TagRules, source: str | None, audio_info: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The note for the approval report of a torrent of these files, or None when the tracker wants none for it."""
    if not wants_hybrid_note(rules, source) or not is_hybrid(audio_info):
        return None
    groups: dict[tuple[int, int], list[str]] = {}
    for name, info in audio_info.items():
        groups.setdefault((info["precision"] or 0, info["sample rate"]), []).append(name)
    lines = [HEAD]
    for (bits, rate), names in sorted(groups.items(), reverse=True):
        resolution = f"{bits} bit / {rate / 1000:g} kHz" if bits else f"{rate / 1000:g} kHz"
        lines.append(f"{resolution}: {', '.join(sorted(names))}")
    return "\n".join(lines)


def folder_hybrid_note(rules: TagRules, source: str | None, path: str) -> str | None:
    """hybrid_web_note for the folder's own files, read only for a tracker that wants the note and a WEB source.

    Raises:
        UploadError: The folder has no audio file, or one that cannot be read.
    """
    if not wants_hybrid_note(rules, source):
        return None
    return hybrid_web_note(rules, source, gather_audio_info(path))


def approval_comment(note: str | None, lossy_comment: str | None) -> str:
    """The approval report's comment: the note, then the user's lossy master comment, each when there is one."""
    return "\n\n".join(part for part in (note, lossy_comment) if part)


def say_held_note(note: str | None) -> None:
    """Print a torrent's note for the report the user files by hand, when it has one: they chose to report the lossy
    master once its spectrals are up, so its note waits for that report rather than going in one of its own now."""
    if note:
        click.secho(
            "Its files differ in bit depth or sample rate: put this in the report you file by hand:", fg="yellow"
        )
        click.echo(note)
