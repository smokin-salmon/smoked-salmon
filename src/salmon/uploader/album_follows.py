"""The album follows the upload (#1056): out of the folder of a first tracker that refused it, into the next one's.

salmon up renames the album into the first tracker's download_directory before it knows whether that tracker takes
it. When that tracker refuses it before anything is sent (its files, its Do-Not-Upload list, a failed dupe search), no
torrent seeds from that folder. So just before a later tracker's turn, while nothing is up, the album is moved into
that tracker's folder: by a rename, which only one filesystem takes. Across filesystems it stays where it is, salmon
says so, and that tracker's folder is made by link or copy as any other's. Once moved it moves no more: a tracker whose
turn then fails leaves it in its folder.
"""

import os
from dataclasses import dataclass, replace

import asyncclick as click

from salmon import cfg, dryrun, placement
from salmon.common.files import same_folder
from salmon.converter.conversions import carry_conversion
from salmon.uploader.tracker_run import ReleaseToUpload, TrackerRun


@dataclass(frozen=True)
class Unseeded:
    """An album this run renamed into a tracker's folder, from which no torrent seeds yet."""

    folder: str
    tracker: str  # That tracker's name, as the run prints it
    moved: bool = False  # Moved there from the first tracker's folder: it moves no more


def left_unseeded(
    path: str, source_folder: str, original: str | None, code: str, tracker: str, *, refused: bool
) -> Unseeded | None:
    """The album the first tracker refused (`refused`), when the rename made it in that tracker's folder; else None.

    Never the folder the user gave (or its original), which may be seeding already, nor a dry run's or scratch
    copy, which is not in a tracker's folder.
    """
    if not refused or dryrun.active() or not cfg.per_tracker_directories():
        return None
    if any(same_folder(path, folder) for folder in (source_folder, original) if folder):
        return None
    if not same_folder(os.path.dirname(path), cfg.download_directory_for(code)):
        return None
    return Unseeded(path, tracker)


async def follow_upload(
    release: ReleaseToUpload, unseeded: Unseeded | None, code: str, run: TrackerRun
) -> tuple[ReleaseToUpload, Unseeded | None]:
    """Before tracker `code`'s turn: move the album into its folder, if nothing is up and it has not moved yet.

    Returns:
        The release, with the folder it is in now, and what is left unseeded: None once a torrent is up.
    """
    # Imported here: salmon.webui.jobs imports modules that import this one.
    from salmon.webui.jobs import claim_folder

    if unseeded is None or run.uploaded:
        return release, None
    old = unseeded.folder
    if unseeded.moved or (dest := placement.destination(old, code)) is None:
        return release, unseeded
    held = [folder for folder in run.placed.held() if folder != old]
    old_real = os.path.realpath(old)
    holder = await claim_folder(dest)
    reason = f"another job works on it ({holder})" if holder else placement.move_folder(old, dest, *held)
    if reason is not None:
        click.secho(
            f"\nNot moving {old} to {dest}: {reason}. It stays in {unseeded.tracker}'s folder, where no torrent "
            "seeds it.",
            fg="yellow",
        )
        return release, unseeded
    try:
        carry_conversion(old, dest)
    except OSError as error:
        # As a placement whose record can't be written: undone, and the placement then tried as for any folder.
        if (undone := placement.move_folder(dest, old)) is None:
            click.secho(f"\nNot moving {old} to {dest}: its conversion record could not be moved ({error}).", fg="red")
            return release, unseeded
        click.secho(f"\n{dest} has no conversion record ({error}), and could not be moved back ({undone}).", fg="red")
    click.secho(f"\nMoved {old} to {dest}, as no torrent seeds it in {unseeded.tracker}'s folder.", fg="yellow")
    run.spectral_uploads.album_moved(old_real, dest)
    run.placed.moved(old, dest)
    return replace(release, path=dest), Unseeded(dest, unseeded.tracker, moved=True)


def say_unseeded(unseeded: Unseeded | None, run: TrackerRun) -> None:
    """Once the run is done: say where an album no torrent seeds was left, when nothing was uploaded."""
    if unseeded is None or run.uploaded:
        return
    click.secho(
        f"\nNothing was uploaded: {unseeded.folder} is left in a tracker's download_directory, where no torrent "
        "seeds it.",
        fg="yellow",
    )
