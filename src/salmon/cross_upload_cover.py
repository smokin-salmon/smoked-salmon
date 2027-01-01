"""The cover a cross-upload sends, and the images it uploads.

An existing group has its cover, so it is sent none, as `up` sends it none. A cover TARGET cannot show is on an
image host that shut down (#1306), or on a tracker's own host that TARGET's pages cannot show (#1344): before anything
about the upload is sent, a new group gets another one, the folder's own, an image URL the user gives, or none. The
release's folder is only read.
"""

import os
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from urllib.parse import urlsplit

import anyio
import asyncclick as click
from yarl import URL

from salmon import cfg, dryrun, interaction
from salmon.config.image_hosts import retired_host
from salmon.cross_upload_files import SourceFiles
from salmon.errors import ImageUploadFailed, UploadError
from salmon.images import HOSTS
from salmon.images import red as red_images
from salmon.images.files import NotAnImage, check_image
from salmon.tagger.cover import fetch_cover_image, find_cover, find_embedded_front_cover
from salmon.trackers.base import BaseGazelleApi
from salmon.uploader.cover_upload import red_api_for_covers
from salmon.uploader.given_images import url_refusal


class UnshownCover(NamedTuple):
    """SOURCE's cover that TARGET cannot show, and why: a new group gets another one."""

    host: str  # Where the cover is
    shut_down: bool  # The host shut down; else it is a tracker's that TARGET's pages cannot show

    def question(self, source: BaseGazelleApi, target: BaseGazelleApi) -> str:
        """What is said before the new group's cover is asked for."""
        said = f"The cover on {source.site_string} is on {self.host}, which"
        if self.shut_down:
            return f"{said} has shut down, so {target.site_string} can't show it."
        return f"{said} {target.site_string} cannot show."

    def note(self, target: BaseGazelleApi) -> str:
        """What the plan says about it."""
        why = "has shut down" if self.shut_down else f"{target.site_string} cannot show"
        return f"cover: on {self.host}, which {why}: a new group needs another one"


async def upload_image(content: bytes, suffix: str, shown: str, target: BaseGazelleApi, host: str) -> str:
    """Upload an image to one of TARGET's hosts and give its URL. A dry run uploads nothing.

    Args:
        suffix: The file suffix the content calls for (".jpg").
        shown: What the image is called in messages.

    Raises:
        UploadError: If the upload fails or the host gives no usable URL.
    """
    with TemporaryDirectory() as directory:
        image_path = Path(directory) / f"image{suffix}"
        await anyio.Path(image_path).write_bytes(content)
        if dryrun.active():
            dryrun.say(f"not uploading {shown} to {host}.")
            return dryrun.image_url(str(image_path), host)
        try:
            async with red_api_for_covers(target, host) as red_api:
                uploader = red_images.ImageUploader(red_api) if host == "red" else HOSTS[host].ImageUploader()
                new_url, _ = await uploader.upload_file(str(image_path))
        except (ImageUploadFailed, ValueError) as error:
            raise UploadError(f"could not upload {shown} to {host}: {error}") from None
    if new_url is None or _web_host(new_url) is None:
        raise UploadError(f"{host} gave no usable URL for {shown}")
    return new_url


