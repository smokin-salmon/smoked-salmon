"""salmon cross-upload of a release whose cover TARGET cannot show.

It is on an image host that shut down (#1306), or on a tracker's own host that TARGET's pages cannot show (#1344): a
new group gets another cover, and an existing group, which has its own, is sent none. The trackers, the web server a
cover URL is on and the image hosts are fakes: nothing leaves the machine.
"""

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from aiohttp import web as aiohttp_web
from asyncclick.testing import CliRunner
from helpers.cross_upload import (
    FOLDER,
    TARGET_GROUP_ID,
    TORRENT_ID,
    FakeTracker,
    Run,
    _album,
    _cross_upload,
    _ops_answer,
    _snapshot,
    _success,
    cross_upload_world,
)
from helpers.tracker_dirs import tracker_dirs
from mutagen.flac import FLAC, Picture
from mutagen.id3 import PictureType
from PIL import Image
from test_cross_upload import (
    PNG,
    _red_album,
    _red_fixture_answer,
    _searchstrs,
    _source_has,
    _within_the_plans_bound,
    settings,  # noqa: F401
)

import salmon.cross_upload as cross_upload_module
import salmon.cross_upload_cover as cover_module
import salmon.images
from salmon import cfg
from salmon.config.image_hosts import retired_host
from salmon.errors import ImageUploadFailed, UploadError
from salmon.images.base import BaseImageUploader
from salmon.trackers.ops import OpsApi
from salmon.trackers.red import RedApi

pytestmark = pytest.mark.usefixtures("settings")

GONE = "https://ptpimg.me/x00012.jpg"
QUESTION = "The cover on OPS is on ptpimg.me, which has shut down, so RED can't show it."
PLAN_LINE = "cover: on ptpimg.me, which has shut down: a new group needs another one"
# On OPS's image host, which RED's pages cannot show, and not on the site OPS's client asks (#1344).
UNSHOWN = "https://imgcache.opsfet.ch/i/full/x00012.jpg"
UNSHOWN_QUESTION = "The cover on OPS is on imgcache.opsfet.ch, which RED cannot show."
UNSHOWN_PLAN_LINE = "cover: on imgcache.opsfet.ch, which RED cannot show: a new group needs another one"
UPLOADED = "https://redhost.images.test/1.jpg"
# The plan confirmed, then the dupe search's question answered with a new group.
NEW_GROUP = "\n\n"


def _image(format_: str = "JPEG", colour: str = "red") -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), colour).save(buffer, format_)
    return buffer.getvalue()


@pytest.fixture
def dirs(monkeypatch, tmp_path) -> SimpleNamespace:
    """A download_directory, and one for RED that is not made yet: a release's folder goes there to be uploaded."""
    found = tracker_dirs(monkeypatch, tmp_path, "RED")
    found.torrents = tmp_path / "torrents"
    found.torrents.mkdir()
    return found


@pytest.fixture
def uploaded() -> list[bytes]:
    """The content of each image uploaded to RED's cover host, redhost (see _cover_host)."""
    return []


def _cover_host(monkeypatch, uploaded: list[bytes], *, failures: int = 0, unusable_url: str | None = None) -> None:
    """redhost, keeping what it was sent: its first `failures` uploads fail, or give unusable_url if it is given."""

    class ImageUploader(BaseImageUploader):
        async def upload_file(self, filename: str) -> tuple[str, None]:
            uploaded.append(Path(filename).read_bytes())
            if len(uploaded) <= failures:
                if unusable_url is not None:
                    return unusable_url, None
                raise ImageUploadFailed("redhost is down")
            return f"https://redhost.images.test/{len(uploaded)}.jpg", None

    monkeypatch.setitem(salmon.images.HOSTS, "redhost", SimpleNamespace(ImageUploader=ImageUploader))


def _with_cover(url: str):
    """SOURCE's answer for the album, its group's cover at url."""

    def answer(folder: Path, torrent_id: int) -> dict[str, Any]:
        response = _ops_answer(folder, torrent_id)
        response["group"]["wikiImage"] = url
        return response

    return answer


