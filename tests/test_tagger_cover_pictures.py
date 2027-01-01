"""FLACs whose embedded pictures plus padding are over the 1 MiB limit: stripped, or only listed on opt-out."""

import io
import os
import random
import struct
from pathlib import Path

import pytest
from helpers.library_dirs import RENAMED, _album, _run_up
from mutagen.flac import FLAC, Picture
from mutagen.id3 import PictureType
from PIL import Image

from salmon import cfg
from salmon.tagger import cover

MIB = 1024 * 1024
KIB = 1024
# A PICTURE block holds 32 bytes of fields (type, lengths, dimensions) and the MIME type besides the image.
BLOCK_FIELDS = 32 + len("image/jpeg")
# Stands in for the audio frames, which follow the metadata blocks and must come out of a strip unchanged.
AUDIO = b"\xff\xf8 not really audio " * 1000


def _write_flac(path: Path, *, pictures: tuple[tuple[int, bytes], ...] = (), padding: int = 8 * KIB) -> None:
    """Write a FLAC with fake audio, the given (picture type, data) pictures and padding."""
    streaminfo = struct.pack(">HH", 4096, 4096) + bytes(6)
    streaminfo += ((44100 << 44) | (1 << 41) | (15 << 36)).to_bytes(8, "big") + bytes(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(streaminfo).to_bytes(3, "big") + streaminfo + AUDIO)
    audio = FLAC(path)
    for picture_type, data in pictures:
        picture = Picture()
        picture.type = picture_type
        picture.mime = "image/jpeg"
        picture.data = data
        audio.add_picture(picture)
    audio.save(padding=lambda _info: padding)


def _image(image_format: str, size: int = 0) -> bytes:
    """A small real image, padded after its end to `size` bytes, which readers ignore."""
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), "green").save(buffer, image_format)
    return buffer.getvalue().ljust(size, b"\0")


FRONT = _image("jpeg", 1500 * KIB)


def _png_bytes(
    mode: str, size: tuple[int, int], seed: int, *, known_block: tuple[int, int, int, int] | None = None
) -> bytes:
    """A PNG in the given mode, large and effectively random so it compresses poorly and lands over the limit.

    known_block: a (x0, y0, x1, y1) box set to a known value, to check later how flattening to RGB treats it.
    RGBA gets full transparency there (alpha 0); I;16 gets a mid-grey 16-bit value (32768).
    """
    width, height = size
    rand = random.Random(seed)
    if mode == "RGBA":
        image = Image.frombytes("RGBA", size, rand.randbytes(width * height * 4))
        if known_block:
            x0, y0, x1, y1 = known_block
            for x in range(x0, x1):
                for y in range(y0, y1):
                    image.putpixel((x, y), (10, 20, 30, 0))
    elif mode == "LA":
        image = Image.frombytes("LA", size, rand.randbytes(width * height * 2))
    elif mode == "P":
        image = Image.frombytes("P", size, rand.randbytes(width * height))
        image.putpalette([i for i in range(256) for _ in range(3)])
        image.info["transparency"] = 5
    elif mode == "I;16":
        image = Image.frombytes("I;16", size, rand.randbytes(width * height * 2))
        if known_block:
            x0, y0, x1, y1 = known_block
            for x in range(x0, x1):
                for y in range(y0, y1):
                    image.putpixel((x, y), 32768)
    else:
        raise ValueError(mode)
    buffer = io.BytesIO()
    image.save(buffer, "png")
    return buffer.getvalue()


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {str(file.relative_to(folder)): file.read_bytes() for file in sorted(folder.rglob("*")) if file.is_file()}


@pytest.fixture
def album(tmp_path) -> Path:
    """A release with a 1.5 MiB front cover in one FLAC, 2 MiB of padding in another, one within the limit."""
    folder = tmp_path / "Artist - Album (2020) [WEB FLAC]"
    _write_flac(
        folder / "01. One.flac",
        pictures=((PictureType.COVER_FRONT, FRONT), (PictureType.COVER_BACK, b"back")),
    )
    _write_flac(folder / "CD2" / "02. Two.flac", padding=2 * MIB)
    _write_flac(folder / "03. Three.flac", pictures=((PictureType.COVER_FRONT, b"small" * (100 * KIB)),))
    return folder


