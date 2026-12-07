"""Comparing the user's CD rip with the logs of a group's CD FLACs before an upload, within a request cap (#1228).

The decisions are ``salmon.uploader.log_dupes``'s; this module reads the album, fetches the logs, prints and asks.
"""

import os

import asyncclick as click

from salmon.checks.logs import parse_log
from salmon.common.files import is_apple_double
from salmon.errors import LogCheckSkipped
from salmon.uploader.log_dupes import Rip, rip_from_cambia


def read_album_rip(path: str) -> tuple[Rip, int] | None:
    """The album's rip, from every rip log under it, and its number of FLAC files; None when no log is read.

    A .log cambia can't read (another program's) is left out, with one line.
    """
    responses = []
    flacs = 0
    for root, _folders, files in os.walk(path):
        for name in sorted(files):
            lower = name.lower()
            if is_apple_double(name):
                continue
            if lower.endswith(".flac"):
                flacs += 1
            elif lower.endswith(".log"):
                try:
                    responses.append(parse_log(os.path.join(root, name)))
                except (LogCheckSkipped, OSError) as err:
                    click.secho(f"Left out of the rip log comparison: {err}", fg="yellow")
    rip = rip_from_cambia(responses)
    return None if rip is None else (rip, flacs)
