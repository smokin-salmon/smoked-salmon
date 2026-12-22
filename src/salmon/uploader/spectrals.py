import contextlib
import errno
import hashlib
import math
import os
import platform
import random
import re
import shutil
import tempfile
import textwrap
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from functools import partial
from subprocess import DEVNULL, CalledProcessError
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import anyio
import anyio.to_thread
import asyncclick as click
from tqdm import tqdm

# pyoxipng 9.1.1 has wheels up to CPython 3.13 only, and building it needs Rust (and MSVC on Windows), so
# pyproject.toml installs it below 3.14 only and spectrals are left uncompressed on newer Pythons (re-saving them with
# Pillow made them bigger). Drop the marker and this fallback once pyoxipng ships 3.14 or abi3 wheels.
try:
    import oxipng
except ImportError:
    oxipng = None

from salmon import cfg, dryrun, interaction, prepared
from salmon.common import flush_stdin, get_audio_files
from salmon.common.dsd import is_dsd
from salmon.common.files import process_files, process_tracks
from salmon.common.strings import numeric_id
from salmon.containment import is_within
from salmon.errors import (
    AbortAndDeleteFolder,
    ImageUploadFailed,
    RequestError,
    UnknownOutcomeError,
    UploadError,
)
from salmon.images import upload_spectrals as upload_spectral_imgs
from salmon.images.files import NotAnImage, check_image
from salmon.uploader import record, terminal_images
from salmon.uploader.description_context import spectrals_of
from salmon.uploader.description_templates import render_spectrals
from salmon.uploader.dsd_pcm import run_sox_on_dsd
from salmon.uploader.hybrid_report import approval_comment, say_held_note
from salmon.web import create_app_async, spectrals

if TYPE_CHECKING:
    from salmon.trackers.base import BaseGazelleApi

# The release formats spectrals are made for: the lossless ones, whose spectrals can show a lossy master.
SPECTRAL_FORMATS = frozenset({"FLAC", "DSD"})


async def check_spectrals(
    path: str,
    audio_info: dict[str, Any],
    lossy_master: bool | None = None,
    spectral_ids: tuple[int, ...] | dict[int, str] | None = None,
    check_lma: bool = True,
    force_prompt_lossy_master: bool = False,
    format: str = "FLAC",
    hosts: str | None = None,
    offer_deletion: bool = True,
    generation: "SpectralsInBackground | None" = None,
) -> tuple[bool | None, dict[int, str] | None]:
    """Run spectral checker functions.

    Generate spectrals and ask whether files are lossy. If IDs were not provided,
    prompt for spectrals to upload.

    Args:
        path: Path to the album folder.
        audio_info: Audio file information dict.
        lossy_master: Whether files are lossy mastered.
        spectral_ids: Track IDs for spectrals.
        check_lma: Whether to check for lossy master.
        force_prompt_lossy_master: Force lossy master prompt.
        format: Audio format.
        hosts: Where the spectrals go, as the prompt names them: see specs_hosts_text. Defaults to
            the shared specs_uploader.
        offer_deletion: Whether the lossy master prompt offers to delete the music folder.
        generation: The spectrals being made in the background for this album and spectral_ids (see
            spectrals_in_background): used instead of making them.

    Returns:
        Tuple of (lossy_master, spectral_ids).
    """
    if format not in SPECTRAL_FORMATS:
        click.secho(
            "Spectrals are only generated for FLAC and DSD files. Skipping...",
            fg="cyan",
        )
        return None, None
    click.secho("\nChecking lossy master / spectrals...", fg="cyan", bold=True)
    generated: dict[int, str] | None = None
    if generation is not None:
        spectrals_path, generated = await generation.result()
    else:
        spectrals_path = create_specs_folder(path)
    all_spectral_ids: dict[int, str] = {}
    if not spectral_ids:
        all_spectral_ids = (
            generated if generated is not None else await generate_spectrals_all(path, spectrals_path, audio_info)
        )
        # Printed whether or not the question follows: salmon specs prints it and asks nothing.
        marks_found = False
        if lossy_master is None:
            marks_found = await print_frequency_analysis(path, spectrals_path, all_spectral_ids)
        while True:
            await interaction.show_spectrals(spectrals_path, all_spectral_ids)
            if lossy_master is None and check_lma:
                lossy_master = await prompt_lossy_master(force_prompt_lossy_master, offer_deletion, marks_found)
                if lossy_master is not None:
                    break
            else:
                break
        spectral_ids = await prompt_spectrals(
            all_spectral_ids,
            lossy_master,
            check_lma,
            force_prompt_lossy_master=force_prompt_lossy_master,
            hosts=hosts,
        )
        await compress_chosen_spectrals(spectrals_path, spectral_ids)
    else:
        # Before the plots are written: this compresses every image in the folder.
        spectral_ids = (
            generated
            if generated is not None
            else await generate_spectrals_ids(path, spectral_ids, spectrals_path, audio_info)
        )
        if lossy_master is None:
            marks_found = await print_frequency_analysis(path, spectrals_path, spectral_ids)
            lossy_master = await prompt_lossy_master(force_prompt_lossy_master, offer_deletion, marks_found)

    return lossy_master, spectral_ids


FREQUENCY_HEADINGS = {
    "suspect": ("the marks of a lossy encoder", "red"),
    "look": ("one mark of a lossy encoder, not both", "yellow"),
    "ok": ("no mark of a lossy encoder", "green"),
    "none": ("nothing could be measured", "yellow"),
}


def spectrum_plot_name(spectral_id: int) -> str:
    """The name of a track's averaged-spectrum plot in the spectrals folder.

    It sorts between the track's "NN Full.png" and "NN Zoom.png", so a viewer that opens a folder's first image
    still opens a spectral.
    """
    return f"{spectral_id:02d} Spectrum.png"


async def print_frequency_analysis(path: str, spectrals_path: str, spectral_ids: dict[int, str]) -> bool:
    """Measure the marks a lossy encoder leaves in each track and print them.

    Printed before the lossy-master question, or alone where none is asked (salmon specs).

    Each track with spectrals gets its averaged-spectrum plot next to them, under the same spectral ID: see
    spectrum_plot_name. Never raises: a failed analysis prints one line.

    Args:
        path: Path to the album folder.
        spectrals_path: Path to the spectrals folder.
        spectral_ids: The spectrals in that folder, by spectral ID.

    Returns:
        Whether a track carries the marks, which makes "yes" the question's default.
    """
    try:
        # numpy, PyAV and Pillow: loaded when the analysis runs, not when salmon starts.
        from salmon.uploader import frequency

        plot_paths = {
            filename: os.path.join(spectrals_path, spectrum_plot_name(sid)) for sid, filename in spectral_ids.items()
        }
        results = await frequency.generate_frequency_plots(path, get_audio_files(path), plot_paths)
        level, notes = frequency.assess(results)
    except Exception as e:
        click.secho(f"\nFrequency analysis failed, so it says nothing about this release: {e!r}", fg="yellow")
        return False
    heading, colour = FREQUENCY_HEADINGS[level]
    click.secho(f"\nFrequency analysis: {heading}", fg=colour, bold=True)
    for note in notes:
        click.echo(f"  {note}")
    if any(result.image for result in results):
        click.echo(f'  Averaged spectra: "NN Spectrum.png", next to the spectrals in {spectrals_path}')
    click.secho("  A measurement, not a verdict: read the spectrals before answering.", fg="cyan")
    return level == "suspect"


async def handle_spectrals_upload_and_deletion(
    spectrals_path: str,
    spectral_ids: dict[int, str] | None,
    delete_spectrals: bool = True,
) -> dict[int, list[str]] | None:
    """Upload spectrals and optionally delete local files.

    Args:
        spectrals_path: Path to spectrals folder.
        spectral_ids: Dict mapping spectral IDs to filenames.
        delete_spectrals: Whether to delete local spectral files.

    Returns:
        Dict mapping spectral IDs to uploaded URLs. When they could not be uploaded, the folder is kept, whatever
        delete_spectrals says.
    """
    try:
        spectral_urls = await upload_spectrals(spectrals_path, spectral_ids)
    except SpectralsNotUploaded as failure:
        # Kept for another try (#1019): a later salmon up on the album removes them by their files.
        drop_specs_claim(spectrals_path)
        click.secho(str(SpectralsNotUploaded(failure.host, spectrals_path)), fg="yellow")
        return None
    if delete_spectrals:
        await _delete_spectrals(spectrals_path)
    return spectral_urls


async def _delete_spectrals(spectrals_path: str) -> None:
    """Delete salmon's spectrals folder, trying twice: on Windows, a viewer may still hold its files.

    A folder salmon did not make (see made_by_salmon), such as one the user put a file in, is left where it is.
    """
    try:
        for last in (False, True):
            # Checked before each try: in the half second between, the folder may be replaced or given another file.
            if not os.path.lexists(spectrals_path):
                break
            if not made_by_salmon(spectrals_path):
                click.secho(f"Not deleting {spectrals_path}: it is not a spectrals folder salmon made.", fg="yellow")
                break
            shutil.rmtree(spectrals_path, ignore_errors=not last)
            await anyio.sleep(0.5)
    finally:
        # Also when the last try raises: what is made there later is the user's.
        drop_specs_claim(spectrals_path)


