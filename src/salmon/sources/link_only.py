"""The stores a description names a link by, with their icon, though salmon reads no metadata from them."""

import re


def _on(domain: str) -> re.Pattern[str]:
    """A link on this domain (a pattern) or one of its subdomains, in any case, with or without a port."""
    return re.compile(rf"^https?://(?:[a-z0-9-]+\.)*{domain}(?::\d+)?(?:[/?#]|$)", flags=re.IGNORECASE)


LINK_ONLY_SOURCES = {
    # music.amazon.com and each country's (.co.uk, .de, .co.jp, .com.br), not amazon.com, which sells CDs too.
    "Amazon Music": _on(r"music\.amazon\.(?:com?\.)?[a-z]{2,3}"),
    "EVEN": _on(r"even\.biz"),
    "HDtracks": _on(r"hdtracks\.com"),
    # High Definition Tape Transfers: the .com sends to the .ca.
    "HDTT": _on(r"highdeftapetransfers\.(?:ca|com)"),
    "SoundCloud": _on(r"soundcloud\.com"),
    "Spotify": _on(r"spotify\.(?:com|link)"),
    "YouTube Music": _on(r"music\.youtube\.com"),
}


def link_only_source(url: str) -> str | None:
    """The store of LINK_ONLY_SOURCES a link is on, or None."""
    return next((name for name, pattern in LINK_ONLY_SOURCES.items() if pattern.match(url)), None)
