import contextlib
import io
import os
import re
import shutil
import stat
import uuid
from collections.abc import Callable, Collection, Iterable
from os.path import join
from typing import IO, NamedTuple, Protocol, cast

import aiohttp
import asyncclick as click
import humanfriendly
from mutagen import MutagenError, PaddingInfo
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, PictureType
from PIL import Image
from yarl import URL

from salmon import cfg, interaction
from salmon.common import get_audio_files
from salmon.common.strings import substitute_forbidden_characters
from salmon.constants import BLACKLISTED_CHARS, BLACKLISTED_FULLWIDTH_REPLACEMENTS
from salmon.errors import UploadError
from salmon.images.files import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS
from salmon.proxy import session_kwargs
from salmon.ssrf import NonPublicAddressError

# RED and OPS allow at most 1 MiB of embedded pictures plus padding per file, whatever its format.
MAX_PICTURES_AND_PADDING = humanfriendly.parse_size("1MiB")


def get_cover_from_path(path, *, lone_image: bool = True):
    """
    Search a folder for a cover image, return its path.

    The lookup is `find_cover`'s; `lone_image` is its parameter of that name.
    """
    cover = _existing_cover(path, lone_image=lone_image)
    if cover is None:
        click.secho(f"Did not find a cover in path {path}", fg="red")
    return cover


# The words that mark an image as something other than the front cover.
_NOT_A_FRONT_COVER = frozenset({"back", "disc", "cd", "inlay", "tray", "booklet", "inside", "spine", "matrix"})
_IMAGE_NAME = re.compile(r"\.(jpe?g|png)$", flags=re.IGNORECASE)
_NAMED_COVER = re.compile(r"^(cover|folder)\.(jpe?g|png)$", flags=re.IGNORECASE)
_STAND_IN = "_"


class CoverMatch(NamedTuple):
    """The folder's cover file, and how it was recognised: "named" (cover.* or folder.*), "title" (named after the
    album) or "lone" (the only image in the folder)."""

    path: str
    kind: str


def _root_images(path: str) -> list[str]:
    """The names of the jpg, jpeg and png entries in the folder's root, sorted; a hidden file is not one."""
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return []
    return [n for n in names if not n.startswith(".") and _IMAGE_NAME.search(n)]


def _comparable(name: str) -> str:
    """A name as compared with a file's stem: case-folded, with a forbidden character, its full-width form, the
    configured substitution and `_` all one character."""
    substitution = cfg.upload.formatting.blacklisted_substitution
    if substitution:
        name = name.replace(substitution, _STAND_IN)
    for sub in BLACKLISTED_FULLWIDTH_REPLACEMENTS.values():
        name = name.replace(sub, _STAND_IN)
    return " ".join(re.sub(BLACKLISTED_CHARS, _STAND_IN, name).casefold().split())


def _tagged_album(path: str) -> tuple[str, list[str]] | None:
    """The album title, and the artist names that go with it, from the first audio file that has an album tag.

    An audio file mutagen cannot read is skipped.
    """
    # Imported here: the tagger package imports this module.
    from salmon.tagger.tagfile import TagFile

    try:
        filenames = get_audio_files(path, skip_unreadable=True)
    except OSError:
        return None
    for filename in filenames:
        try:
            tags = TagFile(join(path, filename))
            title = tags.album
            artist = tags.albumartist or tags.artist
        except Exception:
            continue
        if not title or not isinstance(title, str):
            continue
        values = [artist] if isinstance(artist, str) else list(artist or [])
        names = [name for value in values for name in value.split("; ") if name.strip()]
        return title, names
    return None


def _album_names(path: str) -> set[str]:
    """The comparable names a file named after the album can carry: the title, and "artist - title" for each artist
    name and for all of them joined; each as it is and as `substitute_forbidden_characters` writes it."""
    album = _tagged_album(path)
    if album is None:
        return set()
    title, artists = album
    names = [title]
    for artist in [*artists, *(sep.join(artists) for sep in (" & ", ", ") if len(artists) > 1)]:
        names.append(f"{artist} - {title}")
    return {_comparable(form) for name in names for form in (name, substitute_forbidden_characters(name))}


def _is_front_cover_candidate(filename: str) -> bool:
    """Whether no word of the file's stem marks it as a back, disc or booklet image."""
    words = re.findall(r"[^\W_]+", os.path.splitext(filename)[0].casefold())
    return not _NOT_A_FRONT_COVER.intersection(words)


