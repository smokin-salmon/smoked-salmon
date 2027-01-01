"""MP3s whose ID3v2 tag, pictures included, is over the 1 MiB limit: stripped like FLACs, or only listed."""

import io
import os
import stat
from pathlib import Path

import pytest
from helpers.album_files import MP3_FRAME_HEADER, write_flac, write_mp3
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TDAT, TIT2, TPE1, TXXX, TYER, Frame, PictureType
from PIL import Image

from salmon import cfg
from salmon.errors import UploadError
from salmon.tagger import cover

MIB = 1024 * 1024
KIB = 1024


def _image(colour: str = "green", size: int = 0) -> bytes:
    """A small real JPEG, padded after its end to `size` bytes, which readers ignore."""
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), colour).save(buffer, "jpeg")
    return buffer.getvalue().ljust(size, b"\0")


FRONT = _image("green", 1500 * KIB)


def _apic(data: bytes, picture_type: PictureType = PictureType.COVER_FRONT) -> APIC:
    return APIC(encoding=3, mime="image/jpeg", type=picture_type, desc=str(int(picture_type)), data=data)


def _mp3(path: Path, *frames: Frame, padding: int = 8 * KIB, v2_version: int = 4) -> Path:
    write_mp3(path)
    tags = ID3()
    for frame in frames:
        tags.add(frame)
    tags.save(path, v2_version=v2_version, padding=lambda _info: padding)
    return path


def _audio(path: Path) -> bytes:
    """The file from its first MPEG frame on, which a strip must leave unchanged."""
    data = path.read_bytes()
    return data[data.index(MP3_FRAME_HEADER) :]


def _tag(path: Path) -> ID3:
    return ID3(path, load_v1=False)


@pytest.mark.parametrize("padding", [8 * KIB, 2 * MIB], ids=["small padding", "more padding than the picture"])
def test_an_oversized_mp3_loses_its_pictures_and_keeps_the_front_cover_as_a_file(tmp_path, padding) -> None:
    note = "kept " * 100
    track = _mp3(
        tmp_path / "01.mp3",
        TIT2(encoding=3, text=["One"]),
        TXXX(encoding=3, desc="NOTE", text=[note]),
        _apic(_image("red"), PictureType.COVER_BACK),
        _apic(FRONT),
        padding=padding,
    )
    audio = _audio(track)

    cover.check_embedded_pictures(str(tmp_path))

    assert (tmp_path / "cover.jpg").read_bytes() == FRONT
    tags = _tag(track)
    assert tags.getall("APIC") == []
    assert tags["TIT2"].text == ["One"]
    assert tags["TXXX:NOTE"].text == [note]
    assert tags.size <= 8 * KIB + KIB
    assert _audio(track) == audio


def test_padding_alone_over_the_limit_is_trimmed(tmp_path) -> None:
    track = _mp3(tmp_path / "01.mp3", TIT2(encoding=3, text=["One"]), padding=2 * MIB)

    cover.check_embedded_pictures(str(tmp_path))

    assert _tag(track).size <= 9 * KIB
    assert _tag(track)["TIT2"].text == ["One"]
    assert list(tmp_path.iterdir()) == [track]


@pytest.mark.parametrize(
    "frames",
    [
        (_apic(_image(size=MIB - 2 * KIB)),),
        (TXXX(encoding=3, desc="LYRICS", text=["x" * (2 * MIB)]),),
    ],
    ids=["just under the limit", "large text and no picture"],
)
def test_an_mp3_within_the_limit_is_neither_listed_nor_changed(tmp_path, capsys, frames) -> None:
    track = _mp3(tmp_path / "01.mp3", *frames, padding=0)
    before = track.read_bytes()

    cover.check_embedded_pictures(str(tmp_path))

    assert cover.find_oversized_pictures(str(tmp_path)) == {}
    assert track.read_bytes() == before
    assert capsys.readouterr().out == ""


def test_the_text_of_a_tag_counts_beside_its_picture(tmp_path) -> None:
    text = TXXX(encoding=3, desc="LYRICS", text=["x" * (600 * KIB)])
    track = _mp3(tmp_path / "01.mp3", text, _apic(_image(size=600 * KIB)))

    assert cover.find_oversized_pictures(str(tmp_path)) == {"01.mp3": _tag(track).size}


