import asyncio
import contextlib
import html
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib import parse

import anyio
import asyncclick as click

import salmon.checks
import salmon.converter
import salmon.play
import salmon.search
import salmon.sources
import salmon.tagger
import salmon.trackers
import salmon.uploader
from salmon import cfg, interaction
from salmon.common import clipboard_copy, commandgroup, get_audio_files
from salmon.common.files import AlbumPath, rewrite_refusal
from salmon.common.numbers import padded_number
from salmon.common.redaction import redact_secrets
from salmon.common.strings import numeric_id
from salmon.config import find_config_path, get_default_config_path, get_user_cfg_path
from salmon.constants import OPTIONAL_TOOLS, REQUIRED_TOOLS
from salmon.errors import UploadError
from salmon.sources.tidal import credentials_configured as tidal_credentials_configured
from salmon.tagger.audio_info import gather_audio_info, recompress_path
from salmon.tagger.combine import combine_metadatas
from salmon.tagger.metadata import clean_metadata, remove_various_artists
from salmon.tagger.retagger import append_guests_to_track_titles, create_artist_str, create_remixer_list
from salmon.tagger.sources import METASOURCES, run_metadata
from salmon.tagger.sources.base import artists_from_tracks
from salmon.trackers.connection import check_trackers
from salmon.uploader.description import album_credit_names, listed_titles, tracklist_description
from salmon.uploader.description_context import Credit, TracklistLine
from salmon.uploader.description_samples import SAMPLES, Sample, sample_description
from salmon.uploader.description_templates import check_templates
from salmon.uploader.seedbox import config_args, seedbox_secrets
from salmon.uploader.spectrals import (
    check_spectrals,
    get_spectrals_path,
    handle_spectrals_upload_and_deletion,
    post_upload_spectral_check,
)
from salmon.uploader.torrent_client import TorrentClientGenerator

_RCLONE_CHECK_SECONDS = 10


def format_spectral_urls(filenames: list[str], spectral_urls: dict[int, list[str]], bbcode: bool) -> str:
    """What ``salmon specs`` prints for uploaded spectrals, and so does the web interface: a line per track.

    Args:
        filenames: The album's audio files, in track order; a spectral ID counts from 1 into them.
        spectral_urls: Each spectral ID's image URLs.
        bbcode: Whether to give each track as a hidden BBCode block (``specs -f``) instead of ``name: urls``.
    """
    lines: list[str] = []
    for spec_id, urls in spectral_urls.items():
        if bbcode:
            lines.append(f"[hide={filenames[spec_id - 1]}][img={'][img='.join(urls)}][/hide]")
        else:
            lines.append(f"{filenames[spec_id - 1]}: {' '.join(urls)}")
    return "\n".join(lines)


@commandgroup.command()
@click.argument("path", type=AlbumPath(exists=True, file_okay=False), nargs=1)
@click.option("--no-delete-specs", "-nd", is_flag=True)
@click.option("--format-output", "-f", is_flag=True)
async def specs(path: str, no_delete_specs: bool, format_output: bool) -> None:
    """Generate and open spectrals for a folder."""
    audio_info = gather_audio_info(path)
    _, sids = await check_spectrals(path, audio_info, check_lma=False)
    spath = get_spectrals_path(path)
    spectral_urls = await handle_spectrals_upload_and_deletion(spath, sids, delete_spectrals=not no_delete_specs)

    if spectral_urls:
        output = format_spectral_urls(list(audio_info.keys()), spectral_urls, format_output)
        click.secho(output)
        if cfg.upload.description.copy_uploaded_url_to_clipboard:
            clipboard_copy(output)

    if no_delete_specs:
        click.secho(f"Spectrals saved to {spath}", fg="green")


def _url_host(url: str) -> str:
    """Only the host of an argument: an unsupported URL may hold a passkey or an authkey."""
    try:
        return parse.urlsplit(url).hostname or "not a URL"
    except ValueError:
        return "not a URL"


def descgen_refusals(urls: Sequence[str], folders: bool = True) -> list[str]:
    """Why ``salmon descgen`` will not take these arguments: one message per URL that no source's scraper takes.

    Args:
        urls: The arguments.
        folders: Whether to tell an argument that is a folder on this machine from one that is not. The web
            interface does not: it would say what exists outside the folders it may show.
    """
    unsupported = [
        (position, url)
        for position, url in enumerate(urls, 1)
        if not any(source.Scraper.regex.match(url) for source in METASOURCES.values())
    ]
    sources = ", ".join(METASOURCES)
    # An unsupported URL is never echoed: a tracker link holds a passkey in its path or an authkey in its query.
    return [
        f"{url} is a folder; descgen takes release URLs from {sources}. `salmon up` writes the description itself."
        if folders and os.path.isdir(url)
        else f"Argument {position} ({_url_host(url)}) is not a release URL descgen supports. "
        f"It takes URLs from {sources}."
        for position, url in unsupported
    ]