def specs_hosts_text(trackers: Sequence[str]) -> str:
    """Name where these trackers' spectrals go: "catbox", or "catbox (RED), imgbox (OPS/DIC)" when hosts differ."""
    trackers_by_host: dict[str, list[str]] = {}
    for tracker in trackers:
        trackers_by_host.setdefault(cfg.image.host_for(tracker, "specs_uploader"), []).append(tracker)
    if len(trackers_by_host) == 1:
        return next(iter(trackers_by_host))
    return ", ".join(f"{host} ({'/'.join(codes)})" for host, codes in trackers_by_host.items())


class SpectralsNotUploaded(Exception):
    """A tracker's spectrals could not be uploaded to its specs host, in this call or earlier in the run."""

    def __init__(self, host: str | None, kept: str | None = None) -> None:
        """Say which host failed (None: no host can take them, as a spectral is not a usable image), and where the
        spectrals are kept, if that is known and they are."""
        why = f" to {host}" if host is not None else ": a spectral is not a usable image"
        where = f" They are kept in {kept}." if kept is not None else ""
        super().__init__(f"The spectrals could not be uploaded{why}.{where}")
        self.host = host


class SpectralsDeclined(Exception):
    """The spectrals could not be uploaded, and the user chose not to upload to the tracker without them."""


class SpectralUploads:
    """A release's spectrals in an upload run, uploaded once per image host and reused by the trackers sharing it.

    A tracker's spectrals go to its specs host: image.<tracker>.specs_uploader, else image.specs_uploader.
    Once every tracker the run may upload to has its upload, the spectral files are deleted. Until then,
    they are kept, outside the album folder so that no torrent made from it holds them, and close()
    deletes them. A host they could not be uploaded to is not tried again in the run, and the files are kept
    for the user to upload later (#1019).
    """

    def __init__(self, album_path: str, trackers: Sequence[str], given: dict[int, list[str]] | None = None) -> None:
        """Set up the uploads for an album.

        Args:
            album_path: The album folder, as the spectrals were made from it.
            trackers: The site codes of every tracker the run may upload to.
            given: The spectrals' URLs, uploaded already (--spectral-url), by spectral ID: every tracker takes them,
                and nothing is uploaded.
        """
        self._album_path = album_path
        self._path = get_spectrals_path(album_path)
        self._trackers = list(trackers)
        self._hosts = {cfg.image.host_for(tracker, "specs_uploader") for tracker in self._trackers}
        self._urls: dict[str, dict[int, list[str]] | None] = {}
        self._failed: set[str] = set()  # The hosts the spectrals could not be uploaded to
        self._unusable = False  # A spectral is not a usable image: no host can take them
        # The trackers the user chose to upload to without the spectrals that failed, and those they chose not to.
        self._without: set[str] = set()
        self._declined: set[str] = set()
        self._scratch: str | None = None
        self._given = given

    def hosts_text(self) -> str:
        """Name where the spectrals go, for prompts: see specs_hosts_text."""
        return specs_hosts_text(self._trackers)

    async def urls_for(self, tracker: str, spectral_ids: dict[int, str] | None) -> dict[int, list[str]] | None:
        """Get the spectral URLs for a tracker, uploading them to its host if no tracker of the run did yet.

        Args:
            tracker: The tracker's site code.
            spectral_ids: The spectrals to upload, by track ID.

        Returns:
            The URLs of each spectral by track ID, or None if there are none: see upload_spectrals. None too for a
            tracker the user chose to upload to without them (see go_on_without).

        Raises:
            SpectralsNotUploaded: They could not be uploaded to the tracker's host, now or earlier in the run: the host
                is not tried again.
        """
        if self._given is not None:
            return {sid: list(urls) for sid, urls in self._given.items()}
        if tracker in self._without:
            return None
        host = cfg.image.host_for(tracker, "specs_uploader")
        if host not in self._urls and host not in self._failed:
            try:
                # A run that answers with defaults (-yyy) asks for no other host: it stops, the spectrals kept.
                ask_host = not await interaction.assume_defaults()
                self._urls[host] = await upload_spectrals(self._path, spectral_ids, tracker, ask_host=ask_host)
            except SpectralsNotUploaded as failure:
                self._failed.add(host)
                if failure.host is None:
                    # The same files go to every host: none is tried.
                    self._unusable = True
                    self._failed |= self._hosts
                # Kept for the user, and out of any torrent the run goes on to make.
                self.keep_out_of_album()
            else:
                if not spectral_ids or self._hosts <= self._urls.keys():
                    await self.close()
                else:
                    self.keep_out_of_album()
        if host in self._failed:
            # A dry run's spectrals go with its run directory.
            raise SpectralsNotUploaded(None if self._unusable else host, None if dryrun.active() else self._path)
        return self._urls[host]

    async def urls_for_upload(
        self, gazelle_site: "BaseGazelleApi", spectral_ids: dict[int, str] | None, *, lossy_master: bool
    ) -> dict[int, list[str]] | None:
        """Get the spectral URLs for an upload to a tracker (see urls_for), or, when they failed, ask whether to upload
        without them: see go_on_without. For a lossy master, the question says its report goes without them too, or,
        without a session cookie, that it is printed for filing by hand.

        Raises:
            SpectralsDeclined: They failed, and the user did not choose to upload without them. Nothing was sent to the
                tracker.
        """
        try:
            return await self.urls_for(gazelle_site.site_code, spectral_ids)
        except SpectralsNotUploaded as failure:
            click.secho(f"\n{failure}", fg="red", bold=True)
            report = ""
            if lossy_master:
                report = (
                    ", and send its lossy master report,"
                    if gazelle_site.has_session_cookie
                    else ", and print its lossy master report to file by hand,"
                )
            question = f"Upload to {gazelle_site.site_string}{report} without spectrals?"
            if await self.go_on_without(gazelle_site.site_code, question):
                return None
            raise SpectralsDeclined(f"Not uploading to {gazelle_site.site_string} without its spectrals.") from failure

    async def go_on_without(self, tracker: str, question: str) -> bool:
        """Ask a question about going on without the spectrals that failed for a tracker: no is the default, and the
        answer with -yyy.

        A yes holds for the rest of the run: urls_for then gives the tracker None. A no makes declined() true for it.
        """
        if not await interaction.assume_defaults() and await interaction.confirm(
            click.style(question, fg="magenta", bold=True), default=False
        ):
            self._without.add(tracker)
            return True
        self._declined.add(tracker)
        return False

    def declined(self, tracker: str) -> bool:
        """Whether the user chose not to send this tracker anything without the spectrals that failed for it."""
        return tracker in self._declined

    def any_declined(self) -> bool:
        """Whether the user chose, for any tracker, not to send something without the spectrals that failed for it."""
        return bool(self._declined)

    def keep_out_of_album(self) -> None:
        """Move the spectrals folder out of the album folder, if it is inside it, to where close() deletes it (or keeps
        it, after a failure)."""
        if self._scratch is not None or not os.path.isdir(self._path):
            return
        if not is_within(os.path.realpath(self._path), os.path.realpath(self._album_path)):
            return
        self._scratch = tempfile.mkdtemp(prefix="salmon-spectrals-")
        old_real = os.path.realpath(self._path)
        self._path = shutil.move(self._path, os.path.join(self._scratch, "Spectrals"))
        carry_specs_claim(old_real, self._path)

    def album_moved(self, old_real: str, new: str) -> None:
        """Follow the album, moved from old_real (its real path before the move) to new, with salmon's spectrals.

        A spectrals folder inside it has moved with it; one outside is named after the album, and moved to its new name.
        """
        old_album, self._album_path = self._album_path, new
        if self._given is not None or self._scratch is not None:
            return  # None made, or kept in a folder of this object's own
        if is_within(os.path.abspath(self._path), os.path.abspath(old_album)):
            inside = os.path.relpath(self._path, old_album)
            new_path = os.path.join(new, inside)
            carry_specs_claim(os.path.join(old_real, inside), new_path)
        else:
            new_path = get_spectrals_path(new)
            if made_by_salmon(self._path):
                # Local: the tagger imports the uploader package.
                from salmon.tagger.foldername import _move_specs_folder

                try:
                    _move_specs_folder(self._path, new_path)
                except (OSError, UploadError) as error:
                    # Uploaded, and deleted at the end, from where they are.
                    click.secho(f"The spectrals stay in {self._path}: {error}", fg="yellow")
                    return
        self._path = new_path

    async def close(self) -> None:
        """Delete the spectral files, if they are still there, unless they failed for a host: then they are kept, and
        close() says where. With spectrals given by URL, the run made none."""
        if self._given is not None:
            # What is at the spectrals path now is not this run's: a folder there may be in a torrent seeding.
            return
        if self._failed and not dryrun.active():
            if os.path.isdir(self._path):
                # Kept for the user: a later run on the album finds them by their files, not by this claim.
                drop_specs_claim(self._path)
                hosts = ", ".join(sorted(self._failed))
                why = "a spectral is not a usable image" if self._unusable else f"they could not be uploaded to {hosts}"
                click.secho(f"\nThe spectrals are kept in {self._path}: {why}.", fg="yellow")
            return
        await _delete_spectrals(self._path)
        if self._scratch is not None:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None