def find_cover(path: str, *, lone_image: bool = True, only: Collection[str] | None = None) -> CoverMatch | None:
    """The image in the folder's root that is its cover; the first of these that matches wins.

    1. A named cover: cover.* or folder.* (jpg, jpeg, png, in any case).
    2. A title match: a file whose stem is the album's title, or "artist - title", as its audio files' tags give it
       (case does not matter; a forbidden character, its full-width form, `_` and the configured substitution are
       one; so is the name `substitute_forbidden_characters` writes).
    3. The lone image: the folder's only image, unless a word of its name says it is a back, disc or booklet image.

    Args:
        path: The album folder.
        lone_image: Whether rule 3 applies. It is a guess: a caller that discards the artwork embedded in the
            files because the folder holds a copy turns it off.
        only: The only file names in the folder that count; the others are as if not there. None: all of them.
    """
    images = [name for name in _root_images(path) if only is None or name in only]
    for name in images:
        if _NAMED_COVER.match(name):
            return CoverMatch(join(path, name), "named")
    # A folder is no image of the album, whatever its name.
    images = [name for name in images if os.path.isfile(join(path, name))]
    if not images:
        return None
    if names := _album_names(path):
        for name in images:
            if _comparable(os.path.splitext(name)[0]) in names:
                return CoverMatch(join(path, name), "title")
    if lone_image and len(images) == 1 and _is_front_cover_candidate(images[0]):
        return CoverMatch(join(path, images[0]), "lone")
    return None


def _existing_cover(path: str, *, lone_image: bool = True) -> str | None:
    """The folder's cover image file, as get_cover_from_path finds it, without saying when there is none."""
    match = find_cover(path, lone_image=lone_image)
    return match.path if match else None


async def offer_cover_rename(path: str) -> None:
    """Offer to rename the image that is the folder's cover, but not named for it, to cover.<extension>.

    Does nothing when the folder's cover is a named one, or it has none. A folder that may hold a library album is
    left as it is, without asking. A no leaves the file under its own name, and it is used as it is; an error from
    the rename is said, and the file is left too. A lone image is not offered while a file has oversized embedded
    pictures: a cover file named so would stand for them when they are stripped, and a lone image is a guess, so
    the embedded front cover is extracted first, as it is for a folder with no cover file.

    Only a step that runs before any torrent is made from the folder may call this: a rename later would change a
    folder a torrent was made from.
    """
    match = find_cover(path)
    if match is None or match.kind == "named" or cfg.directory.protects(path):
        return
    if match.kind == "lone" and find_oversized_pictures(path):
        return
    filename = os.path.basename(match.path)
    new_name = ("c" if cfg.upload.formatting.lowercase_cover else "C") + "over" + os.path.splitext(filename)[1]
    if not (
        await interaction.assume_defaults()
        or await interaction.confirm(f"Rename {filename} to {new_name}, so it is the cover?", default=True)
    ):
        return
    try:
        os.rename(match.path, join(path, new_name))
    except OSError as e:
        click.secho(f"Could not rename {filename} to {new_name} ({e}); using it under its own name.", fg="red")
        return
    click.secho(f"Renamed {filename} to {new_name}", fg="green")


def extract_embedded_cover(path: str, only: str | None = None) -> str | None:
    """The folder's cover file: its own, else the first embedded front cover saved as one; None if neither.

    With `only`, a file name in the folder, that file alone is looked at for an embedded cover.
    """
    # No lone image: an embedded cover is saved so that stripping or re-encoding the files does not lose the artwork,
    # and a lone image is a guess that may not be the front cover.
    if existing := _existing_cover(path, lone_image=False):
        return existing
    embedded = find_embedded_front_cover(path, only)
    if not embedded:
        return None
    extension, data = embedded
    cover_path = os.path.join(path, f"cover.{extension}")
    _write_whole_file(cover_path, data)
    click.secho(f"Extracted embedded cover to: {cover_path}", fg="yellow")
    return cover_path