def test_measures_pictures_and_padding(album) -> None:
    pictures = 1500 * KIB + 4 + 2 * BLOCK_FIELDS
    assert cover.pictures_and_padding_size(FLAC(album / "01. One.flac")) == pictures + 8 * KIB
    assert cover.pictures_and_padding_size(FLAC(album / "CD2" / "02. Two.flac")) == 2 * MIB
    assert cover.find_oversized_pictures(str(album)) == {
        "01. One.flac": pictures + 8 * KIB,
        "CD2/02. Two.flac": 2 * MIB,
    }


def test_exactly_one_mib_is_within_the_limit(tmp_path) -> None:
    _write_flac(tmp_path / "01.flac", padding=MIB)

    assert cover.find_oversized_pictures(str(tmp_path)) == {}


def test_the_picture_block_counts_not_only_the_image(tmp_path) -> None:
    # The image and the padding make 1 MiB less a byte; the PICTURE block's own fields put the file over.
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, b"x" * (MIB - 8 * KIB - 1)),))

    assert cover.find_oversized_pictures(str(tmp_path)) == {"01.flac": MIB - 1 + BLOCK_FIELDS}


def test_strips_by_default(album, capsys) -> None:
    before = _snapshot(album)
    assert cfg.image.strip_oversized_pictures is True

    cover.check_embedded_pictures(str(album))

    output = capsys.readouterr().out
    assert "exceed RED's and OPS's 1 MiB limit" in output
    assert "01. One.flac: 1.47 MiB (484.09 KiB over)" in output
    assert "CD2/02. Two.flac: 2 MiB (1 MiB over)" in output
    assert "03. Three.flac" not in output
    for name in ("01. One.flac", "CD2/02. Two.flac"):
        audio = FLAC(album / name)
        assert audio.pictures == []
        assert cover.pictures_and_padding_size(audio) == 8 * KIB
        assert (album / name).read_bytes().endswith(AUDIO)
    # The front cover is kept as a file, and the file within the limit is left alone.
    assert (album / "cover.jpg").read_bytes() == FRONT
    assert _snapshot(album)["03. Three.flac"] == before["03. Three.flac"]


def test_only_warns_with_the_setting_off(album, monkeypatch, capsys) -> None:
    before = _snapshot(album)
    monkeypatch.setattr(cfg.image, "strip_oversized_pictures", False)

    cover.check_embedded_pictures(str(album))

    output = capsys.readouterr().out
    assert "CD2/02. Two.flac: 2 MiB (1 MiB over)" in output
    assert "strip_oversized_pictures is off" in output
    assert _snapshot(album) == before


def test_an_existing_cover_file_is_not_overwritten(album) -> None:
    own = _image("png")
    (album / "folder.png").write_bytes(own)

    cover.check_embedded_pictures(str(album))

    assert FLAC(album / "01. One.flac").pictures == []
    assert (album / "folder.png").read_bytes() == own
    assert not (album / "cover.jpg").exists()


@pytest.mark.parametrize(
    ("front", "kept_as"),
    [
        (_image("gif", 2 * MIB), "cover.png"),
        (_image("png", 2 * MIB), "cover.png"),
    ],
    ids=["gif converted to png", "png labelled image/jpeg"],
)
def test_the_front_cover_is_kept_as_a_jpeg_or_png_file(tmp_path, front: bytes, kept_as: str) -> None:
    # _write_flac labels every picture image/jpeg: the file's format comes from the data, not the label.
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, front),))

    cover.check_embedded_pictures(str(tmp_path))

    assert FLAC(tmp_path / "01.flac").pictures == []
    assert sorted(file.name for file in tmp_path.iterdir()) == ["01.flac", kept_as]
    with Image.open(tmp_path / kept_as) as image:
        assert image.format == "PNG"
        assert image.size == (10, 10)