def test_strip_oversized_pictures_off_only_lists_it(tmp_path, monkeypatch, capsys) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(FRONT))
    before = track.read_bytes()
    monkeypatch.setattr(cfg.image, "strip_oversized_pictures", False)

    cover.check_embedded_pictures(str(tmp_path))

    output = capsys.readouterr().out
    assert "01.mp3" in output
    assert "strip_oversized_pictures is off" in output
    assert track.read_bytes() == before
    assert list(tmp_path.iterdir()) == [track]


def test_artwork_that_does_not_read_as_an_image_is_left(tmp_path, capsys) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(b"not an image" * (100 * KIB)))
    before = track.read_bytes()

    cover.check_embedded_pictures(str(tmp_path))

    assert "could not be read as an image to keep it" in capsys.readouterr().out
    assert track.read_bytes() == before
    assert list(tmp_path.iterdir()) == [track]


@pytest.mark.parametrize("v2_version", [3, 4])
def test_a_stripped_tag_keeps_its_version_and_year(tmp_path, v2_version) -> None:
    year = [TYER(encoding=0, text=["1999"]), TDAT(encoding=0, text=["0102"])]
    track = _mp3(tmp_path / "01.mp3", *year, _apic(FRONT), v2_version=v2_version)

    cover.check_embedded_pictures(str(tmp_path))

    raw = ID3(track, translate=False, load_v1=False)
    assert raw.version[1] == v2_version
    assert raw.getall("APIC") == []
    assert str(raw["TYER"]) == "1999"
    assert str(raw["TDAT"]) == "0102"


def test_the_values_of_a_2_3_frame_stay_apart(tmp_path) -> None:
    track = write_mp3(tmp_path / "01.mp3")
    tags = ID3()
    tags.add(TPE1(encoding=1, text=["One", "Two"]))
    tags.add(_apic(FRONT))
    tags.save(track, v2_version=3, v23_sep="\0")

    cover.check_embedded_pictures(str(tmp_path))

    assert ID3(track, translate=False)["TPE1"].text == ["One", "Two"]


def test_a_2_2_tag_is_saved_as_2_4(tmp_path) -> None:
    track = tmp_path / "01.mp3"
    write_mp3(track)

    def frame(name: bytes, body: bytes) -> bytes:
        return name + len(body).to_bytes(3, "big") + body

    frames = frame(b"TT2", b"\0One") + frame(b"PIC", b"\0JPG\x03\0" + FRONT)
    size = bytes((len(frames) >> shift) & 0x7F for shift in (21, 14, 7, 0))
    track.write_bytes(b"ID3\x02\0\0" + size + frames + track.read_bytes())

    cover.check_embedded_pictures(str(tmp_path))

    tags = _tag(track)
    assert tags.version[1] == 4
    assert tags.getall("APIC") == []
    assert tags["TIT2"].text == ["One"]
    assert (tmp_path / "cover.jpg").read_bytes() == FRONT


def test_an_id3v1_tag_is_left_as_it_is(tmp_path) -> None:
    track = _mp3(tmp_path / "01.mp3", TIT2(encoding=3, text=["The v2 title"]), _apic(FRONT))
    # It says other things than the ID3v2 tag does, a year the ID3v2 tag does not have included.
    v1 = b"TAG" + b"The v1 title".ljust(30, b"\0") + bytes(60) + b"1987" + bytes(30) + b"\xff"
    with open(track, "ab") as file:
        file.write(v1)

    cover.check_embedded_pictures(str(tmp_path))

    assert track.read_bytes()[-128:] == v1
    tags = _tag(track)
    assert tags.getall("APIC") == []
    assert tags["TIT2"].text == ["The v2 title"]
    assert "TDRC" not in tags