async def download_cover_if_nonexistent(path: str, cover_url: str | None) -> tuple[str | None, bool | None]:
    """Download cover if not already present in folder.

    Args:
        path: Source folder path.
        cover_url: URL for cover image to download.

    Returns:
        Tuple of (cover_path, was_downloaded). Both None if failed.
    """
    # use local file if matches filter
    cover_path = get_cover_from_path(path)
    if cover_path:
        click.secho(f"\nUsing existing cover image found: {cover_path}...", fg="yellow")
        return cover_path, False
    # use url provided
    if cover_url:
        click.secho("\nDownloading Cover Image...", fg="yellow")
        cover_path = await _download_cover(path, cover_url)
        if cover_path:
            return cover_path, True
    # fall back to an embedded FLAC front cover
    cover_path = extract_embedded_cover(path)
    if cover_path:
        return cover_path, True
    click.secho("\nNo existing Cover Image found in Source Folder, no Cover Image downloaded", fg="red")
    return None, None


def find_embedded_front_cover(path: str, only: str | None = None) -> tuple[str, bytes] | None:
    """Find the first FLAC (by `get_audio_files` order) with an embedded front cover.

    Only the first FLAC that has a front cover picture is considered; if that picture cannot be
    read as an image, no fallback to another FLAC is attempted. A FLAC mutagen cannot read is skipped:
    sanitizing looks here before it re-encodes files that may be damaged.

    Args:
        path: The release folder.
        only: A file name in the folder: look at that file alone.

    Returns:
        The extension and bytes to save the cover as a file, or None if no FLAC has a usable one.
    """
    for filename in [only] if only else get_audio_files(path):
        if not filename.lower().endswith(".flac"):
            continue
        try:
            audio = FLAC(os.path.join(path, filename))
        except (MutagenError, OSError):
            continue
        for picture in audio.pictures:
            if picture.type == PictureType.COVER_FRONT:
                return _as_cover_file(picture)
    return None


def _is_valid_cover(cover_path: str | IO[bytes]) -> bool:
    """Check if the file at cover_path is a valid JPEG or PNG image.

    Args:
        cover_path: Path to the image file, or the image file itself.

    Returns:
        True if the file is a valid JPEG or PNG image.
    """
    try:
        with Image.open(cover_path) as image:
            mime = image.get_format_mimetype()
            # Read from the header: a small file can claim pixels that would take gigabytes to load.
            if image.width * image.height > MAX_IMAGE_PIXELS:
                return False
            # Every pixel: a download cut off with no Content-Length still has a valid header.
            image.load()
    except Exception:
        return False
    return mime in ("image/jpeg", "image/png")


class _RefusedRedirect(aiohttp.ClientError):
    """A redirect the caller refuses, before the request it would make."""


def _redirect_check(refuses: Callable[[str], bool]) -> aiohttp.TraceConfig:
    """Stop a session's request at a redirect whose target `refuses` takes: nothing is sent there."""

    async def check(_session: object, _context: object, params: aiohttp.TraceRequestRedirectParams) -> None:
        # The headers aiohttp itself follows.
        location = params.response.headers.get("Location") or params.response.headers.get("URI")
        if not location:
            return
        try:
            target = str(params.url.join(URL(location)))
        except ValueError:
            raise _RefusedRedirect("it redirects to a URL that cannot be read") from None
        if refuses(target):
            raise _RefusedRedirect("it redirects to a tracker's site")

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(check)
    return trace


async def fetch_cover_image(cover_url: str, *, refuses_redirect: Callable[[str], bool] | None = None) -> bytes | None:
    """Download a cover image, within the size an image may have, and through salmon web's address guard.

    Args:
        cover_url: URL to download from.
        refuses_redirect: Whether a URL it redirects to is one nothing may be sent to, a tracker's: the redirect
            is then not followed. None follows them all.

    Returns:
        The content of a JPEG or PNG image, or None, having said why.
    """
    headers = {"User-Agent": "smoked-salmon-v1"}
    timeout = aiohttp.ClientTimeout(total=30)
    data = bytearray()
    traces = [] if refuses_redirect is None else [_redirect_check(refuses_redirect)]
    try:
        async with (
            # No proxy service, but salmon web's guard (salmon.ssrf): the URL comes from a store's page.
            aiohttp.ClientSession(timeout=timeout, trace_configs=traces, **session_kwargs(None)) as session,
            session.get(cover_url, headers=headers) as response,
        ):
            if response.status >= 400:
                click.secho(f"\nFailed to download cover image (ERROR {response.status})", fg="red")
                return None

            async for chunk in response.content.iter_chunked(64 * 1024):
                data += chunk
                if len(data) > MAX_IMAGE_BYTES:
                    limit = MAX_IMAGE_BYTES // 1024 // 1024
                    click.secho(f"\nFailed to download cover image (ERROR over {limit} MiB)", fg="red")
                    return None
    except (aiohttp.ClientError, TimeoutError) as e:
        # By type: an aiohttp error can repeat the URL, and a cover URL can be signed. salmon web's own refusal
        # names only the host.
        reason = str(e) if isinstance(e, NonPublicAddressError | _RefusedRedirect) else type(e).__name__
        click.secho(f"\nFailed to download cover image (ERROR {reason})", fg="red")
        return None

    if not _is_valid_cover(io.BytesIO(data)):
        click.secho("\nFailed to download cover image (ERROR file is not an image [JPEG, PNG])", fg="red")
        return None
    return bytes(data)