async def build_description(urls: Sequence[str]) -> str:
    """What ``salmon descgen`` makes, and so does the web interface: the BBCode description of the releases at these
    URLs, their metadata combined. Fetches each URL once; the URLs are ones ``descgen_refusals`` accepts."""
    # Kept for the merge, so it weighs the stores' credits as salmon up's does.
    tasks = [run_metadata(url, return_source_name=True, for_merge=True) for url in urls]
    metadatas = await asyncio.gather(*tasks)
    metadata = clean_metadata(combine_metadatas(*((s, m) for m, s in metadatas)))
    # As salmon up does: the album's artists from the tracks' cleaned credits.
    metadata["artists"], metadata["tracks"] = artists_from_tracks(metadata["tracks"])
    remove_various_artists(metadata)

    multi_disc = len(metadata["tracks"]) > 1
    numbered = [(dnum, tnum, track) for dnum, disc in metadata["tracks"].items() for tnum, track in disc.items()]
    if cfg.upload.formatting.guests_in_track_title:
        for _dnum, _tnum, track in numbered:
            track["title"] = append_guests_to_track_titles(track)
    # A remixer the store doesn't credit was read from a title (by the merge, or Tidal's parser): the tracklist reads
    # the title itself, as REMIXER holds only the credited ones (create_remixer_list).
    tracks = [
        (
            [
                *((name, role) for name, role in track["artists"] if role != "remixer"),
                *((name, "remixer") for name in create_remixer_list(track)),
            ],
            track["title"],
        )
        for _dnum, _tnum, track in numbered
    ]
    titles, remixers = listed_titles(
        tracks,
        album_credit_names(metadata),
        metadata.get("rls_type"),
    )
    lines: list[TracklistLine] = []
    for (dnum, tnum, track), (credits, _title), bare in zip(numbered, tracks, titles, strict=True):
        number = padded_number(str(tnum))
        if multi_disc:
            number = f"{padded_number(str(dnum))}-{number}"
        if bare is None:
            title, artist = track["title"], create_artist_str(track["artists"])
        else:
            title, artist = bare, None
        # Most stores give no length, and a store's 0 is no length either.
        credited = tuple(Credit(name, role) for name, role in credits)
        lines.append(TracklistLine(number, title, artist, track.get("duration") or None, credited))
    return tracklist_description(lines, metadata["comment"], metadata["urls"], remixers, metadata)


@commandgroup.command()
@click.argument("urls", type=click.STRING, nargs=-1)
@click.option(
    "--sample",
    type=click.Choice(SAMPLES),
    help="Write a sample release with your templates instead, every variable filled: the group description, or a "
    "lossless torrent's, a lossy encode's, a hybrid's or a DSD torrent's. Takes no URLs and sends no request.",
)
async def descgen(urls: tuple[str, ...], sample: Sample | None = None) -> None:
    """Generate a description from metadata sources, or from a sample release (--sample)."""
    if sample is not None and urls:
        click.secho("--sample takes no URLs: it writes salmon's sample release.", fg="red")
        raise click.exceptions.Exit(1)
    if sample is None and not urls:
        click.secho("You must specify at least one URL, or --sample", fg="red")
        return

    # Checked before any scrape starts, so a bad argument sends no request and ends without a traceback.
    if refusals := descgen_refusals(urls):
        for refusal in refusals:
            click.secho(refusal, fg="red")
        raise click.exceptions.Exit(1)
    check_templates()

    description = sample_description(sample) if sample is not None else await build_description(urls)
    click.secho("\nDescription:\n", fg="yellow", bold=True)
    click.echo(description)
    if cfg.upload.description.copy_uploaded_url_to_clipboard:
        clipboard_copy(description)


@commandgroup.command()
@click.argument("path", type=AlbumPath(exists=True, file_okay=False))
async def compress(path: str) -> None:
    """Recompress a directory of FLACs to level 8."""
    if (refusal := compress_refusal(path)) is not None:
        click.secho(refusal, fg="red")
        raise click.Abort
    try:
        await recompress_flacs(path)
    except UploadError as e:
        click.secho(str(e), fg="red")
        raise click.exceptions.Exit(1) from e


