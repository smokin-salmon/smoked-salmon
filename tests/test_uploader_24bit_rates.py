"""What an edition holds, told apart by sample rate on RED and OPS (#1300): `salmon up` against the fake tracker."""

from typing import Any

import pytest
from helpers.uploader_24bit import flac24, up_24bit
from helpers.uploader_dry_run import GROUP_ID
from test_uploader_dry_run import (
    image_uploads,  # noqa: F401 (a fixture: see pytestmark)
)
from test_uploader_only_missing import TwoSites, _uploads

pytestmark = pytest.mark.usefixtures("image_uploads")

HI_RES = "FLAC 24bit Lossless"
THE_REST = ["FLAC Lossless", "MP3 320", "MP3 V0 (VBR)"]


def _transcodes_only(monkeypatch, tmp_path, *held: dict[str, Any], **kwargs: Any):
    tracker = TwoSites({"RED": list(held)})
    args = ("--skip-flac-upload", "-g", str(GROUP_ID))
    return up_24bit(monkeypatch, tmp_path, tracker, *args, trackers=("RED",), **kwargs)


# Transcodes only


def test_transcodes_only_never_makes_the_24_96_the_edition_holds(monkeypatch, tmp_path) -> None:
    # Ours is 24/192 and the edition holds only a 24/96, which was taken for our source: a source never counts as
    # held, so -yyy made a second 24/96.
    run = _transcodes_only(monkeypatch, tmp_path, flac24(11, "[24-96]"))

    assert run.result.exit_code == 0, run.result.output
    assert _uploads(run.tracker, "RED") == THE_REST
    assert "DUPE RISK: this edition already has 24bit 96.0 kHz" in run.result.output