def _run(
    monkeypatch,
    dirs: SimpleNamespace,
    album: Path,
    *args: str,
    typed: str = "",
    uploaded: list[bytes] | None = None,
    failures: int = 0,
    unusable_url: str | None = None,
    prepare=None,
    cover: str = GONE,
) -> tuple[Run, FakeTracker]:
    """Cross-upload OPS's torrent of album, its cover at cover, to RED. `{web}` in typed is a web server's URL.

    Returns:
        The run, and the web server, which serves an image at /art.png and redirects /moved.png to SOURCE.
    """
    world = cross_upload_world(monkeypatch, dirs)
    _cover_host(monkeypatch, [] if uploaded is None else uploaded, failures=failures, unusable_url=unusable_url)
    web = world.trackers["WEB"] = FakeTracker("WEB")
    web.images = {"/art.png": _image("PNG", "blue")}
    source, target = world.trackers["OPS"], world.trackers["RED"]

    async def run():
        async with world.serving():
            moved_to = {"Location": f"{source.url}/static/moved.png"}
            web.answers["GET moved.png"] = lambda: aiohttp_web.Response(status=302, headers=moved_to)
            web.answers["GET broken.png"] = lambda: aiohttp_web.Response(
                status=302, headers={"Location": "http://[oops"}
            )
            _source_has(album, answer=_with_cover(cover))(source, target)
            if prepare is not None:
                prepare(source, target)
            command = [str(TORRENT_ID), *args, "OPS", "RED"]
            return await CliRunner().invoke(cross_upload_module.cross_upload, command, input=typed.format(web=web.url))

    result = anyio.run(run)
    return Run(result, source, target, world.images, world.seeded, world.copied), web


def _downloads_album(dirs: SimpleNamespace, *, folder_cover: bool = True, embedded: bytes = b"") -> Path:
    """The album in download_directory: with its cover.jpg, with a cover embedded in its first FLAC, or neither."""
    album = _album(dirs.downloads / FOLDER)
    if folder_cover:
        (album / "cover.jpg").write_bytes(_image("JPEG", "green"))
    else:
        (album / "cover.jpg").unlink()
    if embedded:
        audio = FLAC(album / "01. ALFA.flac")
        picture = Picture()
        picture.type, picture.mime, picture.data = PictureType.COVER_FRONT, "image/jpeg", embedded
        audio.add_picture(picture)
        audio.save()
    return album


def _sent_image(run: Run) -> list[str] | None:
    """The image field of the run's one upload, None without one."""
    (post,) = [sent for sent in run.target.posts() if "title" in sent.fields]
    return post.fields.get("image")


NEW_GROUP_STEPS = {
    "GET ajax.php?action=index": 1,
    "GET ajax.php?action=browse": len(_searchstrs()),
    "POST ajax.php?action=upload": 1,
}


# Both kinds of cover TARGET cannot show, with what is said about each.
both_kinds = pytest.mark.parametrize(
    ("cover", "question", "plan_line"),
    [(GONE, QUESTION, PLAN_LINE), (UNSHOWN, UNSHOWN_QUESTION, UNSHOWN_PLAN_LINE)],
    ids=["host-shut-down", "host-target-cannot-show"],
)


@both_kinds
@pytest.mark.parametrize(
    ("typed", "image", "content"),
    [
        ("\n", [UPLOADED], "folder"),  # f is the default
        ("f\n", [UPLOADED], "folder"),
        ("u\nhttps://files.catbox.moe/abc123.jpg\n", ["https://files.catbox.moe/abc123.jpg"], None),
        ("u\n{web}/art.png\n", [UPLOADED], "web"),
        ("n\n", None, None),
    ],
    ids=["default", "folder", "url-on-a-salmon-host", "url-elsewhere", "no-cover"],
)
def test_a_new_group_gets_the_cover_asked_for(
    monkeypatch,
    dirs,
    uploaded,
    typed: str,
    image: list[str] | None,
    content: str | None,
    cover: str,
    question: str,
    plan_line: str,
) -> None:
    album = _downloads_album(dirs)
    before = _snapshot(album)
    run, web = _run(monkeypatch, dirs, album, typed=NEW_GROUP + typed, uploaded=uploaded, cover=cover)

    assert run.result.exit_code == 0, run.output
    assert plan_line in run.output
    assert question in run.output
    assert "[f] use the folder's cover: cover.jpg" in run.output
    assert "(default f)" in run.output
    # Asked once the group question is answered, not before.
    assert run.output.index("existing group") < run.output.index(question)
    assert _sent_image(run) == image
    assert run.target.steps() == NEW_GROUP_STEPS
    sources = {None: [], "folder": [(album / "cover.jpg").read_bytes()], "web": [web.images["/art.png"]]}
    assert uploaded == sources[content]
    assert len(web.sent) == (content == "web")
    assert _snapshot(album) == before