def compress_refusal(path: str) -> str | None:
    """Why ``salmon compress`` will not recompress this folder, which it does in place; None if it will."""
    if (refusal := rewrite_refusal(path)) is not None:
        return f"Not recompressing {path}: {refusal}."
    return None


async def recompress_flacs(path: str) -> int:
    """What ``salmon compress`` runs, and so does the web interface: the folder's FLACs recompressed in place.

    Returns:
        How many FLACs were recompressed (none, and a message, if the folder has none).

    Raises:
        UploadError: The folder is one ``compress_refusal`` refuses, holds a folder that cannot be read, or a file
            failed to recompress.
    """
    if (refusal := compress_refusal(path)) is not None:
        raise UploadError(refusal)
    flac_files = [f for f in get_audio_files(path) if f.lower().endswith(".flac")]
    if not flac_files:
        click.secho("No flacs found to recompress. Skipping...", fg="red")
        return 0
    await recompress_path(path, files=flac_files)
    return len(flac_files)


@commandgroup.command()
@click.option(
    "--torrent-id",
    "-i",
    default=None,
    help="Torrent id or URL, tracker from URL will overule -t flag.",
)
@click.option(
    "--tracker",
    "-t",
    help=f"Tracker choices: ({'/'.join(salmon.trackers.tracker_list)})",
)
@click.argument(
    "path",
    type=AlbumPath(exists=True, file_okay=False),
    nargs=1,
    default=".",
)
async def checkspecs(tracker: str | None, torrent_id: str | None, path: str) -> None:
    """Check and upload spectrals of a given torrent.

    Based on local files, not the ones on the tracker.
    By default checks the folder the script is run from.
    Can add spectrals to a torrent description and report a torrent as lossy web.
    """
    torrent_id_input: str = torrent_id or ""
    if not torrent_id_input:
        click.secho("No torrent id provided.", fg="red")
        torrent_id_input = await interaction.prompt(
            click.style(
                """Input a torrent id or a URL containing one.
                Tracker in a URL will override -t flag.""",
                fg="magenta",
                bold=True,
            ),
        )

    if "/torrents.php" in torrent_id_input:
        base_url = parse.urlparse(torrent_id_input).netloc
        if base_url in salmon.trackers.tracker_url_code_map:
            # this will overide -t tracker
            tracker = salmon.trackers.tracker_url_code_map[base_url]
        else:
            click.echo("Unrecognised tracker!")
            raise click.Abort
        query = parse.parse_qs(parse.urlparse(torrent_id_input).query)
        torrent_id_int = numeric_id(query.get("torrentid", [""])[0].strip())
    else:
        torrent_id_int = numeric_id(torrent_id_input.strip())
    if torrent_id_int is None:
        click.echo("Not a valid torrent!")
        raise click.Abort

    tracker = await salmon.trackers.validate_tracker(None, "tracker", tracker)
    gazelle_site = salmon.trackers.get_class(tracker)()
    req = await gazelle_site.api_call("torrent", params={"id": torrent_id_int})
    path = os.path.join(path, html.unescape(req["torrent"]["filePath"]))
    source_url = None
    source = req["torrent"]["media"]
    click.echo(f"Generating spectrals for {source} sourced: {path}")
    track_data = gather_audio_info(path)
    await post_upload_spectral_check(gazelle_site, path, torrent_id_int, None, track_data, source, source_url)


def _backup_config(config_path: Path) -> Path:
    """Copy the config to the first free `<name>.bak.N` beside it, with its permissions, and return that path.

    The config stays where it is. A backup name is created exclusively: one taken meanwhile (another reset at the same
    time) is skipped, never overwritten.
    """
    backup_index = 1
    while True:
        backup = config_path.with_name(f"{config_path.name}.bak.{backup_index}")
        try:
            # 0o600 until the config's own mode is copied: it holds API keys and cookies.
            dst = open(backup, "xb", opener=lambda path, flags: os.open(path, flags, 0o600))  # noqa: SIM115
        except FileExistsError:
            backup_index += 1
            continue
        try:
            with dst, config_path.open("rb") as src:
                shutil.copyfileobj(src, dst)
            shutil.copymode(config_path, backup)
        except BaseException:
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)
            raise
        return backup