async def _download_cover(path: str, cover_url: str) -> str | None:
    """Download cover image from URL.

    Args:
        path: Directory to save the cover.
        cover_url: URL to download from.

    Returns:
        Path to downloaded cover or None on failure.
    """
    ext = os.path.splitext(cover_url)[1]
    c = "c" if cfg.upload.formatting.lowercase_cover else "C"
    cover_image_filename = c + "over" + ext
    cover_path = os.path.join(path, cover_image_filename)
    data = await fetch_cover_image(cover_url)
    if data is None:
        return None
    # Written whole: a download cut off partway would pass for the folder's cover on the next run.
    _write_whole_file(cover_path, data)

    click.secho(f"Cover image downloaded: {cover_image_filename} ", fg="yellow")
    return cover_path


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """Convert an image to RGB, the only mode JPEG can be saved as.

    A mode with transparency (RGBA, LA, or P with a transparency entry) is flattened onto a white
    background using its alpha channel as a mask, since `convert("RGB")` alone leaves transparent pixels
    black or noisy instead. A 16- or 32-bit integer mode (I;16, I;16B, I;16L, I) is scaled down to 8 bits
    first, since `convert("RGB")` alone clips instead of scaling: a typical 16-bit value like 32768 comes
    out white (255) rather than mid-grey (measured on PIL). Any other mode is converted directly.
    """
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return _eight_bit(image).convert("RGB")


def _eight_bit(image: Image.Image) -> Image.Image:
    """A 16- or 32-bit integer mode scaled down to 8 bits (convert alone clips it to white); any other as it is.

    Raises:
        ValueError: A value does not fit 16 bits: scaled as 16-bit, it would clip to white all the same.
    """
    if image.mode not in ("I", "I;16", "I;16B", "I;16L"):
        return image
    image = image.convert("I")
    low, high = cast("tuple[int, int]", image.getextrema())
    if low < 0 or high > 65535:
        raise ValueError(f"pixel values {low}..{high} do not fit 16 bits")
    return image.point(lambda v: v / 256).convert("L")


def compress_to_target_size(image, target_size):
    quality = 95

    buffer = io.BytesIO()

    while True:
        # Each attempt replaces the last one, or the sizes add up and no quality ever fits.
        buffer.seek(0)
        buffer.truncate()
        image.save(buffer, "jpeg", optimize=True, quality=quality)

        file_size = len(buffer.getvalue())

        if file_size <= target_size:
            print(f"Successfully compressed to {humanfriendly.format_size(file_size, binary=True)}")
            return buffer.getvalue()

        quality -= 5

        if quality <= 75:
            print("Quality too low, cannot compress further!")
            break


def get_8kib_padding(info: PaddingInfo):
    return humanfriendly.parse_size("8KiB")


def pictures_and_padding_size(audio: FLAC) -> int:
    """Get the bytes a FLAC spends on embedded pictures and padding, which RED's 1 MiB limit counts."""
    padding_size = sum(block.length for block in audio.metadata_blocks if block.code == 1)
    return padding_size + sum(len(picture.write()) for picture in audio.pictures)


class _EmbeddedPicture(Protocol):
    """What a FLAC's picture and an MP3's APIC frame both have; mutagen's stubs do not say so for APIC."""

    type: int
    data: bytes


def _mp3_tag(path: str) -> ID3 | None:
    """An MP3's ID3v2 tag, or None if it has none that mutagen reads: such a file is left out, not a failed upload."""
    try:
        return ID3(path, load_v1=False)
    except (MutagenError, OSError):
        return None


