"""The stores a description names a link by, with their icon, though salmon reads no metadata from them."""

from salmon.sources.hosts import link_host, on_domain

# Each store's domains, as patterns over the host link_host gives.
LINK_ONLY_SOURCES = {
    # music.amazon.com and each country's (.co.uk, .de, .co.jp, .com.br), not amazon.com, which sells CDs too.
    "Amazon Music": on_domain(r"music\.amazon\.(?:com?\.)?[a-z]{2,3}"),
    "EVEN": on_domain(r"even\.biz"),
    "HDtracks": on_domain(r"hdtracks\.com"),
    # High Definition Tape Transfers: the .com sends to the .ca.
    "HDTT": on_domain(r"highdeftapetransfers\.(?:ca|com)"),
    "SoundCloud": on_domain(r"soundcloud\.com"),
    "Spotify": on_domain(r"spotify\.(?:com|link)"),
    "YouTube Music": on_domain(r"music\.youtube\.com"),
}


def link_only_source(url: str) -> str | None:
    """The store of LINK_ONLY_SOURCES a link is on, or None."""
    host = link_host(url)
    if host is None:
        return None
    return next((name for name, domain in LINK_ONLY_SOURCES.items() if domain.fullmatch(host)), None)
