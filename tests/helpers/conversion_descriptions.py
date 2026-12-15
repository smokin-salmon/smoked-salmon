"""The torrent description salmon writes for a conversion, from the fewest facts it needs, and a description's links."""

from salmon import cfg
from salmon.uploader.description import generate_t_description
from salmon.uploader.description_context import Conversion, described_links
from salmon.uploader.description_templates import render_links

ONE_TRACK = {"01. One.flac": {"duration": 60, "bit rate": 0, "precision": 16, "sample rate": 44100}}


def conversion_description(conversion: Conversion | None) -> str:
    """The description of a one-track 16-bit release with no links, spectrals or lossy comment."""
    return generate_t_description(
        metadata={"date": "2025-07-25", "urls": []},
        track_data=ONE_TRACK,
        hybrid=False,
        metadata_urls=[],
        spectral_urls=None,
        spectral_ids=None,
        lossy_comment=None,
        source_url=None,
        conversion=conversion,
    )


def more_info(urls: list[str], source_url: str | None = None) -> str:
    """The links a description's "More info:" lists for urls, leaving out source_url, as the config shows them."""
    return render_links(described_links(urls, source_url), cfg.upload.description)