def _web_host(url: str) -> str | None:
    """The host of an http:// or https:// URL, or None for anything else, one that cannot be read included."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # Raises for a port that is no number
    except ValueError:
        return None
    return parts.hostname if parts.scheme in ("http", "https") else None


def cover_posts_to_red(unshown: UnshownCover | None, target: BaseGazelleApi) -> int:
    """The POSTs to RED a replacement cover can take: one when TARGET's cover host is RED's image host.

    A replacement that fails is uploaded again only if the user answers again.
    """
    return int(unshown is not None and cfg.image.host_for(target.site_code, "cover_uploader") == "red")


async def settle_cover(
    data: dict,
    rehost: list[tuple[str, str]],
    *,
    existing_group: bool,
    unshown: UnshownCover | None,
    source: BaseGazelleApi,
    target: BaseGazelleApi,
    folder: str,
    files: SourceFiles | None,
    is_tracker_url: Callable[[str], bool],
) -> list[tuple[str, str]]:
    """Set the cover in data's upload form, once the group question is answered.

    Args:
        rehost: The (field, URL) of each SOURCE image to rehost.
        unshown: The cover, if TARGET cannot show it.
        folder: The release's folder, only read.
        files: The source torrent's files, the only ones taken from the folder.
        is_tracker_url: Whether a URL is on a tracker's site, which nothing is fetched from here.

    Returns:
        The images still to rehost.

    Raises:
        UploadError: A new group needs another cover and gets none: to stop the run.
    """
    if existing_group:
        data.pop("image", None)
        return [(field, url) for field, url in rehost if field != "image"]
    if unshown is not None:
        if url := await _replacement(unshown, source, target, folder, files, is_tracker_url):
            data["image"] = url
        else:
            data.pop("image", None)
    return rehost


class _OwnCover(NamedTuple):
    """The cover the release itself has."""

    label: str  # What the question offers
    name: str  # What messages call it
    suffix: str
    content: bytes


def _own_cover(folder: str, files: SourceFiles | None) -> _OwnCover | None:
    """The folder's cover file, else the first FLAC's embedded front cover; None with neither.

    An image the source torrent doesn't list is not taken from the folder (#1232).
    """
    match = find_cover(folder, only=None if files is None else files.paths)
    if match is not None and os.path.isfile(match.path):
        name = os.path.basename(match.path)
        try:
            check_image(match.path)
            content = Path(match.path).read_bytes()
        except NotAnImage as error:
            click.secho(f"Not using {name}: {error}.", fg="red")
        except OSError as error:
            click.secho(f"Could not read {name} ({error.strerror}).", fg="red")
        else:
            suffix = os.path.splitext(name)[1].lower()
            return _OwnCover(f"use the folder's cover: {name}", name, suffix, content)
    # Every FLAC in the folder is the torrent's: one it doesn't list refuses the release (cross_upload_files).
    if embedded := find_embedded_front_cover(folder):
        extension, content = embedded
        return _OwnCover("use the cover embedded in the audio files", "the embedded cover", f".{extension}", content)
    return None


async def _replacement(
    unshown: UnshownCover,
    source: BaseGazelleApi,
    target: BaseGazelleApi,
    folder: str,
    files: SourceFiles | None,
    is_tracker_url: Callable[[str], bool],
) -> str | None:
    """The new group's cover in place of one TARGET cannot show, or None to go on without one.

    -yyy takes the release's own cover. A failed answer is asked again, never retried by itself.

    Raises:
        UploadError: The user stops, or with -yyy there is no cover to take or its upload failed.
    """
    own = _own_cover(folder, files)
    host = cfg.image.host_for(target.site_code, "cover_uploader")
    said = unshown.question(source, target)

    async def upload_own(cover: _OwnCover) -> str:
        click.secho(f"Uploading {cover.name} to {host}...", fg="yellow")
        return await upload_image(cover.content, cover.suffix, cover.name, target, host)

    if await interaction.assume_defaults():
        click.secho(f"\n{said}", fg="yellow")
        refused = "Not uploading a new group without a cover image with -yyy (upload.yes_all)"
        if own is None:
            raise UploadError(f"{refused}: neither the folder nor its files give one")
        try:
            return await upload_own(own)
        except UploadError as error:
            raise UploadError(f"{refused}: {error}") from None

    while True:
        choice = await _ask(said, own)
        if choice == "n":
            return None
        if choice == "a":
            raise UploadError("no cover for the new group")
        try:
            if choice == "f" and own is not None:
                return await upload_own(own)
            url = await interaction.prompt(click.style("Image URL", fg="magenta"), default="", show_default=False)
            if url := url.strip():
                return await _cover_from_url(url, target, host, is_tracker_url)
        except UploadError as error:
            click.secho(str(error), fg="red")


async def _ask(said: str, own: _OwnCover | None) -> str:
    """Ask what a new group's cover is to be: "f" (offered with a cover of its own only), "u", "n" or "a"."""
    choices = {"f": own.label} if own is not None else {}
    choices |= {"u": "give an image URL", "n": "go on without a cover", "a": "stop"}
    default = "f" if own is not None else "a"
    line = "   ".join(f"[{key}] {label}" for key, label in choices.items())
    options = interaction.Options(
        tuple(
            interaction.Option(key, label[0].upper() + label[1:], action=key == "a") for key, label in choices.items()
        )
    )
    while True:
        answer = await interaction.prompt(
            click.style(f"\n{said}\n{line}   (default {default})", fg="magenta"),
            default=default,
            show_default=False,
            options=options,
        )
        if (choice := answer.strip().lower()) in choices:
            return choice
        click.secho(f"Answer {', '.join(choices)}.", fg="red")


async def _cover_from_url(url: str, target: BaseGazelleApi, host: str, is_tracker_url: Callable[[str], bool]) -> str:
    """The cover URL to send for an image URL the user gives.

    One of salmon's image hosts that TARGET shows is sent as it is. Any other image is fetched and uploaded to
    TARGET's cover host.

    Raises:
        UploadError: Saying why the URL gives no cover.
    """
    if gone := retired_host(url):
        raise UploadError(f"{gone} has shut down: give an image on another host")
    if (hostname := _web_host(url)) is None:
        raise UploadError("That is not an http:// or https:// URL")
    if url_refusal(url, (target.site_code,)) is None:
        return url
    try:
        # As aiohttp will read it: full-width letters and dots in a host name become plain ones.
        sent_to = str(URL(url))
    except ValueError:
        raise UploadError("That is not an http:// or https:// URL") from None
    if is_tracker_url(sent_to):
        # A tracker is only ever asked through its client, with its rate limit.
        raise UploadError(f"{hostname} is on a tracker's site: give an image on another host")
    try:
        content = await fetch_cover_image(url, refuses_redirect=is_tracker_url)
    except ValueError:
        content = None
    if content is None:
        raise UploadError("No cover from that URL")
    suffix = ".png" if content.startswith(b"\x89PNG") else ".jpg"
    shown = f"the image from {hostname}"
    click.secho(f"Uploading {shown} to {host}...", fg="yellow")
    return await upload_image(content, suffix, shown, target, host)