async def generate_spectrals_all(path: str, spectrals_path: str, audio_info: dict[str, Any]) -> dict[int, str]:
    """Generate spectral images for all audio files.

    Args:
        path: Path to the album directory.
        spectrals_path: Path to the spectrals output folder.
        audio_info: Audio file information dict.

    Returns:
        Dictionary mapping track numbers to filenames.
    """
    files_li = get_audio_files(path)
    # Compression happens once the spectrals to upload are chosen (see compress_chosen_spectrals), not here, since most
    # generated spectrals are only for viewing and are never uploaded.
    return await _generate_spectrals(path, files_li, spectrals_path, audio_info, compress=False)


async def generate_spectrals_ids(
    path: str,
    track_ids: tuple[int, ...] | dict[int, str],
    spectrals_path: str,
    audio_info: dict[str, Any],
) -> dict[int, str]:
    """Generate spectral images for specific track IDs.

    Args:
        path: Path to the album directory.
        track_ids: Tuple of 1-based track IDs to generate spectrals for.
        spectrals_path: Path to the spectrals output folder.
        audio_info: Audio file information dict.

    Returns:
        Dictionary mapping track numbers to filenames.
    """
    if track_ids == (0,):
        click.secho("Uploading no spectrals...", fg="yellow")
        return {}

    wanted_filenames = get_wanted_filenames(list(audio_info), track_ids)
    files_li = [fn for fn in get_audio_files(path) if fn in wanted_filenames]
    return await _generate_spectrals(path, files_li, spectrals_path, audio_info)


class SpectralsInBackground:
    """An album's spectrals, made in the background: see spectrals_in_background."""

    def __init__(self, path: str, audio_info: dict[str, Any], spectral_ids: tuple[int, ...]) -> None:
        self._path = path
        self._audio_info = audio_info
        self._spectral_ids = spectral_ids
        # Set once the files are listed, or the folder or the list failed.
        self._listed = anyio.Event()
        self._done = anyio.Event()
        self._total: int | None = None
        self._finished = 0
        self._bar: tqdm | None = None
        self._spectrals_path: str | None = None
        self._results: list[tuple[int, str]] | None = None
        self._error: Exception | None = None
        self.taken = False

    async def _run(self) -> None:
        try:
            self._spectrals_path = create_specs_folder(self._path)
            if self._spectral_ids:
                wanted = get_wanted_filenames(list(self._audio_info), self._spectral_ids)
                files = [fn for fn in get_audio_files(self._path) if fn in wanted]
            else:
                files = get_audio_files(self._path)
            self._total = len(files)
            self._listed.set()
            self._results = await _run_sox(
                self._path, files, self._spectrals_path, self._audio_info, on_done=self._one_done
            )
        except Exception as e:
            # Kept for result() to raise: raised here, it would cancel whatever the user is doing.
            self._error = e
        self._listed.set()
        self._done.set()

    def _one_done(self) -> None:
        self._finished += 1
        if self._bar is not None:
            self._bar.update(1)

    async def result(self) -> tuple[str, dict[int, str]]:
        """Wait for the spectrals, printing what making them in the foreground prints, and compressing them as it does.

        Returns:
            The spectrals folder, and the spectrals by spectral ID: see generate_spectrals_all and
            generate_spectrals_ids.
        """
        self.taken = True
        await self._listed.wait()
        if self._total is not None:
            # The progress bar starts where the background work is.
            with tqdm(total=self._total, initial=self._finished, desc="Generating Spectrals", colour="cyan") as bar:
                self._bar = bar
                try:
                    await self._done.wait()
                finally:
                    self._bar = None
        if self._error is not None:
            raise self._error
        assert self._spectrals_path is not None and self._results is not None
        # Given IDs are compressed now, all spectrals once the user has picked some: as in the foreground.
        return self._spectrals_path, await _finish_spectrals(
            self._spectrals_path, self._results, compress=bool(self._spectral_ids)
        )

    def discard(self) -> None:
        """Remove the spectrals folder, unless result() was called: the run left before its spectral step."""
        if self.taken or self._spectrals_path is None:
            return
        with contextlib.suppress(OSError, UploadError):
            make_way_for_spectrals(self._spectrals_path)


@asynccontextmanager
async def spectrals_in_background(
    path: str, audio_info: dict[str, Any], spectral_ids: tuple[int, ...], format: str
) -> AsyncIterator[SpectralsInBackground | None]:
    """Make the spectrals check_spectrals would make, in the background while the block runs.

    They are made as check_spectrals makes them: the same folder, images and number of sox runs at once. Nothing
    is printed until the block passes the generation to check_spectrals, which prints what it would have
    printed making them, so nothing lands in the middle of a question the block asks.

    Leaving the block, whichever way, cancels the generation if it is still running (its sox processes are killed);
    an error it had is dropped with it if check_spectrals never took it. If the block raised before check_spectrals
    took it, the spectrals folder is removed: the run never reached its spectral step.

    Args:
        path: The album folder.
        audio_info: Its audio file information.
        spectral_ids: The spectral IDs given to check_spectrals, or () for all.
        format: The release's format: spectrals are only made for SPECTRAL_FORMATS.

    Yields:
        The running generation, to pass to check_spectrals, or None if check_spectrals makes none for these
        arguments.
    """
    if format not in SPECTRAL_FORMATS or spectral_ids == (0,):
        yield None
        return
    generation = SpectralsInBackground(path, audio_info, spectral_ids)
    raised: BaseException | None = None
    try:
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(generation._run)
                try:
                    yield generation
                finally:
                    tg.cancel_scope.cancel()
        except BaseExceptionGroup as group:
            # The generation keeps its own error for result(), so the group only holds what the block raised.
            # Raise that as it is, as the block would have without a task group around it.
            if len(group.exceptions) != 1:
                raise
            raised = group.exceptions[0]
        if raised is not None:
            raise raised
    except BaseException:
        generation.discard()
        raise


def get_wanted_filenames(filenames, track_ids):
    """Get the filenames from the spectrals specified as cli options."""
    try:
        return {filenames[i - 1] for i in track_ids}
    except IndexError:
        raise UploadError("Spectral IDs out of range.") from None


async def _generate_spectral_for_file(
    path: str, filename: str, spectrals_path: str, audio_info: dict[str, Any], idx: int
) -> tuple[int, str]:
    """Generate full and zoomed spectral images for a single audio file.

    Args:
        path: Path to the album directory.
        filename: Relative filename of the audio file.
        spectrals_path: Path to the spectrals output folder.
        audio_info: Audio file information dict.
        idx: Zero-based index of the file.

    Returns:
        Tuple of (1-based track number, filename).
    """
    zoom_startpoint = calculate_zoom_startpoint(audio_info[filename])

    full_spectral_path = os.path.join(spectrals_path, f"{idx + 1:02d} Full.png")
    zoom_spectral_path = os.path.join(spectrals_path, f"{idx + 1:02d} Zoom.png")

    # A file prepared before the upload ran is not run through sox again (salmon.prepared).
    kept = prepared.result("spectral", path, os.path.join(path, filename))
    if kept is not None:
        try:
            for made, wanted in zip(kept, (full_spectral_path, zoom_spectral_path), strict=True):
                shutil.copyfile(made, wanted)
            return (idx + 1, filename)
        except OSError:
            pass  # The preparation's images are gone: made again below.

    if is_dsd(filename):
        await run_sox_on_dsd(
            os.path.join(path, filename),
            partial(_spectrogram_arguments, full_spectral_path, zoom_spectral_path, zoom_startpoint),
        )
    else:
        await anyio.run_process(
            [
                "sox",
                "--multi-threaded",
                os.path.join(path, filename),
                *_spectrogram_arguments(full_spectral_path, zoom_spectral_path, zoom_startpoint),
            ],
            check=True,  # Raise error if process fails
        )

    return (idx + 1, filename)  # Return the filename to track progress


def _spectrogram_arguments(
    full_spectral_path: str, zoom_spectral_path: str, zoom_startpoint: int, length: float | None = None
) -> list[str]:
    """What sox is given after the audio: the full spectral of the left channel, and two seconds of it zoomed.

    length, in seconds, is given for audio sox reads from a pipe, whose length it cannot know: without it, the full
    spectral would show the first 20 seconds (2000 pixels at sox's 100 a second). Rounded up, so none is cut off.
    """
    fit = ["-d", f"{math.ceil(length * 1000) / 1000:.3f}"] if length else []
    return [
        "--buffer",
        "128000",
        "-n",
        "remix",
        "1",
        "spectrogram",
        "-x",
        "2000",
        *fit,
        "-y",
        "513",
        "-z",
        "120",
        "-w",
        "Kaiser",
        "-o",
        full_spectral_path,
        "remix",
        "1",
        "spectrogram",
        "-x",
        "500",
        "-y",
        "1025",
        "-z",
        "120",
        "-w",
        "Kaiser",
        "-S",
        str(zoom_startpoint),
        "-d",
        "0:02",
        "-o",
        zoom_spectral_path,
    ]