@pytest.mark.parametrize(
    "start",
    [b"", b"ID3\x09\0\0\0\0\0\x10" + bytes(16), b"ID3\x04\0\0\xff\xff\xff\xff"],
    ids=["no ID3v2 tag", "unknown version", "size that is not synchsafe"],
)
def test_an_mp3_with_no_readable_tag_is_skipped(tmp_path, start) -> None:
    track = tmp_path / "01.mp3"
    write_mp3(track)
    track.write_bytes(start + track.read_bytes())
    before = track.read_bytes()

    cover.check_embedded_pictures(str(tmp_path))

    assert cover.find_oversized_pictures(str(tmp_path)) == {}
    assert track.read_bytes() == before


def test_the_front_cover_in_an_mp3_is_the_one_saved(tmp_path) -> None:
    flac = write_flac(tmp_path / "01.flac")
    audio = FLAC(flac)
    back = Picture()
    back.type = PictureType.COVER_BACK
    back.mime = "image/jpeg"
    back.data = _image("red", 1100 * KIB)
    audio.add_picture(back)
    audio.save()
    _mp3(tmp_path / "02.mp3", _apic(FRONT))

    cover.check_embedded_pictures(str(tmp_path))

    assert (tmp_path / "cover.jpg").read_bytes() == FRONT
    assert FLAC(flac).pictures == []
    assert _tag(tmp_path / "02.mp3").getall("APIC") == []


@pytest.mark.parametrize(
    "end",
    [
        # Audio that happens to hold "TAG" where an ID3v1 tag a few bytes short would start.
        b"TAG" + b"\x55" * 121,
        # An ID3v1 tag, beside a year that does not fit one.
        b"TAG" + bytes(124) + b"\xff",
    ],
    ids=["TAG in the audio", "ID3v1 and a year that is not ASCII"],
)
def test_a_strip_leaves_the_end_of_the_file_alone(tmp_path, end) -> None:
    track = _mp3(tmp_path / "01.mp3", TYER(encoding=1, text=["©2001"]), _apic(FRONT), v2_version=3)
    with open(track, "ab") as file:
        file.write(end)
    audio = _audio(track)

    cover.check_embedded_pictures(str(tmp_path))

    assert _audio(track) == audio
    assert _tag(track).getall("APIC") == []


def test_a_footer_goes_with_the_old_tag(tmp_path) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(FRONT), padding=0)
    data = bytearray(track.read_bytes())
    size = _tag(track).size
    data[5] |= 0x10
    data[size:size] = b"3DI" + data[3:10]
    track.write_bytes(data)
    audio = _audio(track)

    cover.check_embedded_pictures(str(tmp_path))

    assert track.read_bytes()[_tag(track).size :] == audio


def test_a_footer_counts_against_the_limit(tmp_path) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(_image(size=MIB - 2 * KIB)), padding=0)
    padding = MIB - _tag(track).size
    _mp3(track, _apic(_image(size=MIB - 2 * KIB)), padding=padding)
    data = bytearray(track.read_bytes())
    data[5] |= 0x10
    data[MIB:MIB] = b"3DI" + data[3:10]
    track.write_bytes(data)

    assert cover.find_oversized_pictures(str(tmp_path)) == {"01.mp3": MIB + 10}


def test_a_write_that_fails_leaves_the_mp3_whole(tmp_path, monkeypatch) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(FRONT))
    # A cover file, so the MP3 is the one file the run writes.
    (tmp_path / "cover.jpg").write_bytes(_image())
    before = track.read_bytes()

    def fail(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cover.os, "replace", fail)

    with pytest.raises(OSError, match="disk full"):
        cover.check_embedded_pictures(str(tmp_path))

    assert track.read_bytes() == before
    assert sorted(file.name for file in tmp_path.iterdir()) == ["01.mp3", "cover.jpg"]


def _linked_release(tmp_path: Path, name: str = "01.mp3") -> tuple[Path, Path]:
    """A source MP3 with an oversized picture, and the release folder's hardlink of it."""
    source = _mp3(tmp_path / "source" / "01.mp3", _apic(FRONT))
    release = tmp_path / "release"
    release.mkdir()
    # As a folder rename with hardlinks on leaves it.
    os.link(source, release / name)
    return source, release / name