def _footer_size(path: str, tag_size: int) -> int:
    """The bytes of an ID3v2.4 tag's footer, which the tag's size leaves out: 10, or 0 when it has none.

    By the footer's own mark, not the header's flag alone: a flag with no footer behind it would cost audio.
    """
    with open(path, "rb") as file:
        header = file.read(6)
        file.seek(tag_size)
        footer = file.read(3)
    return 10 if header[3] == 4 and header[5] & 0x10 and footer == b"3DI" else 0


def _embedded_pictures(path: str) -> list[_EmbeddedPicture]:
    """The pictures embedded in a FLAC or an MP3."""
    if path.lower().endswith(".mp3"):
        tag = _mp3_tag(path)
        return cast("list[_EmbeddedPicture]", tag.getall("APIC")) if tag else []
    return cast("list[_EmbeddedPicture]", FLAC(path).pictures)


def _counted_size(path: str) -> int:
    """Get the bytes of a FLAC or an MP3 that count against the 1 MiB limit.

    For an MP3 with a picture that is its whole ID3v2 tag, text included, as a transcode measures it (slightly
    strict, on purpose). With no picture only the padding counts: a strip could not make its text any smaller.
    """
    if not path.lower().endswith(".mp3"):
        return pictures_and_padding_size(FLAC(path))
    tag = _mp3_tag(path)
    if tag is None:
        return 0
    return tag.size + _footer_size(path, tag.size) if tag.getall("APIC") else tag._padding


def _files_with_pictures(path: str) -> list[str]:
    """The files of a folder that are checked for embedded pictures, relative to it: its FLACs and MP3s."""
    return [filename for filename in get_audio_files(path) if filename.lower().endswith((".flac", ".mp3"))]


def find_oversized_pictures(path: str) -> dict[str, int]:
    """Find the FLACs and MP3s in a folder that are over RED's and OPS's 1 MiB limit on pictures plus padding.

    Args:
        path: The release folder.

    Returns:
        The size that counts against the limit (see _counted_size), by file path relative to the folder.
    """
    sizes = {filename: _counted_size(os.path.join(path, filename)) for filename in _files_with_pictures(path)}
    return {filename: size for filename, size in sizes.items() if size > MAX_PICTURES_AND_PADDING}


def _as_cover_file(picture: Picture | _EmbeddedPicture) -> tuple[str, bytes] | None:
    """Get the extension and bytes to save an embedded picture as a cover file, which must be JPEG or PNG.

    JPEG and PNG are kept as they are, whatever MIME type the picture claims; other formats are converted to PNG.

    Returns:
        The extension and bytes, or None if the picture is not an image PIL can read, or is over MAX_IMAGE_PIXELS.
    """
    try:
        with Image.open(io.BytesIO(picture.data)) as image:
            # Before decoding, as _prepare_cover checks a cover file: a small picture can hold enough pixels to
            # exhaust memory.
            if image.width * image.height > MAX_IMAGE_PIXELS:
                return None
            if image.format in ("JPEG", "PNG"):
                image.load()
                return ("jpg" if image.format == "JPEG" else "png"), picture.data
            buffer = io.BytesIO()
            _eight_bit(image).convert("RGBA").save(buffer, "png")
            return "png", buffer.getvalue()
    except Exception:
        return None


def _write_whole_file(dest: str, data: bytes) -> None:
    """Write a file through a new temporary file beside it, so a failed write never leaves part of it at dest."""
    partial = os.path.join(os.path.dirname(dest), f".{uuid.uuid4().hex}.part")
    # "x" claims a new name: a file already there raises instead of being truncated, and is never removed.
    with open(partial, "xb"):
        pass
    try:
        with open(partial, "wb") as file:
            file.write(data)
        # A file replaced keeps its mode, where the filesystem lets it be set.
        with contextlib.suppress(OSError):
            shutil.copymode(dest, partial)
        os.replace(partial, dest)
    except BaseException:
        # The write's own error is the one to report, not a failed cleanup.
        with contextlib.suppress(OSError):
            # Windows removes no read-only file, which a mode copied from a read-only one makes it.
            os.chmod(partial, stat.S_IREAD | stat.S_IWRITE)
        with contextlib.suppress(OSError):
            os.remove(partial)
        raise


def _shares_a_file(path: str, filenames: Iterable[str], source: str) -> bool:
    """Whether one of these files of the release is one of the source folder's audio files, whatever its name there."""
    theirs = [os.stat(os.path.join(source, name)) for name in get_audio_files(source, skip_unreadable=True)]
    return any(
        os.path.samestat(ours, other)
        for ours in (os.stat(os.path.join(path, name)) for name in filenames)
        for other in theirs
    )