def test_stop_uploads_nothing_and_places_no_folder(monkeypatch, dirs, uploaded) -> None:
    album = _downloads_album(dirs)
    run, _web = _run(monkeypatch, dirs, album, typed=NEW_GROUP + "a\n", uploaded=uploaded)

    assert run.result.exit_code == 1, run.output
    assert "Stopping: no cover for the new group" in run.output
    assert run.target.posts() == []
    assert uploaded == []
    assert not dirs.red.exists()


def test_the_embedded_cover_is_offered_when_the_folder_has_none(monkeypatch, dirs, uploaded) -> None:
    embedded = _image()
    album = _downloads_album(dirs, folder_cover=False, embedded=embedded)
    before = _snapshot(album)
    run, _web = _run(monkeypatch, dirs, album, typed=NEW_GROUP + "\n", uploaded=uploaded)

    assert run.result.exit_code == 0, run.output
    assert "[f] use the cover embedded in the audio files" in run.output
    assert uploaded == [embedded]
    assert _sent_image(run) == [UPLOADED]
    # Nothing was written beside the files: the folder is what it was.
    assert _snapshot(album) == before


def test_with_no_cover_to_take_the_default_is_to_stop(monkeypatch, dirs, uploaded) -> None:
    album = _downloads_album(dirs, folder_cover=False)
    # f is not offered: typed all the same, the question comes back.
    run, _web = _run(monkeypatch, dirs, album, typed=NEW_GROUP + "f\n\n", uploaded=uploaded)

    assert run.result.exit_code == 1, run.output
    assert "[f]" not in run.output
    assert "(default a)" in run.output
    assert run.output.count(QUESTION) == 2
    assert run.target.posts() == []
    assert uploaded == []


def test_a_folder_image_the_torrent_does_not_list_is_not_offered(monkeypatch, dirs, uploaded) -> None:
    album = _downloads_album(dirs, folder_cover=False)

    def add_a_cover(_source: FakeTracker, _target: FakeTracker) -> None:
        (album / "folder.jpg").write_bytes(_image())  # The user's own, in no torrent (#1232)

    run, _web = _run(monkeypatch, dirs, album, typed=NEW_GROUP + "\n", uploaded=uploaded, prepare=add_a_cover)

    assert run.result.exit_code == 1, run.output
    assert "[f]" not in run.output
    assert uploaded == []


@pytest.mark.parametrize(
    ("listed", "unlisted"),
    [("folder.jpg", "cover.jpg"), ("scan.jpg", "artist.jpg")],
    ids=["behind-a-named-cover", "beside-the-lone-image"],
)
def test_the_torrents_cover_is_offered_whatever_other_images_the_folder_holds(
    monkeypatch, dirs, uploaded, listed: str, unlisted: str
) -> None:
    album = _downloads_album(dirs, folder_cover=False)
    theirs = _image()
    (album / listed).write_bytes(theirs)

    def add_an_image(_source: FakeTracker, _target: FakeTracker) -> None:
        (album / unlisted).write_bytes(_image("JPEG", "blue"))  # The user's own, in no torrent

    run, _web = _run(monkeypatch, dirs, album, typed=NEW_GROUP + "\n", uploaded=uploaded, prepare=add_an_image)

    assert run.result.exit_code == 0, run.output
    assert f"[f] use the folder's cover: {listed}" in run.output
    assert uploaded == [theirs]