def test_a_front_cover_that_is_not_an_image_is_not_lost(tmp_path, capsys) -> None:
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, b"not an image" * (100 * KIB)),))
    _write_flac(tmp_path / "02.flac", padding=2 * MIB)
    unreadable = (tmp_path / "01.flac").read_bytes()

    cover.check_embedded_pictures(str(tmp_path))

    # The file whose cover cannot be kept as a file keeps it embedded; the others are still stripped.
    output = capsys.readouterr().out
    assert "01.flac as it is: its artwork could not be read" in output
    assert "Stripped 1 file(s) to no embedded pictures and 8 KiB of padding." in output
    assert (tmp_path / "01.flac").read_bytes() == unreadable
    assert cover.pictures_and_padding_size(FLAC(tmp_path / "02.flac")) == 8 * KIB
    assert sorted(file.name for file in tmp_path.iterdir()) == ["01.flac", "02.flac"]


def test_a_failed_cover_write_leaves_no_partial_cover(tmp_path, monkeypatch) -> None:
    # A partial cover.jpg would pass for the folder's cover next time, and the embedded one would be stripped.
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, FRONT),))
    before = _snapshot(tmp_path)

    class DiskFull(io.FileIO):
        def write(self, data) -> int:
            super().write(bytes(data)[:1000])
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(cover, "open", DiskFull, raising=False)

    with pytest.raises(OSError, match="No space left"):
        cover.check_embedded_pictures(str(tmp_path))

    assert _snapshot(tmp_path) == before


def test_the_cover_write_never_touches_an_existing_file(tmp_path, monkeypatch) -> None:
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, FRONT),))
    (tmp_path / "cover.jpg.part").write_bytes(b"the user's own file")

    cover.check_embedded_pictures(str(tmp_path))

    assert (tmp_path / "cover.jpg").read_bytes() == FRONT
    assert (tmp_path / "cover.jpg.part").read_bytes() == b"the user's own file"
    assert sorted(file.name for file in tmp_path.iterdir()) == ["01.flac", "cover.jpg", "cover.jpg.part"]

    # Even a temporary name that is already taken raises rather than truncating or removing that file.
    taken = tmp_path / "taken"
    taken.mkdir()
    (taken / f".{'0' * 32}.part").write_bytes(b"someone else's")
    monkeypatch.setattr(cover.uuid, "uuid4", lambda: cover.uuid.UUID(int=0))

    with pytest.raises(FileExistsError):
        cover._write_whole_file(str(taken / "cover.jpg"), FRONT)

    assert sorted(file.name for file in taken.iterdir()) == [f".{'0' * 32}.part"]
    assert (taken / f".{'0' * 32}.part").read_bytes() == b"someone else's"


def test_embed_missing_cover_embeds_within_the_limit_counting_the_picture_block(tmp_path) -> None:
    # The image alone fits beside 8 KiB of padding; with the PICTURE block's own fields it would not.
    (tmp_path / "cover.jpg").write_bytes(_image("jpeg", MIB - 8 * KIB - 1))
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    audio = FLAC(tmp_path / "01.flac")
    assert len(audio.pictures) == 1
    assert cover.pictures_and_padding_size(audio) <= MIB


def test_a_failed_cleanup_does_not_hide_the_write_error(tmp_path, monkeypatch) -> None:
    class DiskFull(io.FileIO):
        def write(self, data) -> int:
            raise OSError(28, "No space left on device")

    def cannot_remove(_path) -> None:
        raise PermissionError("cannot remove")

    monkeypatch.setattr(cover, "open", DiskFull, raising=False)
    monkeypatch.setattr(cover.os, "remove", cannot_remove)

    with pytest.raises(OSError, match="No space left"):
        cover._write_whole_file(str(tmp_path / "cover.jpg"), FRONT)