def _source_to_give_the_cover(path: str, filenames: Iterable[str], source: str | None) -> str | None:
    """The source folder, if a cover extracted while stripping these files of the release is linked into it, or None.

    It is when stripping them strips the source's files too, and the source has no cover file to keep their artwork.
    """
    if source is None or os.path.samefile(source, path) or cfg.directory.protects(source):
        return None
    # No lone image, as for the release's own cover file.
    if _existing_cover(source, lone_image=False) or not _shares_a_file(path, filenames, source):
        return None
    return source


def _link_cover(cover_file: str, source: str) -> None:
    """Hardlink the extracted cover into the source folder, under its own name. A file there is never replaced."""
    linked = os.path.join(source, os.path.basename(cover_file))
    try:
        os.link(cover_file, linked)
    except OSError as e:
        click.secho(
            f"Could not link the cover into the source folder as {linked} ({e}); it is in the release folder.", fg="red"
        )
        return
    click.secho(f"Linked the cover into the source folder too: {linked}", fg="green")


def _write_cover(path: str, saved: tuple[str, bytes], source: str | None) -> str:
    """Write an embedded picture, as _as_cover_file gave it, as the folder's cover file; return its path.

    With `source`, the same file is linked into that folder too.
    """
    extension, data = saved
    cover_file = os.path.join(path, f"cover.{extension}")
    # A partial cover file would pass for the folder's cover on the next run.
    _write_whole_file(cover_file, data)
    click.secho(f"Extracted cover to: {cover_file}", fg="green")
    if source is not None:
        _link_cover(cover_file, source)
    return cover_file


def _save_front_cover(path: str, filenames: Iterable[str], source: str | None) -> str | None:
    """Save the first front cover that reads, from whichever of these files holds it, as the folder's cover file."""
    for filename in filenames:
        for picture in _embedded_pictures(os.path.join(path, filename)):
            if picture.type == PictureType.COVER_FRONT and (saved := _as_cover_file(picture)) is not None:
                return _write_cover(path, saved, source)
    return None


def _remove_mp3_pictures(path: str) -> None:
    """Remove every APIC frame of an MP3 and all but 8 KiB of its padding, leaving everything else as it is.

    The tag keeps its version (2.2, which mutagen cannot write, becomes 2.4). Every byte after it, an ID3v1 tag
    included, is kept: mutagen saves the new tag over a copy of the old one in memory, since saving into the file
    also rewrites whatever it takes for an ID3v1 tag at its end, audio included. The file is replaced whole, so a
    write that fails leaves it as it was. A file with other hardlinks is rewritten in place, so they stay the same
    file: a write that fails can then damage it.

    Raises:
        UploadError: A rewrite in place could not be done, or failed.
    """
    tag = ID3(path, translate=False, load_v1=False)
    version = tag.version[1]
    if version == 2:
        tag = ID3(path, load_v1=False)
        version = 4
    tag.delall("APIC")

    with open(path, "rb") as file:
        data = file.read()
    old_tag = io.BytesIO(data[: tag.size])
    # v23_sep: the values of a multi-value frame in a 2.3 tag stay apart as they were, not joined with "/".
    tag.save(old_tag, v1=0, v2_version=version, v23_sep="\0", padding=get_8kib_padding)
    # The footer goes with the old tag.
    new_data = old_tag.getvalue() + data[tag.size + _footer_size(path, tag.size) :]
    if os.stat(path).st_nlink > 1:
        _rewrite_in_place(path, new_data)
    else:
        _write_whole_file(path, new_data)


def _rewrite_in_place(path: str, data: bytes) -> None:
    """Replace a file's bytes without replacing the file.

    Raises:
        UploadError: The file cannot be opened to write, or the write failed, which may have left part of it.
    """
    # Apart from the write: a file that cannot be opened is untouched.
    try:
        file = open(path, "r+b")  # noqa: SIM115
    except OSError as e:
        raise UploadError(f"Could not open {path} to strip it ({e}); it is unchanged.") from e
    try:
        with file:
            file.write(data)
            file.truncate()
    except OSError as e:
        raise UploadError(
            f"Could not rewrite {path} ({e}): it may be damaged, and so may the source's, which is the same file."
        ) from e