def test_a_folder_cover_that_is_no_image_gives_way_to_the_embedded_one(monkeypatch, dirs, uploaded) -> None:
    embedded = _image()
    album = _downloads_album(dirs, folder_cover=False, embedded=embedded)
    (album / "cover.jpg").write_bytes(b"<html>not found</html>")
    run, _web = _run(monkeypatch, dirs, album, "-yyy", typed="\n", uploaded=uploaded)

    assert run.result.exit_code == 0, run.output
    assert "Not using cover.jpg: it is not a JPEG, PNG, GIF or WebP image" in run.output
    assert uploaded == [embedded]


def test_a_folder_cover_that_cannot_be_read_is_not_offered(monkeypatch, dirs, uploaded) -> None:
    album = _downloads_album(dirs)
    read_bytes = Path.read_bytes

    def refuse_the_cover(path: Path) -> bytes:
        if path.name == "cover.jpg":
            raise PermissionError(13, "Permission denied")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", refuse_the_cover)
    run, _web = _run(monkeypatch, dirs, album, "-yyy", typed="\n", uploaded=uploaded)

    assert run.result.exit_code == 1, run.output
    assert "Could not read cover.jpg (Permission denied)" in run.output
    assert "Stopping: Not uploading a new group without a cover image with -yyy" in run.output
    assert run.target.posts() == []


@pytest.mark.parametrize(
    ("url", "said"),
    [
        ("https://i.ptpimg.me/new.jpg", "ptpimg.me has shut down"),
        ("{web}/missing.jpg", "Failed to download cover image (ERROR 404)"),
        ("ftp://example.com/new.jpg", "not an http:// or https:// URL"),
        ("http://[oops", "not an http:// or https:// URL"),
        # On a salmon host, which is sent as it is only if it can be read.
        ("https://files.catbox.moe:bad/art.jpg", "not an http:// or https:// URL"),
        ("{web}/moved.png", "it redirects to a tracker's site"),
        ("{web}/broken.png", "it redirects to a URL that cannot be read"),
        # A URL RED signs: salmon fetches nothing from a tracker outside its client.
        ("https://redacted.sh/i/new.jpg?h=key", "on a tracker's site"),
    ],
    ids=["gone", "missing", "not-http", "unreadable", "bad-port", "moved-to-a-tracker", "moved-nowhere", "tracker"],
)
def test_a_url_that_gives_no_cover_says_why_and_asks_again(monkeypatch, dirs, uploaded, url: str, said: str) -> None:
    album = _downloads_album(dirs)
    run, _web = _run(monkeypatch, dirs, album, typed=NEW_GROUP + f"u\n{url}\nn\n", uploaded=uploaded)

    assert run.result.exit_code == 0, run.output
    assert said in run.output
    assert run.output.count(QUESTION) == 2
    assert uploaded == []
    assert _sent_image(run) is None
    assert [sent.path for sent in run.source.sent if sent.path.startswith("/static/")] == []


@pytest.mark.parametrize(
    ("unusable_url", "said"),
    [
        (None, "could not upload cover.jpg to redhost: redhost is down"),
        ("http://[oops", "redhost gave no usable URL for cover.jpg"),
    ],
    ids=["refused", "unreadable-url"],
)
def test_a_failed_cover_upload_asks_again(monkeypatch, dirs, uploaded, unusable_url: str | None, said: str) -> None:
    album = _downloads_album(dirs)
    typed = NEW_GROUP + "f\nf\n"
    run, _web = _run(monkeypatch, dirs, album, typed=typed, uploaded=uploaded, failures=1, unusable_url=unusable_url)

    assert run.result.exit_code == 0, run.output
    assert said in run.output
    assert run.output.count(QUESTION) == 2
    assert len(uploaded) == 2
    assert _sent_image(run) == ["https://redhost.images.test/2.jpg"]


@both_kinds
def test_yyy_takes_the_folders_cover_without_asking(
    monkeypatch, dirs, uploaded, cover: str, question: str, plan_line: str
) -> None:
    album = _downloads_album(dirs)
    run, _web = _run(monkeypatch, dirs, album, "-yyy", typed="\n", uploaded=uploaded, cover=cover)

    assert run.result.exit_code == 0, run.output
    assert question in run.output
    assert "[f]" not in run.output
    assert uploaded == [(album / "cover.jpg").read_bytes()]
    assert _sent_image(run) == [UPLOADED]