def test_compression_tries_each_quality_afresh() -> None:
    noise = Image.frombytes("RGB", (300, 300), random.Random(0).randbytes(300 * 300 * 3))
    sizes = {}
    for quality in (95, 90):
        buffer = io.BytesIO()
        noise.save(buffer, "jpeg", optimize=True, quality=quality)
        sizes[quality] = len(buffer.getvalue())
    # Too big at quality 95, small enough at 90.
    target = (sizes[95] + sizes[90]) // 2

    data = cover.compress_to_target_size(noise, target)

    assert data is not None
    assert len(data) == sizes[90]
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"


def test_a_cover_that_cannot_be_shrunk_is_not_embedded(tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / "cover.jpg").write_bytes(_image("jpeg", 2 * MIB))
    _write_flac(tmp_path / "01.flac")
    monkeypatch.setattr(cover, "compress_to_target_size", lambda _image, _target: None)

    cover.embed_missing_cover(str(tmp_path))

    assert FLAC(tmp_path / "01.flac").pictures == []
    assert "Could not shrink" in capsys.readouterr().out


def test_nothing_is_said_or_changed_within_the_limit(tmp_path, capsys) -> None:
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, b"x" * (900 * KIB)),))
    before = _snapshot(tmp_path)

    cover.check_embedded_pictures(str(tmp_path))

    assert capsys.readouterr().out == ""
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize(
    ("mode", "size", "seed"),
    [
        ("RGBA", (1000, 1000), 1),
        ("P", (1100, 1100), 2),
        ("LA", (1000, 1000), 3),
        ("I;16", (1000, 1000), 4),
    ],
)
def test_embed_missing_cover_converts_unusual_modes_before_saving_as_jpeg(tmp_path, mode, size, seed) -> None:
    # RGBA gets a fully transparent 32x32 block; I;16 gets a mid-grey (32768) 32x32 block, both top left.
    known_block = (0, 0, 32, 32) if mode in ("RGBA", "I;16") else None
    cover_bytes = _png_bytes(mode, size, seed, known_block=known_block)
    (tmp_path / "cover.png").write_bytes(cover_bytes)
    assert len(cover_bytes) > MIB
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    audio = FLAC(tmp_path / "01.flac")
    assert len(audio.pictures) == 1
    picture = audio.pictures[0]
    assert picture.type == PictureType.COVER_FRONT
    with Image.open(io.BytesIO(picture.data)) as embedded:
        assert embedded.format == "JPEG"
        # Sampled away from the known block's edge, to allow for JPEG's block-based compression error.
        if mode == "RGBA":
            pixel = embedded.convert("RGB").getpixel((16, 16))
            assert isinstance(pixel, tuple)
            assert all(channel > 240 for channel in pixel)
        if mode == "I;16":
            # A 16-bit value of 32768 scales to 128 in 8 bits; convert("RGB") alone clips it to 255 (white).
            pixel = embedded.convert("L").getpixel((16, 16))
            assert isinstance(pixel, int)
            assert 100 <= pixel <= 156
    assert cover.pictures_and_padding_size(audio) <= MIB


def test_a_cover_that_is_not_a_readable_image_is_skipped(tmp_path, capsys) -> None:
    (tmp_path / "cover.png").write_bytes(b"not a real image, just garbage bytes" * 100)
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    audio = FLAC(tmp_path / "01.flac")
    assert audio.pictures == []
    output = capsys.readouterr().out
    assert "Could not read cover file" in output


def test_a_cover_pil_refuses_as_a_decompression_bomb_is_skipped(tmp_path, monkeypatch, capsys) -> None:
    # PIL raises Image.DecompressionBombError, not an OSError, for an image it judges too large to open safely.
    monkeypatch.setattr(cover.Image, "MAX_IMAGE_PIXELS", 10)
    (tmp_path / "cover.png").write_bytes(_image("png"))
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    audio = FLAC(tmp_path / "01.flac")
    assert audio.pictures == []
    output = capsys.readouterr().out
    assert "Could not read cover file" in output