def _remove_flac_pictures(path: str) -> None:
    """Remove every embedded picture from a FLAC, keeping 8 KiB of padding."""
    audio = FLAC(path)
    audio.clear_pictures()
    audio.save(padding=get_8kib_padding)


def _remove_pictures(path: str) -> None:
    """Remove every embedded picture from a FLAC or an MP3, keeping 8 KiB of padding."""
    if path.lower().endswith(".mp3"):
        _remove_mp3_pictures(path)
    else:
        _remove_flac_pictures(path)


def _strip_pictures(path: str, filename: str, cover_file: str | None, source: str | None) -> tuple[bool, str | None]:
    """Remove a FLAC's or an MP3's pictures and padding, keeping 8 KiB of padding.

    Its artwork is written to the folder first if the folder has no cover file: its front cover, else the first other
    picture that reads. If none can be saved as a JPEG or PNG file, the file is left as it is, so the only copy of the
    artwork is not lost.

    Args:
        path: The release folder.
        filename: The file to strip, relative to the folder.
        cover_file: The folder's cover file, or None if it has none.
        source: A folder to link a cover file written here into, or None.

    Returns:
        Whether the file was stripped, and the folder's cover file afterwards, or None if it still has none.
    """
    file_path = os.path.join(path, filename)
    if not cover_file:
        # Front covers first: the first picture that reads is the copy kept.
        pictures = sorted(
            (p for p in _embedded_pictures(file_path) if p.data), key=lambda p: p.type != PictureType.COVER_FRONT
        )
        saved = next((cover for cover in map(_as_cover_file, pictures) if cover is not None), None)
        if pictures and saved is None:
            click.secho(f"Left {file_path} as it is: its artwork could not be read as an image to keep it.", fg="red")
            return False, None
        if saved is not None:
            cover_file = _write_cover(path, saved, source)

    _remove_pictures(file_path)
    return True, cover_file


def check_embedded_pictures(path: str, source: str | None = None) -> None:
    """Strip the FLACs and MP3s over RED's and OPS's 1 MiB limit on pictures plus padding, or only warn about them.

    Stripping removes every embedded picture and all but 8 KiB of padding, keeping the artwork (the front cover
    first) as the folder's cover file if it has none. A cover file that is not a readable image is no copy of the
    artwork, so the files are left as they are. With image.strip_oversized_pictures off, they are only listed.

    Args:
        path: The release folder, which must be safe to change.
        source: The folder the release was made from. When the two share a file being stripped (hardlinks), and the
            source has no cover file, a cover extracted here is linked into it too.
    """
    oversized = find_oversized_pictures(path)
    if not oversized:
        return
    click.secho(
        "\nEmbedded pictures plus padding exceed RED's and OPS's 1 MiB limit in these files:",
        fg="yellow",
        bold=True,
    )
    for filename, size in oversized.items():
        excess = humanfriendly.format_size(size - MAX_PICTURES_AND_PADDING, binary=True)
        click.secho(f"  {filename}: {humanfriendly.format_size(size, binary=True)} ({excess} over)", fg="yellow")

    if not cfg.image.strip_oversized_pictures:
        click.secho("Leaving them as they are: strip_oversized_pictures is off.", fg="yellow")
        return

    # No lone image: the artwork is discarded because the folder holds a copy, and a lone image is a guess that may
    # not be the front cover.
    cover_file = get_cover_from_path(path, lone_image=False)
    if cover_file and not _is_valid_cover(cover_file):
        # Not a copy of the artwork: the embedded pictures may be the only one.
        click.secho(f"Leaving them as they are: {cover_file} could not be read as a JPEG or PNG image.", fg="red")
        return
    link_into = None
    if not cover_file:
        link_into = _source_to_give_the_cover(path, oversized, source)
        # The release's front cover first, whichever file holds it: else a file stripped earlier gives its back cover.
        cover_file = _save_front_cover(path, _files_with_pictures(path), link_into)
    stripped = 0
    for filename in oversized:
        done, cover_file = _strip_pictures(path, filename, cover_file, link_into)
        stripped += done
    click.secho(f"Stripped {stripped} file(s) to no embedded pictures and 8 KiB of padding.", fg="green")


def has_flac_without_picture(path: str) -> bool:
    """Whether any FLAC in the folder has no embedded picture."""
    return any(
        not FLAC(os.path.join(path, filename)).pictures
        for filename in get_audio_files(path)
        if filename.lower().endswith(".flac")
    )


