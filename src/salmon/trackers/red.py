from http import HTTPStatus

import msgspec
from aiohttp import FormData
from bs4 import BeautifulSoup

from salmon import cfg, dryrun
from salmon.common import UploadFiles
from salmon.errors import RequestFailedError
from salmon.trackers.base import BaseGazelleApi, TagRules
from salmon.trackers.credentials import credentials
from salmon.trackers.rip_log_bounds import RipLogBounds


def _get_input_value(soup: BeautifulSoup, name: str) -> str | None:
    """Get the value attribute of an input element by name.

    Args:
        soup: Parsed BeautifulSoup document.
        name: The input name attribute.

    Returns:
        The value string, or None if input not found or value is empty.
    """
    tag = soup.select_one(f'input[name="{name}"]')
    if tag is None:
        return None
    val = tag.get("value", "")
    return str(val) or None


def _get_select_value(soup: BeautifulSoup, name: str) -> str | None:
    """Get the selected option value of a select element by name.

    Args:
        soup: Parsed BeautifulSoup document.
        name: The select name attribute.

    Returns:
        The selected option value, or None if not found.
    """
    selected = soup.select_one(f'select[name="{name}"] option[selected]')
    if selected is None:
        return None
    val = selected.get("value", "")
    return str(val) or None


def _get_textarea_value(soup: BeautifulSoup, name: str) -> str | None:
    """Get the text content of a textarea element by name.

    Args:
        soup: Parsed BeautifulSoup document.
        name: The textarea name attribute.

    Returns:
        The textarea text, or None if not found or empty.
    """
    tag = soup.select_one(f'textarea[name="{name}"]')
    if tag is None:
        return None
    text = tag.get_text()
    return text or None


def _parse_upload_form(data: dict, soup: BeautifulSoup) -> None:
    """Extract pre-filled fields from the upload.php form HTML.

    Args:
        data: Upload form data dict (mutated in place).
        soup: Parsed BeautifulSoup of the upload page.
    """
    # --- Artists and importance ---
    # Each artist row has an <input name="artists[]"> immediately
    # followed by a sibling <select name="importance[]">.  We iterate
    # row-wise so the two lists stay in lockstep.
    artist_names: list[str] = []
    artist_importances: list[int] = []
    for input_tag in soup.select('input[name="artists[]"]'):
        name = str(input_tag.get("value", ""))
        if not name:
            continue
        importance = 1  # default: Main
        sibling_select = input_tag.find_next_sibling("select", attrs={"name": "importance[]"})
        if sibling_select is not None:
            selected = sibling_select.select_one("option[selected]")
            if selected is not None:
                val = str(selected.get("value", ""))
                if val:
                    importance = int(val)
        artist_names.append(name)
        artist_importances.append(importance)

    if artist_names:
        data["artists[]"] = artist_names
        data["importance[]"] = artist_importances

    # --- Simple text inputs ---
    for field in ("title", "year", "tags", "image"):
        val = _get_input_value(soup, field)
        if val is not None:
            data[field] = val

    # --- Select (dropdown) ---
    val = _get_select_value(soup, "releasetype")
    if val is not None:
        data["releasetype"] = val

    # --- Textarea: album description ---
    val = _get_textarea_value(soup, "album_desc")
    if val is not None:
        data["album_desc"] = val