def test_a_cover_file_that_cannot_be_opened_is_skipped(tmp_path, capsys) -> None:
    # A directory named cover.jpg stands in for any cover file that cannot be read: opening or reading it
    # raises an OSError.
    (tmp_path / "cover.jpg").mkdir()
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    audio = FLAC(tmp_path / "01.flac")
    assert audio.pictures == []
    output = capsys.readouterr().out
    assert "Could not read cover file" in output


def test_embed_missing_cover_leaves_a_flac_that_has_a_picture_alone(tmp_path) -> None:
    (tmp_path / "cover.jpg").write_bytes(_image("jpeg"))
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, b"x" * (MIB - 8 * KIB - 1)),))
    _write_flac(tmp_path / "02.flac", pictures=((PictureType.COVER_BACK, _image("png")),))
    before = _snapshot(tmp_path)

    cover.embed_missing_cover(str(tmp_path))

    # Even the one over the limit: stripping is check_embedded_pictures's job.
    assert _snapshot(tmp_path) == before


def test_embed_missing_cover_says_so_once_when_there_is_no_cover_file(tmp_path, capsys) -> None:
    _write_flac(tmp_path / "01.flac")
    _write_flac(tmp_path / "02.flac")
    before = _snapshot(tmp_path)

    cover.embed_missing_cover(str(tmp_path))

    assert _snapshot(tmp_path) == before
    assert capsys.readouterr().out.count("No cover file to embed") == 1


def test_embed_missing_cover_never_changes_the_cover_file(tmp_path) -> None:
    cover_bytes = _image("jpeg", 2 * MIB)
    (tmp_path / "cover.jpg").write_bytes(cover_bytes)
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    assert (tmp_path / "cover.jpg").read_bytes() == cover_bytes
    assert cover.pictures_and_padding_size(FLAC(tmp_path / "01.flac")) <= MIB


def test_embed_missing_cover_shrinks_the_cover_once_for_the_whole_folder(tmp_path, monkeypatch) -> None:
    (tmp_path / "cover.jpg").write_bytes(_image("jpeg", 2 * MIB))
    for name in ("01.flac", "02.flac", "03.flac"):
        _write_flac(tmp_path / name)
    shrinks = []
    real = cover.compress_to_target_size

    def counting(image, target):
        shrinks.append(target)
        return real(image, target)

    monkeypatch.setattr(cover, "compress_to_target_size", counting)

    cover.embed_missing_cover(str(tmp_path))

    assert len(shrinks) == 1
    assert [len(FLAC(tmp_path / name).pictures) for name in ("01.flac", "02.flac", "03.flac")] == [1, 1, 1]


def test_embed_missing_cover_says_once_that_a_bad_cover_is_left_out(tmp_path, capsys) -> None:
    (tmp_path / "cover.png").write_bytes(b"not a real image" * 100)
    _write_flac(tmp_path / "01.flac")
    _write_flac(tmp_path / "02.flac")

    cover.embed_missing_cover(str(tmp_path))

    assert capsys.readouterr().out.count("Could not read cover file") == 1


def test_embed_missing_cover_embeds_the_cover_file_it_is_given(tmp_path) -> None:
    # A downloaded cover can have a query string in its name, which get_cover_from_path does not match.
    odd = tmp_path / "cover.jpg?size=big"
    odd.write_bytes(_image("jpeg"))
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path), str(odd))

    assert [picture.data for picture in FLAC(tmp_path / "01.flac").pictures] == [odd.read_bytes()]


def test_a_truncated_cover_is_not_embedded(tmp_path, capsys) -> None:
    noise = random.Random(7).randbytes(200 * 200 * 3)
    buffer = io.BytesIO()
    Image.frombytes("RGB", (200, 200), noise).save(buffer, "jpeg")
    (tmp_path / "cover.jpg").write_bytes(buffer.getvalue()[: len(buffer.getvalue()) // 2])
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    output = capsys.readouterr().out
    assert FLAC(tmp_path / "01.flac").pictures == []
    assert "Could not read cover file" in output


def test_a_32_bit_picture_that_has_no_8_bit_scale_is_kept_embedded(tmp_path) -> None:
    buffer = io.BytesIO()
    Image.new("I", (10, 10), 100_000).save(buffer, "tiff")
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, buffer.getvalue().ljust(2 * MIB, b"\0")),))

    cover.check_embedded_pictures(str(tmp_path))

    assert len(FLAC(tmp_path / "01.flac").pictures) == 1
    assert not list(tmp_path.glob("cover.*"))