def _reset_config(config_path: Path) -> Path:
    """Replace the config with the short template, keeping a copy of the old one. Returns the template's path.

    The template is copied beside the config under a name of its own (readable by its owner only: it is about to hold
    API keys) and the old config is copied to its backup; only then does the template take the config's place, in one
    step (os.replace). The config is never missing: a reset that fails or is stopped before the swap leaves it as it
    was and removes the files it wrote; one stopped after the swap keeps the backup.
    """
    template = get_default_config_path()
    handle, name = tempfile.mkstemp(dir=config_path.parent, prefix=f"{config_path.name}.", suffix=".new")
    os.close(handle)
    staged = Path(name)
    backup = None
    try:
        shutil.copyfile(template, staged)  # keeps mkstemp's 0o600, not the template's mode
        if config_path.exists():
            backup = _backup_config(config_path)
        os.replace(staged, config_path)
    except BaseException:
        # Read from the disk, not from how far the code got: os.replace consumes the staged file, so a staged file
        # still there means the old config is still in place and its backup is a spare copy.
        if staged.exists():
            for leftover in (backup, staged):
                if leftover:
                    with contextlib.suppress(OSError):
                        leftover.unlink(missing_ok=True)
        raise
    if backup:
        click.secho(f"The old config is saved as {backup}", fg="yellow")
    return template


@commandgroup.command()
@click.option(
    "--tracker",
    "-t",
    type=click.Choice(salmon.trackers.tracker_list, case_sensitive=False),
    help=f"Choices: ({'/'.join(salmon.trackers.tracker_list)})",
)
@click.option(
    "--metadata",
    "-m",
    is_flag=True,
    help="Test metadata sources connections (Discogs, Tidal, Qobuz).",
)
@click.option(
    "--seedbox",
    "-s",
    is_flag=True,
    help="Test seedbox connections.",
)
@click.option(
    "--reset",
    "-r",
    is_flag=True,
    help="Reset the config file to the default template. Will create a backup of the current config file.",
)
async def checkconf(tracker: str | None, metadata: bool, seedbox: bool, reset: bool) -> None:
    """Check config and connection to trackers, metadata sources, and seedbox.

    Will output debug information if the connection fails.
    Use the -r flag to reset/create the whole config file.
    Use the -m flag to test metadata sources connections.
    Use the -s flag to test seedbox connections.
    """
    click.echo(f"Config file: {find_config_path()}")

    if reset:
        click.secho("Resetting new config.toml file", fg="cyan", bold=True)

        try:
            config_template = _reset_config(find_config_path())
        except OSError as e:
            click.secho(f"Error: {e}", fg="red")
            raise click.exceptions.Exit(1) from e

        click.secho(
            "A new config.toml file has been created from the template. Please update it with your custom settings.",
            fg="green",
        )
        click.echo(
            f"Every other setting is in {os.path.join(os.path.dirname(config_template), 'config.reference.toml')}."
        )
        return

    # Test trackers if no specific test type is requested or if tracker is specified
    if not (metadata or seedbox) or tracker:
        await check_trackers([tracker] if tracker else salmon.trackers.tracker_list)

    # Test metadata sources
    if metadata or not (tracker or seedbox):
        await _test_metadata_sources()

    # Test seedbox connections
    if seedbox or not (tracker or metadata):
        await _test_seedbox_connections()


def _iter_which(deps: list[str]) -> None:
    """Check and display which dependencies are installed.

    Args:
        deps: List of dependency names to check.
    """
    for dep in deps:
        present = shutil.which(dep)
        if present:
            click.secho(f"{dep} ✓", fg="green")
        else:
            click.secho(f"{dep} ✘", fg="red")


async def _test_metadata_sources() -> None:
    """Test metadata sources connections (Discogs, Tidal, Qobuz)."""
    click.secho("\n[ Testing Metadata Sources ]", fg="cyan", bold=True)

    metadata_sources: dict[str, dict[str, Any]] = {
        "Discogs": {
            "class": salmon.sources.DiscogsBase,
            "test_url": "https://www.discogs.com/release/432932",
            "config_check": lambda: bool(cfg.metadata.discogs_token),
        },
        "Tidal": {
            "class": salmon.sources.TidalBase,
            "test_url": "http://www.tidal.com/album/75194842",
            "config_check": tidal_credentials_configured,
        },
        "Qobuz": {
            "class": salmon.sources.QobuzBase,
            "test_url": "https://www.qobuz.com/album/-/0886446576442",
            "config_check": salmon.sources.QobuzBase.configured,
        },
    }

    for source_name, source_info in metadata_sources.items():
        click.secho(f"\n  Testing {source_name}...", fg="yellow")

        try:
            # Check if required config is present
            if not source_info["config_check"]():
                click.secho(f"  ✖ {source_name}: Missing required configuration", fg="red", bold=True)
                continue

            # Try to initialize the source class
            source_instance = source_info["class"]()

            # For a basic connection test, try to create soup with a test URL
            try:
                await source_instance.fetch_data(source_info["test_url"])
                click.secho(f"  ✔ {source_name}: Connection successful", fg="green", bold=True)
            except Exception as inner_e:
                click.secho(f"  ✖ {source_name}: Error - {inner_e}", fg="red", bold=True)

        except Exception as e:
            click.secho(f"  ✖ {source_name}: Failed to initialize - {e}", fg="red", bold=True)

    click.secho("-" * 50, fg="yellow")