async def _generate_spectrals(
    path: str,
    files_li: list[str],
    spectrals_path: str,
    audio_info: dict[str, Any],
    compress: bool = True,
) -> dict[int, str]:
    """Generate spectral images for a list of audio files.

    Args:
        path: Path to the album directory.
        files_li: List of relative audio filenames.
        spectrals_path: Path to the spectrals output folder.
        audio_info: Audio file information dict.
        compress: Whether to compress the generated spectrals immediately.
            Set to False when the caller will compress only a subset later
            (e.g. once the user has picked which spectrals to upload).

    Returns:
        Sorted dictionary mapping track numbers to filenames.
    """
    results = await _run_sox(path, files_li, spectrals_path, audio_info)
    return await _finish_spectrals(spectrals_path, results, compress)


async def _run_sox(
    path: str,
    files_li: list[str],
    spectrals_path: str,
    audio_info: dict[str, Any],
    on_done: Callable[[], None] | None = None,
) -> list[tuple[int, str]]:
    """Make each file's spectral images, showing a progress bar, or with on_done, printing nothing: see process_files.

    Returns:
        The 1-based track number and filename of each file, in files_li's order.
    """

    async def one(file: str, idx: int) -> tuple[int, str]:
        try:
            return await _generate_spectral_for_file(path, file, spectrals_path, audio_info, idx)
        except CalledProcessError as e:
            # In the error, not printed: this may be running in the background (see spectrals_in_background).
            reason = (e.stderr or b"").decode(errors="replace").strip() or f"code {e.returncode}"
            raise UploadError(f"sox could not make the spectrals of {file}: {reason}") from e

    return await process_tracks(
        files_li,
        one,
        "Generating Spectrals",
        on_done=on_done,
    )


async def _finish_spectrals(spectrals_path: str, results: list[tuple[int, str]], compress: bool) -> dict[int, str]:
    """Say the spectrals are made, compress them if asked and configured, and give them by spectral ID."""
    click.secho("Finished generating spectrals.", fg="green")
    if compress and cfg.upload.compression.compress_spectrals:
        await _compress_spectrals(spectrals_path)
    return dict(sorted(results))


def _spectral_images(spectrals_path: str) -> list[str]:
    """The folder's PNGs by name, without hidden files such as a compression's leftover copy."""
    return sorted(f for f in os.listdir(spectrals_path) if f.lower().endswith(".png") and not f.startswith("."))


_not_compressed_notice_shown = False


def _notify_spectrals_not_compressed() -> None:
    """Say, once per process (under salmon web, in the first job only), that spectrals go up uncompressed because oxipng
    is not installed."""
    global _not_compressed_notice_shown
    if _not_compressed_notice_shown:
        return
    _not_compressed_notice_shown = True
    click.secho(
        "Spectrals are not compressed: oxipng is not available for this Python version. To compress them, run "
        '"uv tool upgrade salmon --python 3.13", or install the oxipng program (winget, scoop, brew, apt, or its '
        "GitHub releases).",
        fg="yellow",
    )


OXIPNG_PROGRAM_TIMEOUT = 60


def _png_errors() -> tuple[type[Exception], ...]:
    """What pyoxipng raises for a file it cannot read, handled like the program's failure; none when it is absent."""
    return (oxipng.PngError,) if oxipng is not None else ()


async def _run_oxipng(path: str, program: str | None) -> bool:
    """Compress the file at path in place, so only ever a working copy: see _compress_single_spectral. With pyoxipng in
    a thread if it is installed, else with the oxipng program.

    Returns:
        Whether the program succeeded. pyoxipng raises its PngError instead, and the program's timeout or failure to
        start is the caller's to handle.
    """
    if oxipng is not None:
        await anyio.to_thread.run_sync(partial(oxipng.optimize, path, level=2, strip=oxipng.StripChunks.all()))
        return True
    assert program is not None
    with anyio.fail_after(OXIPNG_PROGRAM_TIMEOUT):
        result = await anyio.run_process(
            [program, "-o", "2", "--strip", "all", path], check=False, stdout=DEVNULL, stderr=DEVNULL
        )
    return result.returncode == 0


async def _compress_single_spectral(filepath: str, _idx: int, program: str | None = None) -> bool:
    """Compress a spectral on a copy, which replaces the original only on success. oxipng rewrites a file in place, so
    anything reading it meanwhile (salmon web showing it, or another upload) would get old and new mixed.

    Args:
        filepath: Path to the PNG file to compress.
        _idx: Unused index parameter for process_files compatibility.
        program: Path to the oxipng program, used when pyoxipng is not installed.

    Returns:
        Whether the file was compressed. When False, one line has been printed and the file is as it was.
    """
    # Beside the file, so that the replace is atomic. Hidden, so that a copy left by a killed run is skipped: see
    # _spectral_images and made_by_salmon. A name of its own: a spectrals upload holds no folder, so two uploads of a
    # web job may compress the same file at once.
    tmp_path = os.path.join(os.path.dirname(filepath), f".{os.path.basename(filepath)}.{uuid4().hex}.tmp.png")
    try:
        shutil.copyfile(filepath, tmp_path)
        if await _run_oxipng(tmp_path, program):
            os.replace(tmp_path, filepath)
            return True
    except (TimeoutError, OSError, *_png_errors()):
        pass
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
    click.secho(f"Could not compress {os.path.basename(filepath)} with oxipng; the original is kept.", fg="yellow")
    return False


async def _compress_spectrals(spectrals_path: str, spectral_ids: dict[int, str] | None = None) -> None:
    """Compress spectral PNG images in a directory.

    Args:
        spectrals_path: Path to the directory containing spectral PNG files.
        spectral_ids: If provided, only compress the Full/Zoom images for
            these track IDs instead of every PNG in the folder. This is used
            to avoid compressing spectrals that were only generated for
            viewing and were never selected for upload.
    """
    if spectral_ids:
        files = [
            fname
            for sid in spectral_ids
            for fname in (f"{sid:02d} Full.png", f"{sid:02d} Zoom.png")
            if os.path.isfile(os.path.join(spectrals_path, fname))
        ]
    else:
        files = _spectral_images(spectrals_path)
    if not files:
        return
    program = None
    if oxipng is None:
        program = shutil.which("oxipng")
        if program is None:
            _notify_spectrals_not_compressed()
            return

    filepaths = [os.path.join(spectrals_path, f) for f in files]

    results = await process_files(
        filepaths,
        partial(_compress_single_spectral, program=program) if program else _compress_single_spectral,
        "Compressing spectral images",
    )

    if any(result is False for result in results):
        click.secho("Some spectrals could not be compressed.", fg="yellow")
    else:
        click.secho("Finished compressing spectrals.", fg="green")


async def compress_chosen_spectrals(spectrals_path: str, spectral_ids: dict[int, str] | None) -> None:
    """Compress the spectrals chosen for upload, if compress_spectrals is on; the others are only for viewing.

    With none chosen (None, when the user answers "0"), nothing is compressed, where _compress_spectrals would take
    None to mean every image.
    """
    if spectral_ids and cfg.upload.compression.compress_spectrals:
        await _compress_spectrals(spectrals_path, spectral_ids)


def get_spectrals_path(path: str) -> str:
    """The folder salmon makes an album's spectrals in: never one salmon did not make, which it would replace.

    That is the album's Spectrals folder, unless tmp_dir is set, the album is in library_dirs, or the album has a
    Spectrals of its own (one salmon did not make). Then it is a folder outside the album: in tmp_dir, else in
    download_directory, and in a dry run in its run directory. Its name holds a digest of the album's real path, so
    albums of the same folder name (two CD1s) never share one.
    """
    in_album = os.path.join(path, "Spectrals")
    tmp_dir = cfg.directory.tmp_dir if cfg.directory.tmp_dir and os.path.isdir(cfg.directory.tmp_dir) else None
    albums_own = os.path.lexists(in_album) and not made_by_salmon(in_album)
    if tmp_dir is None and not albums_own and not cfg.directory.protects(path):
        return in_album
    # A dry run leaves nothing outside its run directory, and never replaces a real run's spectrals.
    outside = dryrun.scratch_dir() if dryrun.active() else (tmp_dir or cfg.directory.download_directory)
    # Both from the real path, so the album and a link to it, whatever its name, find one folder.
    real = os.path.realpath(path)
    digest = hashlib.sha1(real.encode(), usedforsecurity=False).hexdigest()[:8]
    return os.path.join(outside, f"spectrals_{os.path.basename(real)} {digest}")