class RedApi(BaseGazelleApi):
    # Its upload form has the format DSD, with the bitrates DSD64 to DSD512.
    TAG_RULES = TagRules(
        max_path_length=180,
        sixteen_bit_above_48khz="trumpable",
        takes_dsd=True,
        hybrid_conversions=True,
        splits_24bit_by_rate=True,
        own_rip_without_lineage="discouraged",  # 2.11.2.1
        replaces_trumpable=True,  # 2.2.3
    )
    # knowledge/tracker-rules.md (2026-12-07): the largest shift, a 150-sector postgap on the last track, and EAC at
    # 100.0 against XLD under 0.999 (from 0.990: salmon's floor, the cautious reading).
    RIP_LOG_BOUNDS = RipLogBounds(
        max_largest_shift=50, max_peak_difference=1000, postgap=150, full_scale_xld=(990_000, 999_000)
    )
    # RED's image host (/i/) serves an image only on a URL carrying the key, expiry and user id that
    # ajax.php?action=imgauth gives. Neither the API key nor the session cookie alone gets one (#695).
    SIGNED_IMAGES = True
    # Its form has Unknown Initial Year and Unknown Edition Year: a release that prints no year goes up with them.
    TAKES_UNKNOWN_YEARS = True

    def __init__(self):
        self.site_code = "RED"
        self.base_url = "https://redacted.sh"
        self.tracker_url = "https://flacsfor.me"
        self.site_string = "RED"
        if creds := credentials("RED"):
            self.cookie = creds.session
            if creds.api_key:
                self.api_key = creds.api_key
        if cfg.tracker.red:
            red_cfg = cfg.tracker.red
            if red_cfg.dottorrents_dir:
                self.dot_torrents_dir = red_cfg.dottorrents_dir
            else:
                self.dot_torrents_dir = cfg.directory.dottorrents_dir

        super().__init__()

    async def site_page_upload(self, data: dict, files: UploadFiles) -> tuple[int, int]:
        """Upload torrent via upload.php with group data enrichment.

        When uploading to an existing group (groupid present), fetches the
        group info via API and populates fields that the site normally
        pre-fills on the upload form (artists, title, year, tags, etc.).
        This ensures the POST matches what the site expects.

        Args:
            data: Upload form data.
            files: UploadFiles containing files to upload.

        Returns:
            Tuple of (torrent_id, group_id).
        """
        group_id = data.get("groupid")
        if isinstance(group_id, dryrun.Pending):
            dryrun.say(f"not reading the new group's fields from {self.site_string}'s upload page: it creates none.")
        elif group_id:
            await self._enrich_data_from_group(data, int(group_id))
        return await super().site_page_upload(data, files)

    async def _enrich_data_from_group(self, data: dict, group_id: int) -> None:
        """Fetch upload.php?groupid= page and scrape pre-filled fields.

        Instead of relying on the API, this directly GETs the upload page
        with the groupid parameter and parses the pre-filled form fields
        using BeautifulSoup — the same values the site would auto-populate.

        Args:
            data: Upload form data dict (mutated in place).
            group_id: The torrent group ID.
        """
        url = f"{self.base_url}/upload.php?groupid={group_id}"
        resp = await self._request("GET", url, timeout_secs=10)

        soup = BeautifulSoup(resp.text, "lxml")
        _parse_upload_form(data, soup)

    async def upload_image(self, filename: str, image: bytes) -> str:
        """Upload an image to RED's image host.

        Authenticated by the API key alone, so a fresh client makes no index call first.
        Not sent again once it may have reached RED, as that could host the image twice.

        Args:
            filename: The image's file name.
            image: The image file's content.

        Returns:
            The URL of the hosted image.

        Raises:
            RequestError: If the upload fails, with RED's reason when it rejects the image.
        """
        form = FormData()
        form.add_field("file", image, filename=filename)
        # RED answers a rejected image with HTTP 400 and a JSON body giving the reason.
        resp = await self._request(
            "POST",
            self.base_url + "/ajax.php",
            params={"action": "upload_image"},
            data=form,
            timeout_secs=30,
            prefer_api_key=True,
            needs_authkey=False,
            expected_error_statuses=(HTTPStatus.BAD_REQUEST,),
        )
        try:
            r = msgspec.json.decode(resp.text)
            if r.get("status") != "success":
                raise RequestFailedError(f"RED rejected the image: {r.get('error', 'unknown error')}")
            return r["response"]["url"]
        except (msgspec.DecodeError, ValueError, KeyError, TypeError, AttributeError) as e:
            raise RequestFailedError(f"Failed decoding RED's answer ({resp.status}): {e}") from e