@pytest.mark.parametrize("other_type", [PictureType.COVER_BACK, PictureType.OTHER])
def test_an_unreadable_front_cover_falls_back_to_a_readable_picture(tmp_path, other_type: int) -> None:
    back = _image("jpeg")
    _write_flac(
        tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, b"not an image" * 200_000), (other_type, back))
    )

    cover.check_embedded_pictures(str(tmp_path))

    assert FLAC(tmp_path / "01.flac").pictures == []
    assert (tmp_path / "cover.jpg").read_bytes() == back


def test_artwork_not_tagged_as_the_front_cover_is_kept_as_the_cover_file(tmp_path) -> None:
    other = _image("jpeg", 1500 * KIB)
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.OTHER, other),))

    cover.check_embedded_pictures(str(tmp_path))

    assert FLAC(tmp_path / "01.flac").pictures == []
    assert (tmp_path / "cover.jpg").read_bytes() == other


def test_a_cover_file_that_is_not_an_image_keeps_the_embedded_artwork(tmp_path, capsys) -> None:
    (tmp_path / "cover.jpg").write_bytes(b"<html>403 Forbidden</html>")
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, FRONT),))

    cover.check_embedded_pictures(str(tmp_path))

    assert [picture.data for picture in FLAC(tmp_path / "01.flac").pictures] == [FRONT]
    output = capsys.readouterr().out
    assert (tmp_path / "cover.jpg").read_bytes() == b"<html>403 Forbidden</html>"
    assert "could not be read as a JPEG or PNG image" in output


def test_the_release_front_cover_is_kept_whichever_file_holds_it(tmp_path) -> None:
    # Files are stripped in order: the first one's back cover must not stand in for the release's front cover.
    back = _image("png", 1500 * KIB)
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_BACK, back),))
    _write_flac(tmp_path / "02.flac", pictures=((PictureType.COVER_FRONT, FRONT),))

    cover.check_embedded_pictures(str(tmp_path))

    assert [FLAC(tmp_path / name).pictures for name in ("01.flac", "02.flac")] == [[], []]
    assert (tmp_path / "cover.jpg").read_bytes() == FRONT
    assert not (tmp_path / "cover.png").exists()


def test_the_release_front_cover_is_kept_from_a_file_within_the_limit(tmp_path) -> None:
    # Only 01.flac is stripped, and it holds a back cover: the front cover in 02.flac is the release's.
    small_front = _image("jpeg", 200 * KIB)
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_BACK, _image("png", 1500 * KIB)),))
    _write_flac(tmp_path / "02.flac", pictures=((PictureType.COVER_FRONT, small_front),))

    cover.check_embedded_pictures(str(tmp_path))

    assert FLAC(tmp_path / "01.flac").pictures == []
    assert (tmp_path / "cover.jpg").read_bytes() == small_front
    assert not (tmp_path / "cover.png").exists()


def test_a_cover_over_the_pixel_limit_is_skipped_before_it_is_decoded(tmp_path, monkeypatch, capsys) -> None:
    # Under PIL's own limit but over salmon's: checked before load(), which would decode every pixel.
    monkeypatch.setattr(cover, "MAX_IMAGE_PIXELS", 10)
    (tmp_path / "cover.png").write_bytes(_image("png"))
    _write_flac(tmp_path / "01.flac")

    cover.embed_missing_cover(str(tmp_path))

    assert FLAC(tmp_path / "01.flac").pictures == []
    assert "10x10 is over the limit of 10 pixels" in capsys.readouterr().out