# The spectrals folders this process made, by real path: an empty folder is salmon's only if it is one of these.
_made_specs_folders: set[str] = set()
# What salmon writes into a spectrals folder: the spectrals, the averaged spectra (spectrum_plot_name), and the copy
# oxipng compresses, under the unhidden name older versions gave it, which a killed run left behind. Today's copy is
# hidden, so _foreign_entries skips it by its dot.
_SALMON_SPECTRAL = re.compile(r"\d{2,} (?:Full|Zoom|Spectrum)\.png(?:\.tmp\.png)?")
# What a file browser leaves beside them, besides hidden files.
_BROWSER_LITTER = frozenset({"Thumbs.db", "desktop.ini"})


def made_by_salmon(spectrals_path: str) -> bool:
    """Whether a spectrals folder is salmon's: a folder, not a symlink, that holds salmon's spectral images and no other
    file or folder (hidden files and a file browser's litter aside), or an empty one this process made.

    By its files, spectrals an earlier run left (salmon specs -nd, an interrupted check) are still salmon's.
    """
    if os.path.islink(spectrals_path):
        return False
    try:
        with os.scandir(spectrals_path) as entries:
            is_file = {entry.name: entry.is_file(follow_symlinks=False) for entry in entries}
    except OSError:  # Not a folder, or gone.
        return False
    if _foreign_entries(is_file):
        return False
    images = [name for name in is_file if not name.startswith(".") and name not in _BROWSER_LITTER]
    return bool(images) or os.path.realpath(spectrals_path) in _made_specs_folders


def _foreign_entries(is_file: dict[str, bool]) -> list[str]:
    """The entries salmon never puts in a spectrals folder, from each entry's name and whether it is a plain file:
    anything but a file, and a file that is not a spectral image, a hidden file or a file browser's litter."""
    return [
        name
        for name, plain in is_file.items()
        if not plain or not (name.startswith(".") or name in _BROWSER_LITTER or _SALMON_SPECTRAL.fullmatch(name))
    ]


# How many of the entries foreign_spectrals_entries finds the question names.
_FOREIGN_ENTRIES_NAMED = 5


def foreign_spectrals_entries(path: str) -> list[str] | None:
    """The entries that make the album's Spectrals folder not salmon's (see made_by_salmon), sorted.

    None when the album has no Spectrals folder, when salmon made it, or when nothing in it can be named: an empty
    folder, or one holding only hidden files and a file browser's litter.
    """
    in_album = os.path.join(path, "Spectrals")
    if not os.path.isdir(in_album) or made_by_salmon(in_album):
        return None
    try:
        with os.scandir(in_album) as entries:
            is_file = {entry.name: entry.is_file(follow_symlinks=False) for entry in entries}
    except OSError:
        return None
    return sorted(_foreign_entries(is_file)) or None


def foreign_entries_text(entries: Sequence[str]) -> str:
    """Name the first entries foreign_spectrals_entries found, and how many more there are."""
    named = ", ".join(entries[:_FOREIGN_ENTRIES_NAMED])
    more = len(entries) - _FOREIGN_ENTRIES_NAMED
    return f"{named} and {more} more" if more > 0 else named


def _moved_name(album: str) -> str:
    """The folder name a Spectrals folder moved out of `album` takes."""
    return f"Spectrals (moved from {os.path.basename(album.rstrip(os.sep))})"


def _free_destination(parent: str, name: str) -> str:
    """parent/name, or parent/name (2), (3)... when that is taken: never a path that exists."""
    candidate = os.path.join(parent, name)
    number = 1
    while os.path.lexists(candidate):
        number += 1
        candidate = os.path.join(parent, f"{name} ({number})")
    return candidate


async def foreign_spectrals_refusal(album: str, staged: str) -> str | None:
    """Ask what to do with the album's Spectrals folder when salmon did not make it; why the run stops, if it does.

    salmon leaves such a folder where it is, as the user's, so it goes into the torrent and into each conversion the
    run makes. It is often what an earlier run left, with one file added (a sync client's copy on a name clash), so
    the user chooses: stop (the default, and the answer under -yyy), upload it with the album, or go on without it.
    Going on without it removes it from the copy the upload works on, or, when salmon works on the album itself,
    moves it to download_directory under a name that is free. It is never overwritten or deleted.

    Args:
        album: The album folder the user gave: the question names its Spectrals folder.
        staged: The folder the upload works on (see staged_source), whose Spectrals folder is checked.
    """
    entries = foreign_spectrals_entries(staged)
    if entries is None:
        return None
    folder = os.path.join(album, "Spectrals")
    click.secho(
        f"\n{folder} is not a spectrals folder salmon made: it holds {foreign_entries_text(entries)}. "
        "It goes into the torrent with the album, and into each conversion the run makes of it.",
        fg="yellow",
    )
    refusal = f"Not uploading {folder}: move it out of the album and run salmon again."
    if await interaction.assume_defaults():
        return refusal
    on_copy = os.path.abspath(staged) != os.path.abspath(album)
    destination = None if on_copy else _free_destination(cfg.directory.download_directory, _moved_name(album))
    where = (
        "leave it out of this upload's copy (the album keeps it)"
        if destination is None
        else f"move it to {destination}"
    )
    answer = await interaction.prompt(
        click.style(f"m: {where}\nu: upload it with the album\ns: stop\nWhat now?", fg="magenta"),
        default="s",
        type=click.Choice(["m", "u", "s"], case_sensitive=False),
        show_default=True,
        options=interaction.Options(
            (
                interaction.Option("m", f"Move it out and go on: {where}"),
                interaction.Option("u", "Upload it with the album"),
                interaction.Option("s", "Stop", empty=True),
            )
        ),
    )
    answer = str(answer).strip().lower()
    if answer == "u":
        return None
    if answer != "m":
        return refusal
    if destination is None:
        try:
            shutil.rmtree(os.path.join(staged, "Spectrals"))
        except OSError as error:
            return f"Could not leave {folder} out of this upload's copy: {error}. Nothing was changed in {album}."
        click.secho(
            f"Left {folder} out of this upload. The album still holds it, so a later upload asks again.", fg="cyan"
        )
        return None
    return _move_out(album, folder, destination)


def _move_out(album: str, folder: str, destination: str) -> str | None:
    """Move the album's Spectrals folder to destination; why the run stops, if the move fails."""
    if cfg.directory.protects(album):
        return (
            f"Not moving {folder}: {album} is in or holds a library folder. Move it out yourself and run salmon again."
        )
    try:
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        # A free name was found; a rename onto an existing path is refused for a non-empty folder, and a copy
        # across disks is checked below.
        shutil.move(folder, destination)
    except OSError as error:
        in_source, in_destination = os.path.lexists(folder), os.path.lexists(destination)
        if in_source and in_destination:
            where = f"A partial copy is at {destination}; the original is still at {folder}."
        elif in_destination:
            where = f"The folder is at {destination}, not at {folder}."
        else:
            where = f"The folder is still at {folder}."
        return f"Could not move {folder} to {destination}: {error}. {where}"
    click.secho(f"Moved {folder} to {destination}.", fg="cyan")
    return None


def carry_specs_claim(old_real: str, new_path: str) -> None:
    """After salmon moved its spectrals folder from old_real (a real path) to new_path, make the folder there salmon's.

    Folder renames move it, so that a second rename moves it again, and a folder made later at the old path is not
    taken for salmon's.
    """
    if old_real in _made_specs_folders:
        _made_specs_folders.discard(old_real)
        _made_specs_folders.add(os.path.realpath(new_path))


def drop_specs_claim(spectrals_path: str) -> None:
    """Forget a spectrals folder gone or no longer salmon's: a folder made there later is the user's."""
    # The last part unresolved: a link put in place of salmon's folder must not clear the claim of the one it names.
    parent, name = os.path.split(os.path.abspath(spectrals_path))
    _made_specs_folders.discard(os.path.join(os.path.realpath(parent), name))


def make_way_for_spectrals(spectrals_path: str) -> None:
    """Clear spectrals_path for salmon's spectrals folder: remove salmon's own, or an empty folder.

    Raises:
        UploadError: Something salmon did not make is there, or salmon's own cannot be removed.
    """
    if not os.path.lexists(spectrals_path):
        return
    try:
        empty = not os.path.islink(spectrals_path) and os.path.isdir(spectrals_path) and not os.listdir(spectrals_path)
    except OSError:
        empty = False
    if not (empty or made_by_salmon(spectrals_path)):
        raise UploadError(f"Not replacing {spectrals_path} with spectrals: salmon did not make it. Move it away.")
    try:
        shutil.rmtree(spectrals_path)
    except OSError as error:
        parent = os.path.dirname(spectrals_path)
        name = os.path.relpath(error.filename or spectrals_path, parent)
        raise UploadError(
            f"Could not remove {name} in {parent} ({error.strerror}): fix its permissions or move it away."
        ) from error
    drop_specs_claim(spectrals_path)