def test_a_stripped_mp3_keeps_its_mode_and_its_hardlink_to_the_source(tmp_path) -> None:
    source, track = _linked_release(tmp_path)
    source.chmod(0o640)
    # Read back: Windows keeps only the read-only flag of a mode.
    mode = stat.S_IMODE(source.stat().st_mode)
    audio = _audio(source)

    cover.check_embedded_pictures(str(track.parent))

    assert os.path.samefile(source, track)
    assert _tag(source).getall("APIC") == []
    # Cut to its new length: nothing of the old file is left after the audio.
    assert _audio(source) == audio
    assert stat.S_IMODE(track.stat().st_mode) == mode


@pytest.mark.parametrize("name", ["01.mp3", "01. One.mp3"], ids=["same name", "renamed in the release"])
def test_a_hardlinked_source_with_no_cover_file_gets_the_one_from_an_mp3(tmp_path, name: str) -> None:
    source, track = _linked_release(tmp_path, name)

    cover.check_embedded_pictures(str(track.parent), str(source.parent))

    assert (source.parent / "cover.jpg").read_bytes() == FRONT
    assert os.path.samefile(source.parent / "cover.jpg", track.parent / "cover.jpg")


def test_a_rewrite_that_fails_names_the_hardlinked_mp3_as_damaged(tmp_path, monkeypatch) -> None:
    source, track = _linked_release(tmp_path)
    (track.parent / "cover.jpg").write_bytes(_image())

    class DiskFull(io.FileIO):
        def write(self, data) -> int:
            super().write(bytes(data)[:1000])
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(cover, "open", DiskFull, raising=False)

    with pytest.raises(UploadError) as failure:
        cover.check_embedded_pictures(str(track.parent))

    message = str(failure.value)
    assert str(track) in message
    assert "No space left" in message
    assert "may be damaged, and so may the source's, which is the same file" in message
    assert os.path.samefile(source, track)


def test_a_hardlinked_mp3_that_cannot_be_opened_to_write_is_named_and_unchanged(tmp_path, monkeypatch) -> None:
    source, track = _linked_release(tmp_path)
    (track.parent / "cover.jpg").write_bytes(_image())
    before = source.read_bytes()

    # As a read-only file does, which root would open all the same.
    def read_only(path: str, mode: str = "r") -> io.FileIO:
        if "+" in mode:
            raise PermissionError(13, "Permission denied", path)
        return io.FileIO(path, mode)

    monkeypatch.setattr(cover, "open", read_only, raising=False)

    with pytest.raises(UploadError) as failure:
        cover.check_embedded_pictures(str(track.parent))

    assert f"Could not open {track} to strip it" in str(failure.value)
    assert "it is unchanged" in str(failure.value)
    assert source.read_bytes() == before


def test_a_footer_flag_with_no_footer_costs_no_audio(tmp_path) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(FRONT), padding=0)
    data = bytearray(track.read_bytes())
    data[5] |= 0x10
    track.write_bytes(data)
    audio = _audio(track)

    cover.check_embedded_pictures(str(tmp_path))

    assert track.read_bytes()[_tag(track).size :] == audio


def test_a_mount_that_refuses_chmod_does_not_stop_the_strip(tmp_path, monkeypatch) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(FRONT))

    def refuse(*_args: object) -> None:
        raise PermissionError("chmod")

    monkeypatch.setattr(cover.shutil, "copymode", refuse)

    cover.check_embedded_pictures(str(tmp_path))

    assert _tag(track).getall("APIC") == []


def test_a_read_only_file_that_cannot_be_replaced_leaves_no_partial_file(tmp_path, monkeypatch) -> None:
    track = _mp3(tmp_path / "01.mp3", _apic(FRONT))
    (tmp_path / "cover.jpg").write_bytes(_image())
    track.chmod(0o444)
    remove = os.remove

    def refuse(*_args: object) -> None:
        raise PermissionError("read-only")

    def remove_as_windows_does(path: str) -> None:
        if not os.stat(path).st_mode & stat.S_IWRITE:
            raise PermissionError("read-only")
        remove(path)

    monkeypatch.setattr(cover.os, "replace", refuse)
    monkeypatch.setattr(cover.os, "remove", remove_as_windows_does)

    with pytest.raises(PermissionError):
        cover.check_embedded_pictures(str(tmp_path))

    assert sorted(file.name for file in tmp_path.iterdir()) == ["01.mp3", "cover.jpg"]