def test_an_embedded_picture_over_the_pixel_limit_is_not_kept_as_the_cover(tmp_path, monkeypatch, capsys) -> None:
    # Checked before it is decoded: a picture too big in pixels counts as one that does not read.
    monkeypatch.setattr(cover, "MAX_IMAGE_PIXELS", 10)
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, FRONT),))

    cover.check_embedded_pictures(str(tmp_path))

    assert len(FLAC(tmp_path / "01.flac").pictures) == 1
    assert not list(tmp_path.glob("cover.*"))
    assert "could not be read as an image" in capsys.readouterr().out


@pytest.mark.parametrize(
    "names",
    [["9.flac", "10.flac"], ["CD2/01.flac", "CD10/01.flac"]],
    ids=lambda names: names[0],
)
def test_the_cover_comes_from_the_first_file_in_track_order(tmp_path, names) -> None:
    for name in names:
        front = _image("PNG") if name == names[0] else _image("JPEG")
        _write_flac(tmp_path / name, pictures=((PictureType.COVER_FRONT, front),))

    found = cover.find_embedded_front_cover(str(tmp_path))

    assert found is not None
    assert found[0] == "png"


@pytest.mark.parametrize(
    ("pictures", "change"),
    [
        (((PictureType.COVER_FRONT, FRONT),), lambda release: cover.check_embedded_pictures(str(release))),
        (
            ((PictureType.COVER_FRONT, FRONT),),
            lambda release: cover.remove_embedded_pictures(str(release), ["01.flac"]),
        ),
        ((), lambda release: cover.embed_missing_cover(str(release))),
    ],
    ids=["strip", "undo of an embed", "embed"],
)
def test_changing_a_flacs_pictures_keeps_the_hardlink_to_the_source(tmp_path, pictures, change) -> None:
    source = tmp_path / "source" / "01.flac"
    _write_flac(source, pictures=pictures)
    before = source.read_bytes()
    release = tmp_path / "release"
    release.mkdir()
    # As a folder rename with hardlinks on leaves it.
    os.link(source, release / "01.flac")
    (release / "cover.jpg").write_bytes(_image("jpeg"))

    change(release)

    assert os.path.samefile(source, release / "01.flac")
    assert source.read_bytes() != before
    assert source.read_bytes().endswith(AUDIO)


def _hardlinked_release(tmp_path: Path, *, renamed: bool = False, copy: bool = False) -> tuple[Path, Path]:
    """A source folder with an oversized FLAC and no cover file, and the release folder made of it."""
    source, release = tmp_path / "source", tmp_path / "release"
    _write_flac(source / "CD1" / "01 - one.flac", pictures=((PictureType.COVER_FRONT, FRONT),))
    track = release / "CD1" / ("01. one.flac" if renamed else "01 - one.flac")
    track.parent.mkdir(parents=True)
    if copy:
        track.write_bytes((source / "CD1" / "01 - one.flac").read_bytes())
    else:
        os.link(source / "CD1" / "01 - one.flac", track)
    return source, release


@pytest.mark.parametrize("renamed", [False, True], ids=["same names", "renamed in the release"])
def test_a_hardlinked_source_with_no_cover_file_gets_the_extracted_one(tmp_path, capsys, renamed: bool) -> None:
    source, release = _hardlinked_release(tmp_path, renamed=renamed)

    cover.check_embedded_pictures(str(release), str(source))

    assert (source / "cover.jpg").read_bytes() == FRONT
    assert os.path.samefile(source / "cover.jpg", release / "cover.jpg")
    assert f"Linked the cover into the source folder too: {source / 'cover.jpg'}" in capsys.readouterr().out


def test_the_cover_of_a_file_without_a_front_cover_is_linked_too(tmp_path) -> None:
    source, release = tmp_path / "source", tmp_path / "release"
    back = _image("jpeg", 1500 * KIB)
    _write_flac(source / "01.flac", pictures=((PictureType.COVER_BACK, back),))
    release.mkdir()
    os.link(source / "01.flac", release / "01.flac")

    cover.check_embedded_pictures(str(release), str(source))

    assert (source / "cover.jpg").read_bytes() == back