def remove_own_spectrals(album: str) -> None:
    """Remove salmon's spectrals an earlier run left in the album: they must not go into the torrents.

    The run may make none before the upload (--spectrals-after, given URLs, another format), or make them outside the
    album (see get_spectrals_path). A folder salmon did not make stays: see foreign_spectrals_refusal.
    """
    in_album = os.path.join(album, "Spectrals")
    if made_by_salmon(in_album):
        left = len(os.listdir(in_album))
        make_way_for_spectrals(in_album)
        if left:
            click.secho(
                f"Removed the {left} file(s) of a Spectrals folder an earlier run left in the album.", fg="yellow"
            )


def create_specs_folder(path: str) -> str:
    """Create the spectrals folder of an album (see get_spectrals_path), replacing salmon's own from an earlier run.

    Raises:
        UploadError: Something salmon did not make is where the folder goes.
    """
    spectrals_path = get_spectrals_path(path)
    make_way_for_spectrals(spectrals_path)
    os.mkdir(spectrals_path)
    _made_specs_folders.add(os.path.realpath(spectrals_path))
    return spectrals_path


def calculate_zoom_startpoint(track_data):
    """
    Calculate the point in the track to generate the zoom. Do 5 seconds before
    the end of the track if it's over 5 seconds long. Otherwise start at 2.
    """
    if "duration" in track_data and track_data["duration"] > 5:
        return track_data["duration"] // 2
    return 0


async def view_spectrals(
    spectrals_path: str,
    all_spectral_ids: dict[int, str],
    wait_for_enter: Callable[[str], Awaitable[None]],
) -> None:
    """Open the generated spectrals in an image viewer: the terminal's way of showing them.

    The native viewer draws them in the terminal itself when it speaks the Kitty graphics protocol (over SSH too),
    unless terminal_spectrals_viewer is off, and otherwise opens feh (or the desktop's default image viewer),
    Quick Look or the default Windows viewer.

    Args:
        spectrals_path: Path to spectrals folder.
        all_spectral_ids: Dict mapping spectral IDs to filenames.
        wait_for_enter: Shows the text it is given and returns once the user pressed enter, for the viewer
            that runs in the browser.
    """
    if not cfg.upload.native_spectrals_viewer:
        await _open_specs_in_web_server(spectrals_path, all_spectral_ids, wait_for_enter)
    elif cfg.upload.terminal_spectrals_viewer and await terminal_images.supports_kitty_graphics():
        await terminal_images.show_spectrals_in_terminal(spectrals_path, all_spectral_ids)
    elif platform.system() == "Darwin":
        await _open_specs_in_preview(spectrals_path)
    elif platform.system() == "Windows":
        _open_specs_in_windows(spectrals_path)
    else:
        await _open_specs_on_linux(spectrals_path)


async def _open_specs_in_preview(spectrals_path: str) -> None:
    """Open spectral images in macOS Quick Look preview.

    Args:
        spectrals_path: Path to the spectrals directory.
    """
    files = _spectral_images(spectrals_path)
    if not files:
        return
    args = ["qlmanage", "-p", *(os.path.join(spectrals_path, f) for f in files)]
    await anyio.run_process(args, check=False)


async def _open_specs_on_linux(spectrals_path: str) -> None:
    """Open spectral images in feh, or without it in the desktop's default image viewer.

    feh speaks only X11, so it needs DISPLAY; a Wayland session without XWayland goes to the desktop's viewer.
    Without any display, or any viewer, it says where the spectrals are instead.

    Args:
        spectrals_path: Path to the spectrals directory.
    """
    if not _spectral_images(spectrals_path):
        return
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        _say_no_viewer(spectrals_path, "there is no display to open an image viewer on")
    elif os.environ.get("DISPLAY") and shutil.which("feh"):
        await _open_specs_in_feh(spectrals_path)
    elif failure := await _open_specs_in_default_viewer(spectrals_path):
        feh = "feh needs an X display" if shutil.which("feh") else "feh is not installed"
        _say_no_viewer(spectrals_path, f"{feh}, and {failure}")


async def _default_png_viewer() -> str | None:
    """The desktop entry xdg-mime names as the default viewer of PNGs, or None without one."""
    if not shutil.which("xdg-mime"):
        return None
    result = await anyio.run_process(["xdg-mime", "query", "default", "image/png"], check=False, stderr=DEVNULL)
    if result.returncode != 0:
        return None
    return result.stdout.decode(errors="replace").strip() or None


async def _open_specs_in_default_viewer(spectrals_path: str) -> str | None:
    """Open the first spectral in the desktop's default image viewer, and say where the others are.

    Most viewers page through the rest of the folder, but not every PNG handler does (GIMP, a browser).

    Args:
        spectrals_path: Path to the spectrals directory.

    Returns:
        Why no viewer was opened, or None once one was.
    """
    viewer = await _default_png_viewer() if shutil.which("xdg-open") else None
    if not viewer:
        return "there is no default image viewer"
    first = _spectral_images(spectrals_path)[0]
    click.secho(f"Opening {first} with {viewer}. All the spectrals are in {spectrals_path}.", fg="cyan")
    result = await anyio.run_process(
        ["xdg-open", os.path.join(spectrals_path, first)], check=False, stdout=DEVNULL, stderr=DEVNULL
    )
    if result.returncode != 0:
        return f"the default image viewer ({viewer}) failed to open"
    return None


def _say_no_viewer(spectrals_path: str, reason: str) -> None:
    click.secho(
        f"Could not show the spectrals: {reason}. They are in {spectrals_path}. Install feh, set a default "
        "image viewer, or set native_spectrals_viewer = false to view them in the browser.",
        fg="yellow",
    )


async def _open_specs_in_feh(spectrals_path: str) -> None:
    """Open spectral images in feh image viewer on Linux.

    Args:
        spectrals_path: Path to the spectrals directory.
    """
    args = [
        "feh",
        "--cycle-once",
        "--sort",
        "filename",
        "-d",
        "--auto-zoom",
        "-geometry",
        "-.",
        spectrals_path,
    ]
    if cfg.upload.feh_fullscreen:
        args.insert(4, "--fullscreen")
    await anyio.run_process(args, check=False)


def _open_specs_in_windows(spectrals_path):
    png_files = [os.path.join(spectrals_path, f) for f in _spectral_images(spectrals_path)]

    if not png_files:
        click.secho("No PNG files found to display.", fg="yellow")
        return
    os.startfile(png_files[0])


async def _open_specs_in_web_server(
    specs_path: str,
    all_spectral_ids: dict[int, str],
    wait_for_enter: Callable[[str], Awaitable[None]],
):
    spectrals.set_active_spectrals(
        all_spectral_ids,
        [sid for sid in all_spectral_ids if os.path.isfile(os.path.join(specs_path, spectrum_plot_name(sid)))],
    )

    runner = None
    try:
        try:
            runner = await create_app_async(specs_path)
        except OSError as e:
            port = cfg.upload.spectrals_viewer.port
            if e.errno == errno.EADDRINUSE:
                click.secho(
                    f"\nFailed to start web server: port {port} is already in use ({e}). "
                    "Please check if another process is using this port.",
                    fg="red",
                    bold=True,
                )
            elif e.errno == errno.EACCES:
                click.secho(
                    f"\nFailed to start web server: permission denied for port {port} ({e}). "
                    "Try using a non-privileged port (>1024).",
                    fg="red",
                    bold=True,
                )
            else:
                click.secho(
                    f"\nFailed to start web server on port {port}: {e!r}",
                    fg="red",
                    bold=True,
                )
            return
        url = f"http://{cfg.upload.spectrals_viewer.effective_host}:{cfg.upload.spectrals_viewer.port}/spectrals"
        await wait_for_enter(
            click.style(
                f"\nSpectrals are available at {click.style(url, fg='blue', underline=True)}\n"
                f"""{
                    click.style(
                        "Press enter once you are finished viewing to continue the uploading process",
                        fg="magenta",
                        bold=True,
                    )
                }""",
                fg="magenta",
            ),
        )
    finally:
        if runner is not None:
            await runner.cleanup()