def _prepare_cover(cover_file: str) -> tuple[str, bytes] | None:
    """Read a cover file and, if it is too big to embed beside 8 KiB of padding, shrink it to a JPEG that fits.

    Returns:
        The MIME type and bytes to embed, or None (after saying why) if the cover cannot be read or shrunk enough.
    """
    try:
        with open(cover_file, "rb") as c:
            data = c.read()
    except OSError as e:
        click.secho(f"Could not read cover file {cover_file} as an image ({e}); leaving it out.", fg="red")
        return None

    max_picture_block_size = MAX_PICTURES_AND_PADDING - humanfriendly.parse_size("8KiB")

    # The PICTURE block's own fields (MIME type, dimensions, lengths) count against the limit too, so
    # the image gets what is left once they are written with no data.
    picture = Picture()
    try:
        # Decoded, not only identified: a truncated image still opens.
        with Image.open(cover_file) as opened:
            # Before decoding: a small file can hold enough pixels to exhaust a worker's memory.
            if opened.width * opened.height > MAX_IMAGE_PIXELS:
                raise ValueError(f"{opened.width}x{opened.height} is over the limit of {MAX_IMAGE_PIXELS} pixels")
            opened.load()
            mime = opened.get_format_mimetype() or ""
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        click.secho(f"Could not read cover file {cover_file} as an image ({e}); leaving it out.", fg="red")
        return None
    picture.mime = mime

    if len(data) <= max_picture_block_size - len(picture.write()):
        return mime, data

    click.secho(f"Resizing oversized cover ({humanfriendly.format_size(len(data), binary=True)})...", fg="yellow")
    picture.mime = "image/jpeg"
    try:
        with Image.open(cover_file) as image:
            image.thumbnail((1000, 1000))
            image = _flatten_to_rgb(image)
            shrunk = compress_to_target_size(image, max_picture_block_size - len(picture.write()))
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        click.secho(f"Could not convert cover file {cover_file} to a JPEG ({e}); leaving it out.", fg="red")
        return None
    if shrunk is None:
        click.secho(f"Could not shrink {cover_file} enough to embed it; leaving it out.", fg="red")
        return None
    return "image/jpeg", shrunk


def embed_missing_cover(path: str, cover_file: str | None = None) -> list[str]:
    """Embed the folder's cover in every FLAC that has no picture, shrunk to fit under RED's 1 MiB limit.

    A FLAC that has a picture is left as it is, whatever its size (that is `check_embedded_pictures`'s job).
    The cover file is never written. With no cover file, or one that cannot be read or shrunk enough, the FLAC
    is left as it is and a line says so once. The cover is read and shrunk once for the whole folder.

    Args:
        path: The release folder, which must be safe to change.
        cover_file: The cover to embed, if it is not one `get_cover_from_path` finds (a downloaded one can
            have a query string in its name). Defaults to the folder's cover.

    Returns:
        The FLACs the cover was embedded in.
    """
    prepared: tuple[str, bytes] | None = None
    looked = False
    embedded: list[str] = []
    for filename in get_audio_files(path):
        if not filename.lower().endswith(".flac"):
            continue
        audio = FLAC(os.path.join(path, filename))
        if audio.pictures:
            continue
        if not looked:
            looked = True
            cover_file = cover_file or get_cover_from_path(path)
            if cover_file:
                prepared = _prepare_cover(cover_file)
            else:
                click.secho("No cover file to embed: FLACs with no picture are left as they are.", fg="yellow")
        if prepared is None:
            continue

        picture = Picture()
        picture.mime, picture.data = prepared
        picture.type = PictureType.COVER_FRONT
        audio.add_picture(picture)
        audio.save(padding=get_8kib_padding)
        embedded.append(filename)
    if embedded and prepared is not None:
        # One line, not one per file: in salmon web, a line per track pushes the checks above off the log's tail.
        size = humanfriendly.format_size(len(prepared[1]), binary=True)
        click.secho(f"Embedded the cover ({size}) in {len(embedded)} file(s).", fg="bright_green")
    return embedded


def remove_embedded_pictures(path: str, filenames: Iterable[str]) -> None:
    """Remove every embedded picture from these FLACs, keeping 8 KiB of padding."""
    for filename in filenames:
        _remove_flac_pictures(os.path.join(path, filename))