@pytest.mark.parametrize("name", ["folder.png", "cover.jpg"], ids=["another name", "the name extracted to"])
def test_a_source_with_a_cover_file_is_given_nothing(tmp_path, name: str) -> None:
    source, release = _hardlinked_release(tmp_path)
    own = _image("png")
    (source / name).write_bytes(own)

    cover.check_embedded_pictures(str(release), str(source))

    assert sorted(entry.name for entry in source.iterdir()) == ["CD1", name]
    assert (source / name).read_bytes() == own
    assert (release / "cover.jpg").read_bytes() == FRONT


@pytest.mark.parametrize("case", ["a real copy", "in library_dirs"])
def test_a_source_that_loses_nothing_or_is_protected_is_given_nothing(tmp_path, monkeypatch, case: str) -> None:
    source, release = _hardlinked_release(tmp_path, copy=case == "a real copy")
    if case == "in library_dirs":
        monkeypatch.setattr(cfg.directory, "library_dirs", [str(tmp_path / "source")])

    cover.check_embedded_pictures(str(release), str(source))

    assert [entry.name for entry in source.iterdir()] == ["CD1"]
    assert (release / "cover.jpg").read_bytes() == FRONT


def test_a_release_that_is_the_source_gets_one_cover_and_no_link(tmp_path, capsys) -> None:
    _write_flac(tmp_path / "01.flac", pictures=((PictureType.COVER_FRONT, FRONT),))

    cover.check_embedded_pictures(str(tmp_path), str(tmp_path))

    assert "source folder" not in capsys.readouterr().out
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["01.flac", "cover.jpg"]


def test_a_cover_that_cannot_be_linked_does_not_stop_the_strip(tmp_path, monkeypatch, capsys) -> None:
    source, release = _hardlinked_release(tmp_path)

    def refuse(*_args: object) -> None:
        raise PermissionError("no links here")

    monkeypatch.setattr(cover.os, "link", refuse)

    cover.check_embedded_pictures(str(release), str(source))

    output = capsys.readouterr().out
    assert "Could not link the cover into the source folder" in output
    assert "no links here" in output
    assert (release / "cover.jpg").read_bytes() == FRONT
    assert FLAC(release / "CD1" / "01 - one.flac").pictures == []


@pytest.mark.parametrize("library", [False, True], ids=["hardlinked", "a copy of a library album"])
def test_salmon_up_links_the_cover_into_the_folder_it_was_given(tmp_path, monkeypatch, library: bool) -> None:
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setattr(cfg.directory, "download_directory", str(downloads))
    monkeypatch.setattr(cfg.directory, "hardlinks", True)
    monkeypatch.setattr(cfg.image, "strip_oversized_pictures", True)
    monkeypatch.setattr(cfg.upload.formatting, "remove_source_dir", False)
    album = _album(tmp_path / "music" / "Album")
    (album / "cover.jpg").unlink()
    audio = FLAC(album / "01 - one.flac")
    audio.clear_pictures()
    picture = Picture()
    picture.type = PictureType.COVER_FRONT
    picture.mime = "image/jpeg"
    picture.data = FRONT
    audio.add_picture(picture)
    audio.save()
    if library:
        monkeypatch.setattr(cfg.directory, "library_dirs", [str(tmp_path / "music")])

    result, uploads, _transcodes = _run_up(monkeypatch, album)

    assert result.exit_code == 0, result.output
    assert uploads[0] == str(downloads / RENAMED)
    assert (downloads / RENAMED / "cover.jpg").read_bytes() == FRONT
    if library:
        assert "source folder too" not in result.output
        assert not (album / "cover.jpg").exists()
        assert len(FLAC(album / "01 - one.flac").pictures) == 1
    else:
        assert os.path.samefile(album / "cover.jpg", downloads / RENAMED / "cover.jpg")
        assert FLAC(album / "01 - one.flac").pictures == []