async def upload_spectrals(
    spectrals_path: str,
    spectral_ids: dict[int, str] | None,
    tracker: str | None = None,
    *,
    ask_host: bool = True,
) -> dict[int, list[str]] | None:
    """Upload spectral images to image host.

    Args:
        spectrals_path: Path to spectrals folder.
        spectral_ids: Dict mapping spectral IDs to filenames.
        tracker: The site code of the tracker the spectrals are for, whose specs host they go to. None
            uploads them to the shared specs_uploader.
        ask_host: Whether to ask for another host when the host fails some of them. Without it, that is a failure.

    Returns:
        Dict mapping spectral IDs to uploaded URLs, or None when there are none to upload. A dry run uploads nothing:
        the URLs are what stands in for them. The user may choose to go on without some of them, or all of them (an
        empty dict), at the host question.

    Raises:
        SpectralsNotUploaded: A spectral is not a usable image, or the host failed with no host question to ask
            (or ask_host off). What went wrong is printed.
    """
    if not spectral_ids:
        return None

    spectrals_list: list[tuple[int, str, tuple[str, str]]] = []
    for sid, filename in spectral_ids.items():
        spectrals_list.append(
            (
                sid,
                filename,
                (
                    os.path.join(spectrals_path, f"{sid:02d} Full.png"),
                    os.path.join(spectrals_path, f"{sid:02d} Zoom.png"),
                ),
            )
        )

    for _sid, _filename, paths in spectrals_list:
        for path in paths:
            try:
                await anyio.to_thread.run_sync(check_image, path)
            except (NotAnImage, OSError) as e:
                click.secho(
                    f"{os.path.basename(path)} is not a usable image ({e}): no spectrals are uploaded.", fg="red"
                )
                raise SpectralsNotUploaded(None) from e

    host = cfg.image.host_for(tracker, "specs_uploader")
    if dryrun.active():
        dryrun.say(f"not uploading the spectrals of {len(spectrals_list)} track(s) to {host}.")
        return {sid: [dryrun.image_url(path, host) for path in paths] for sid, _filename, paths in spectrals_list}
    try:
        urls = await upload_spectral_imgs(spectrals_list, tracker=tracker, ask_host=ask_host)
    except ImageUploadFailed as e:
        click.secho(f"Failed to upload spectral: {e}", fg="red")
        raise SpectralsNotUploaded(host) from e
    if not ask_host and len(urls) < len(spectrals_list):
        click.secho("Not asking for another host: this run answers its questions with their defaults.", fg="red")
        raise SpectralsNotUploaded(host)
    return urls


def _default_spectral_selection(spectral_ids: dict[int, str], lossy_master: bool | None) -> str:
    """Get the default answer to the spectral IDs prompt: default_spectral_ids, else one based on lossy_master.

    Configured track IDs this release does not have are left out, and if none are left, the default is
    the one used when nothing is configured.
    """
    context_default = "*" if lossy_master else "+"
    configured = cfg.image.default_spectral_ids
    if configured is None:
        return context_default
    if configured == "0" and lossy_master:
        return "*"  # a lossy master needs at least one spectral
    if configured in ("*", "+", "0"):
        return configured
    # In plain digits, which the prompt's answer must be: the config's pattern also takes other scripts' digits.
    track_ids = [i if i.isascii() else str(int(i)) for i in configured.split() if int(i) in spectral_ids]
    return " ".join(track_ids) if track_ids else context_default