@both_kinds
@pytest.mark.parametrize(("folder_cover", "failures"), [(False, 0), (True, 1)], ids=["no-cover", "upload-fails"])
def test_yyy_stops_before_the_upload_without_a_cover(
    monkeypatch, dirs, uploaded, folder_cover: bool, failures: int, cover: str, question: str, plan_line: str
) -> None:
    album = _downloads_album(dirs, folder_cover=folder_cover)
    run, _web = _run(monkeypatch, dirs, album, "-yyy", typed="\n", uploaded=uploaded, failures=failures, cover=cover)

    assert run.result.exit_code == 1, run.output
    assert "Not uploading a new group without a cover image with -yyy" in run.output
    assert len(uploaded) == failures  # Never retried by itself
    assert run.target.posts() == []
    assert not dirs.red.exists()


@pytest.mark.parametrize("cover", ["gone", "on-the-source", "target-cannot-show"])
def test_an_existing_group_is_sent_no_cover_and_none_is_uploaded(monkeypatch, dirs, uploaded, cover: str) -> None:
    album = _downloads_album(dirs)

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        source.images = {"/static/inline.png": PNG}
        group = source.torrents[TORRENT_ID]["group"]
        group["wikiBBcode"] = f"Notes [img]{source.url}/static/inline.png[/img]"
        if cover == "on-the-source":
            group["wikiImage"] = f"{source.url}/static/cover.jpg"
        elif cover == "target-cannot-show":
            group["wikiImage"] = UNSHOWN
        info = {"id": TARGET_GROUP_ID, "name": "Album", "year": 2018, "musicInfo": {"artists": [{"name": "A"}]}}
        target.groups[TARGET_GROUP_ID] = {"group": info, "torrents": []}

    group_id = ["--group-id", str(TARGET_GROUP_ID)]
    run, _web = _run(monkeypatch, dirs, album, "-yyy", *group_id, typed="\n", uploaded=uploaded, prepare=prepare)

    assert run.result.exit_code == 0, run.output
    assert _sent_image(run) is None
    # The description's image is still rehosted, and nothing else is fetched or uploaded.
    assert [sent.path for sent in run.source.sent if sent.path.startswith("/static/")] == ["/static/inline.png"]
    assert run.images == []  # testhost, opshost, dichost: untouched
    assert uploaded == [PNG]
    (post,) = run.target.posts()
    assert post.fields["album_desc"] == ["Notes [img]https://redhost.images.test/1.jpg[/img]"]
    assert QUESTION not in run.output
    assert UNSHOWN_QUESTION not in run.output


def test_the_same_image_in_the_description_still_refuses_the_release(monkeypatch, dirs, uploaded) -> None:
    album = _downloads_album(dirs)

    def prepare(source: FakeTracker, _target: FakeTracker) -> None:
        source.torrents[TORRENT_ID]["group"]["wikiBBcode"] = f"Notes [img]{UNSHOWN}[/img]"

    run, _web = _run(monkeypatch, dirs, album, "-yyy", uploaded=uploaded, prepare=prepare, cover=UNSHOWN)

    assert run.result.exit_code == 1, run.output
    assert "it shows an image on imgcache.opsfet.ch, which RED cannot show" in run.output
    assert run.target.posts() == []
    assert uploaded == []