async def _test_seedbox_connections() -> None:
    """Test seedbox connections."""
    click.secho("\n[ Testing Seedbox Connections ]", fg="cyan", bold=True)

    if not cfg.seedbox:
        click.secho("  No seedboxes configured", fg="yellow")
        click.secho("-" * 50, fg="yellow")
        return

    for i, seedbox_config in enumerate(cfg.seedbox):
        if not seedbox_config.enabled:
            click.secho(f"\n  Seedbox {i + 1} ({seedbox_config.name}): Disabled", fg="yellow")
            continue

        click.secho(f"\n  Testing Seedbox {i + 1} ({seedbox_config.name})...", fg="yellow")
        click.secho(f"    Type: {seedbox_config.type}", fg="cyan")
        # An rclone remote can be a connection string carrying a password.
        secrets = seedbox_secrets(seedbox_config)
        remote = redact_secrets(seedbox_config.url, secrets)
        click.secho(f"    URL: {remote}", fg="cyan")

        try:
            # Test the torrent client initialization
            torrent_client = TorrentClientGenerator.parse_libtc_url(
                seedbox_config.torrent_client, seedbox_config.torrent_client_proxy_auth
            )
            if torrent_client.client is None:
                click.secho("    ✖ Torrent client connection failed", fg="red", bold=True)
            else:
                click.secho("    ✔ Torrent client connection successful", fg="green", bold=True)

            if seedbox_config.type == "rclone":
                if shutil.which("rclone"):
                    click.secho("    ✔ Rclone executable found", fg="green")
                    # Test access to the configured remote, not just local config presence.
                    try:
                        result = None
                        with anyio.move_on_after(_RCLONE_CHECK_SECONDS):
                            # Only the config flags: some others hide lsd's error or break it (--log-file, --combined).
                            lsd = ["rclone", "lsd", f"{seedbox_config.url}:", *config_args(seedbox_config.extra_args)]
                            # No terminal: a config password prompt, which nobody sees here, fails at once.
                            result = await anyio.run_process(lsd, stdin=subprocess.DEVNULL, check=False)
                        if result is None:
                            click.secho(
                                f"    ✖ Rclone remote '{remote}' check timed out after {_RCLONE_CHECK_SECONDS} seconds",
                                fg="red",
                                bold=True,
                            )
                        elif result.returncode == 0:
                            click.secho(f"    ✔ Rclone remote '{remote}' is accessible", fg="green", bold=True)
                        else:
                            error = result.stderr.decode(errors="replace").strip() or f"exit code {result.returncode}"
                            click.secho(
                                f"    ✖ Rclone remote '{remote}' failed: {redact_secrets(error, secrets)}",
                                fg="red",
                                bold=True,
                            )
                    except Exception as rclone_e:
                        click.secho(
                            f"    ✖ Rclone test failed: {redact_secrets(str(rclone_e), secrets)}", fg="red", bold=True
                        )
                else:
                    click.secho("    ✖ Rclone executable not found", fg="red", bold=True)

        except Exception as e:
            click.secho(f"    ✖ Seedbox test failed: {redact_secrets(str(e), secrets)}", fg="red", bold=True)

    click.secho("-" * 50, fg="yellow")


@commandgroup.command()
async def health() -> None:
    """Check the status of smoked-salmon's config files and command line dependencies."""
    try:
        config_path = find_config_path()
        click.echo(f"Config path: {config_path}")
    except FileNotFoundError:
        click.secho(f"Could not find config at {get_user_cfg_path()}", fg="red")

    click.echo()

    click.secho("Required Dependencies:", fg="cyan")
    _iter_which(REQUIRED_TOOLS)

    click.secho("\nOptional Dependencies:", fg="cyan")
    _iter_which(OPTIONAL_TOOLS)