def _random_third(spectral_ids: dict[int, str]) -> dict[int, str]:
    """A random third of the tracks (at least one), in track order."""
    all_ids = list(spectral_ids.keys())
    subset_size = max(1, len(all_ids) // 3)  # Ensure at least one ID is selected
    return {i: spectral_ids[i] for i in sorted(random.sample(all_ids, subset_size))}


def default_spectral_ids(spectral_ids: dict[int, str]) -> list[int]:
    """The tracks ``salmon specs`` would offer to upload by default, as track numbers: default_spectral_ids from the
    config, else a random third. There is no lossy-master verdict, as in ``specs`` (``check_lma=False``)."""
    selection = _default_spectral_selection(spectral_ids, None)
    if selection == "*":
        return list(spectral_ids)
    if selection == "0":
        return []
    if selection == "+":
        return list(_random_third(spectral_ids))
    return list(dict.fromkeys(int(i) for i in selection.split()))  # repeats dropped, first occurrence kept


async def prompt_spectrals(spectral_ids, lossy_master, check_lma, force_prompt_lossy_master=False, hosts=None):
    """Ask which spectral IDs the user wants to upload, to hosts (see check_spectrals)."""
    hosts = hosts or cfg.image.specs_uploader
    while True:
        ids = (
            _default_spectral_selection(spectral_ids, lossy_master)
            if await interaction.assume_defaults() and not force_prompt_lossy_master
            else await interaction.prompt(
                click.style(
                    f"What spectral IDs would you like to upload to {hosts}? "
                    '(space-separated list of IDs, "0" for none, "*" for all, or "+" for a randomized selection)',
                    fg="magenta",
                ),
                default=_default_spectral_selection(spectral_ids, lossy_master),
                options=interaction.Options(
                    (
                        *(interaction.Option(str(id_), f"{id_:02d} {name}") for id_, name in spectral_ids.items()),
                        interaction.Option("*", "All", alone=True),
                        interaction.Option("0", "None", alone=True),
                        interaction.Option("+", "Random third", alone=True),
                    ),
                    several=True,
                ),
            )
        )
        if ids.strip() == "+":
            return _random_third(spectral_ids)
        if ids.strip() == "*":
            return spectral_ids
        elif ids.strip() == "0":
            return None
        ids = [i.strip() for i in ids.split()]
        if not ids and lossy_master and check_lma:
            click.secho(
                "This release has been flagged as lossy master, please select at least one spectral.",
                fg="red",
            )
            continue
        numbers = [numeric_id(i) for i in ids]
        if all(number in spectral_ids for number in numbers):
            return {number: spectral_ids[number] for number in numbers if number is not None}
        click.secho(
            f"Invalid IDs. Valid IDs are: {', '.join(str(s) for s in spectral_ids)}.",
            fg="red",
        )


async def prompt_lossy_master(force_prompt_lossy_master=False, offer_deletion=True, marks_found=False):
    """Ask whether the release is lossy mastered: True, False, or None to reopen the spectrals.

    offer_deletion: Whether to offer deleting the music folder, which an uploaded torrent may seed from.
    marks_found: Whether the frequency analysis found a lossy encoder's marks. It makes "yes" the default, and
        the question is then asked even with yes_all, which otherwise answers "no" without asking.
    """
    while True:
        flush_stdin()
        answer = (
            "n"
            if await interaction.assume_defaults() and not force_prompt_lossy_master and not marks_found
            else (
                await interaction.prompt(
                    click.style(
                        "\nIs this release lossy mastered? "
                        + ("[Y]es, [n]o" if marks_found else "[y]es, [N]o")
                        + ", [r]eopen spectrals, [a]bort"
                        + (", [d]elete music folder" if offer_deletion else ""),
                        fg="magenta",
                    ),
                    type=click.STRING,
                    default="y" if marks_found else "n",
                    options=interaction.Options(
                        (
                            interaction.Option("y", "Lossy mastered"),
                            interaction.Option("n", "Not lossy mastered"),
                            interaction.Option("r", "Reopen spectrals"),
                            interaction.Option("a", "Abort", action=True),
                            *(
                                (interaction.Option("d", "Delete music folder", action=True, danger=True),)
                                if offer_deletion
                                else ()
                            ),
                        )
                    ),
                )
            ).lower()
        )
        r = answer[0]
        if r == "y":
            return True
        elif r == "n":
            return False
        elif r == "r":
            return None
        elif r == "a":
            raise click.Abort
        elif answer == "d" and offer_deletion:
            raise AbortAndDeleteFolder


def _needs_session_cookie(gazelle_site: "BaseGazelleApi") -> str:
    """Why a step that only a session cookie allows is not taken, for a tracker without one."""
    return f"needs a session cookie (tracker.{gazelle_site.site_code.lower()}.session), and none is set"


async def report_lossy_master(
    gazelle_site: "BaseGazelleApi",
    torrent_id: int,
    spectral_urls: dict[int, list[str]] | None,
    spectral_ids: dict[int, str] | None,
    source: str | None,
    comment: str | None,
    source_url: str | None = None,
    *,
    hybrid_alone: bool = False,
) -> None:
    """Report torrent for lossy WEB/master approval. A dry run prints the report instead, and so does a tracker
    with no session cookie, for filing by hand: nothing is sent to it.

    Args:
        gazelle_site: The tracker API instance.
        torrent_id: The torrent ID.
        spectral_urls: Spectral image URLs.
        spectral_ids: Spectral IDs.
        source: Media source.
        comment: Lossy approval comment.
        source_url: Source URL.
        hybrid_alone: The report is for a hybrid WEB release alone (hybrid_report), not a lossy master: what is
            printed about it says so.
    """
    name = "hybrid WEB approval report" if hybrid_alone else "lossy master report"
    comment = _add_spectral_links_to_lossy_comment(comment, source_url, spectral_urls, spectral_ids)
    if source is None:
        click.secho("Cannot report lossy master without source.", fg="red")
        return
    if dryrun.active():
        reason = "as a hybrid WEB release" if hybrid_alone else "for lossy master approval"
        dryrun.say(f"not reporting the torrent to {gazelle_site.site_string} {reason}. The report:")
        click.echo(textwrap.indent(comment, "  "))
        return
    if not gazelle_site.has_session_cookie:
        click.secho(
            f"\nNo {name} was sent for {gazelle_site.base_url}/torrents.php?torrentid={torrent_id}: "
            f"a report {_needs_session_cookie(gazelle_site)}. File it by hand with this text:",
            fg="yellow",
        )
        click.echo(comment)
        return
    try:
        await gazelle_site.report_lossy_master(torrent_id, comment, source)
    except UnknownOutcomeError as err:
        record.note_unknown_outcome(err)
        # The upload itself went through, so the rest of the flow (seeding above all) goes on.
        click.secho(
            f"\nCould not tell whether {gazelle_site.site_string} took the {name} ({err}): it may "
            f"have been filed. Check {gazelle_site.base_url}/torrents.php?torrentid={torrent_id} before reporting "
            "it again.",
            fg="red",
            bold=True,
        )
        return
    except RequestError as err:
        # Not a failed upload: the torrent is up, and the rest of the flow goes on.
        click.secho(
            f"\n{gazelle_site.site_string} did not take the {name} for "
            f"{gazelle_site.base_url}/torrents.php?torrentid={torrent_id} ({err}). Report it by hand with this text:",
            fg="red",
            bold=True,
        )
        click.echo(comment)
        return
    sent = (
        f"to {gazelle_site.site_string} as a hybrid WEB release, as its rules ask. "
        "This does not mean the audio is lossy."
        if hybrid_alone
        else "for Lossy Master/WEB Approval Request."
    )
    click.secho(f"\nReported upload {sent}", fg="cyan")


async def generate_lossy_approval_comment(source_url, filenames, force_prompt_lossy_master=False):
    while True:
        comment = (
            ""
            # Without a source URL, an empty comment is refused: yes_all would refuse it forever.
            if await interaction.assume_defaults() and not force_prompt_lossy_master and source_url
            else await interaction.prompt(
                click.style(
                    "Do you have a comment for the lossy approval report? It is appropriate to "
                    "make a note about the source here. Source information from go, gos, and the "
                    "queue will be included automatically.",
                    fg="cyan",
                    bold=True,
                ),
                default="",
            )
        )
        if comment or source_url:
            return comment
        click.secho(
            "This release was not uploaded with go, gos, or the queue, so you must add a comment about the source.",
            fg="red",
        )


def _add_spectral_links_to_lossy_comment(comment, source_url, spectral_urls, spectral_ids):
    if comment:
        comment += "\n\n"
    if source_url:
        comment += f"Sourced from: {source_url}\n\n"
    comment += make_spectral_bbcode(spectral_ids, spectral_urls)
    return comment


def make_spectral_bbcode(spectral_ids, spectral_urls):
    """The spectrals' BBCode for the lossy-master report and for spectrals added to a description after the upload:
    the torrent description's own (spectrals.bbcode.j2), so the two can't drift apart."""
    return render_spectrals(spectrals_of(spectral_ids, spectral_urls))


async def _go_on_after_failed_spectrals(
    gazelle_site: "BaseGazelleApi",
    album: str,
    torrent_id: int,
    failure: SpectralsNotUploaded,
    lossy_master: bool,
    uploads: SpectralUploads,
) -> bool:
    """After the upload, the spectrals failed: say how to add them later, and whether to send the lossy master report
    without them, which the user is asked (no by default, and with -yyy). Nothing is added to the description.
    Without a session cookie the report is printed, not sent: see report_lossy_master.

    Returns:
        Whether to go on to report_lossy_master: False with no report to make.
    """
    click.secho(f"\n{failure}", fg="red", bold=True)
    permalink = f"{gazelle_site.base_url}/torrents.php?torrentid={torrent_id}"
    folder = os.path.dirname(os.path.abspath(album))
    # Without a session cookie checkspecs cannot edit the description either: it prints the BBCode.
    later = (
        "add them later with"
        if gazelle_site.has_session_cookie
        else "get the BBCode to paste into its description later with"
    )
    click.secho(
        f'{permalink} is up without its spectrals: {later} salmon checkspecs -i {permalink} "{folder}"',
        fg="yellow",
    )
    if not lossy_master:
        return False
    question = (
        f"Send the lossy master report to {gazelle_site.site_string} without spectrals?"
        if gazelle_site.has_session_cookie
        else f"Print the lossy master report for {gazelle_site.site_string} without spectrals, to file by hand?"
    )
    if await uploads.go_on_without(gazelle_site.site_code, question):
        return True
    click.secho(
        f"No lossy master report was sent to {gazelle_site.site_string}, for this upload or its conversions: "
        "report them by hand once the spectrals are up.",
        fg="yellow",
    )
    return False


async def _add_spectrals_to_description(gazelle_site: "BaseGazelleApi", torrent_id: int, bbcode: str) -> None:
    """Add the spectrals to the uploaded torrent's description, or print them for pasting in by hand when the
    tracker has no session cookie (nothing is sent then) or the edit does not go through."""
    permalink = f"{gazelle_site.base_url}/torrents.php?torrentid={torrent_id}"
    if not gazelle_site.has_session_cookie:
        click.secho(
            f"\nThe spectrals were not added to the description of {permalink}: editing it "
            f"{_needs_session_cookie(gazelle_site)}. Paste this in by hand:",
            fg="yellow",
        )
        click.echo(bbcode)
        return
    try:
        await gazelle_site.append_to_torrent_description(torrent_id, bbcode)
    except UnknownOutcomeError as err:
        record.note_unknown_outcome(err)
        click.secho(
            f"\nCould not tell whether {gazelle_site.site_string} took the description edit for {permalink} "
            f"({err}): it may not have been updated; check the description before pasting this in "
            "by hand:",
            fg="red",
            bold=True,
        )
        click.echo(bbcode)
    except RequestError as err:
        click.secho(
            f"\nThe description for {permalink} was not updated on {gazelle_site.site_string} ({err}). "
            "Paste this in by hand:",
            fg="red",
            bold=True,
        )
        click.echo(bbcode)


async def post_upload_spectral_check(
    gazelle_site: "BaseGazelleApi",
    path: str,
    torrent_id: int,
    spectral_ids: dict[int, str] | None,
    track_data: dict[str, Any],
    source: str | None,
    source_url: str | None,
    format: str = "FLAC",
    uploads: SpectralUploads | None = None,
    hybrid_note: str | None = None,
) -> tuple[bool, str | None, dict[int, list[str]] | None, dict[int, str] | None]:
    """Generate and add spectrals after upload.

    As this is post upload, we have time to ask if this is a lossy master.

    Args:
        gazelle_site: The tracker API instance.
        path: Path to the album folder.
        torrent_id: The torrent ID.
        spectral_ids: Spectral IDs.
        track_data: Track information.
        source: Media source.
        source_url: Source URL.
        format: Audio format.
        uploads: The spectral uploads of the upload run this check is part of, for its other trackers to reuse.
            Without one, the spectrals are only for this tracker.
        hybrid_note: The note of the approval report the tracker wants for the torrent as a hybrid WEB release,
            held back from its upload (hybrid_report): it goes in this check's lossy report, or alone without one.

    Returns:
        Tuple of (lossy_master, lossy_comment, spectral_urls, spectral_ids).
    """
    if uploads is None:
        uploads = SpectralUploads(path, [gazelle_site.site_code])
    # The uploaded torrent seeds from path: the check must not offer to delete it.
    lossy_master, spectral_ids = await check_spectrals(
        path,
        track_data,
        None,
        spectral_ids,
        force_prompt_lossy_master=True,
        format=format,
        hosts=uploads.hosts_text(),
        offer_deletion=False,
    )
    if not lossy_master and not spectral_ids:
        # Nothing to upload, for any tracker: the spectrals made for the check go, before a torrent could take them.
        await uploads.close()
        await _report_hybrid_alone(gazelle_site, torrent_id, source, hybrid_note, source_url)
        return False, None, None, None

    lossy_comment = None
    if lossy_master:
        lossy_comment = await generate_lossy_approval_comment(
            source_url, list(track_data.keys()), force_prompt_lossy_master=True
        )
        click.echo()

    try:
        spectral_urls = await uploads.urls_for(gazelle_site.site_code, spectral_ids)
    except SpectralsNotUploaded as failure:
        if not await _go_on_after_failed_spectrals(
            gazelle_site, path, torrent_id, failure, bool(lossy_master), uploads
        ):
            if lossy_master:
                # The user reports it by hand once the spectrals are up: the note goes in that report.
                say_held_note(hybrid_note)
            else:
                # No lossy report: the note needs no spectrals.
                await _report_hybrid_alone(gazelle_site, torrent_id, source, hybrid_note, source_url)
            return bool(lossy_master), lossy_comment, None, spectral_ids
        spectral_urls = None

    if spectral_urls:
        await _add_spectrals_to_description(gazelle_site, torrent_id, make_spectral_bbcode(spectral_ids, spectral_urls))

    if lossy_master or hybrid_note:
        await report_lossy_master(
            gazelle_site,
            torrent_id,
            spectral_urls,
            spectral_ids,
            source,
            approval_comment(hybrid_note, lossy_comment),
            source_url,
            hybrid_alone=not lossy_master,
        )
    return bool(lossy_master), lossy_comment, spectral_urls, spectral_ids


async def _report_hybrid_alone(
    gazelle_site: "BaseGazelleApi", torrent_id: int, source: str | None, hybrid_note: str | None, source_url: str | None
) -> None:
    """File the approval report of a hybrid WEB torrent with its note alone, when it has one (hybrid_report)."""
    if hybrid_note:
        await report_lossy_master(
            gazelle_site, torrent_id, None, None, source, hybrid_note, source_url, hybrid_alone=True
        )