@both_kinds
@pytest.mark.parametrize(("host", "posts"), [("redhost", 1), ("red", 2)])
def test_the_plan_says_it_and_counts_a_cover_upload_to_reds_host(
    monkeypatch, dirs, host: str, posts: int, cover: str, question: str, plan_line: str
) -> None:
    album = _downloads_album(dirs)

    def prepare(_source: FakeTracker, target: FakeTracker) -> None:
        hosts = SimpleNamespace(cover_uploader=host, image_uploader="redhost", specs_uploader=None)
        monkeypatch.setattr(cfg.image, "red", hosts)
        answer = {"url": "https://redacted.sh/i/new.jpg"}
        target.answers["POST ajax.php?action=upload_image"] = lambda: _success(answer)

    run, _web = _run(monkeypatch, dirs, album, "-yyy", typed="\n", prepare=prepare, cover=cover)

    assert run.result.exit_code == 0, run.output
    assert plan_line in run.output
    assert f"GET and {posts} POST to RED, no more GET to OPS" in run.output
    assert run.target.steps()["POST ajax.php?action=upload_image"] == posts - 1
    assert _within_the_plans_bound(run)


def test_a_cover_upload_to_reds_host_for_ops_is_counted_as_a_post_to_red(monkeypatch, dirs) -> None:
    name = "red-torrent-web-lossy-web-approved.json"
    album = _red_album(name, dirs.downloads)
    (album / "cover.png").write_bytes(_image("PNG"))  # A real image, to be offered as the folder's cover

    def prepare(source: FakeTracker, target: FakeTracker) -> None:
        _source_has(album, answer=_red_fixture_answer(name))(source, target)
        source.torrents[TORRENT_ID]["group"]["wikiImage"] = GONE
        monkeypatch.setattr(cfg.image.ops, "cover_uploader", "red")

    run = _cross_upload(
        monkeypatch,
        dirs,
        [str(TORRENT_ID), "-yyy", "--dry-run"],
        input="\n",
        source="RED",
        target="OPS",
        prepare=prepare,
    )

    assert run.result.exit_code == 0, run.output
    assert "cover: on ptpimg.me, which has shut down" in run.output
    # Its own POSTs: the upload and the lossy report. The cover's goes to RED.
    assert "POST to OPS, no more GET to RED, and 1 POST to RED for the cover" in run.output


def test_a_dry_run_uploads_no_cover_and_shows_what_stands_for_it(monkeypatch, dirs, uploaded) -> None:
    album = _downloads_album(dirs)
    before = _snapshot(album)
    run, _web = _run(monkeypatch, dirs, album, "-yyy", "--dry-run", typed="\n", uploaded=uploaded)

    assert run.result.exit_code == 0, run.output
    assert PLAN_LINE in run.output
    assert "<redhost URL of image.jpg>" in run.output
    assert uploaded == []
    assert run.target.posts() == []
    assert _snapshot(album) == before


@pytest.mark.parametrize(
    ("url", "gone"),
    [
        ("https://ptpimg.me/x.jpg", "ptpimg.me"),
        ("http://i.PTPIMG.me./x.jpg", "ptpimg.me"),
        ("https://notptpimg.me/x.jpg", None),
        ("https://ptpimg.me.example.com/x.jpg", None),
        ("https://example.com/ptpimg.me/x.jpg", None),
        ("", None),
        ("http://[oops", None),
    ],
)
def test_only_the_hosts_that_shut_down_and_their_subdomains_are_gone(url: str, gone: str | None) -> None:
    assert retired_host(url) == gone


def test_a_trackers_host_written_with_a_trailing_dot_is_still_the_trackers() -> None:
    # A typed cover URL on a tracker's site is never fetched: the dot must not hide whose it is.
    url = "https://redacted.sh./i/new.jpg"
    assert cross_upload_module._tracker_of(url, (RedApi(), OpsApi())) == "RED"


def test_the_tracker_check_sees_the_host_that_would_be_connected_to(monkeypatch) -> None:
    # An ideographic full stop, which aiohttp reads as a dot: the check must see the host the request would go to.
    asked: list[str] = []

    def is_tracker_url(url: str) -> bool:
        asked.append(url)
        return True

    async def fetch(*_args: Any, **_kwargs: Any) -> bytes:
        raise AssertionError("nothing is fetched from a tracker's site")

    monkeypatch.setattr(cover_module, "fetch_cover_image", fetch)

    with pytest.raises(UploadError, match="on a tracker's site"):
        anyio.run(cover_module._cover_from_url, "https://example\u3002com/x.jpg", RedApi(), "redhost", is_tracker_url)

    assert asked == ["https://example.com/x.jpg"]
