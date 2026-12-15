"""Which host a link goes to, read as a browser reads it, and whether that host is on a store's domain (#1260)."""

import re
from urllib.parse import urlsplit


def link_host(url: str) -> str | None:
    """The host an http(s) link goes to, as DNS is asked for it; None for another link, a host no one can reach, or one
    a browser reads otherwise.

    urlsplit finds the host past a userinfo ("listener@") and before a port, query or fragment. IDNA writes it in
    ASCII, in lowercase, as DNS is asked for it: a full-width "ｓｐｏｔｉｆｙ.com" is spotify.com, while a lookalike
    letter (the dotless ı of "spotıfy.com") makes another domain. A host that ends with the root's dot is the same host.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:  # An IPv6 host without its closing bracket, or one NFKC gives a "/", "?", "#", "@" or ":".
        return None
    # A browser ends an http(s) link's host at a backslash, as at a slash, where urlsplit reads on: the two would name
    # different hosts ("https://spotify.com\@soundcloud.com/"). aiohttp refuses such a link, and no store has it.
    if parts.scheme not in ("http", "https") or not host or "\\" in parts.netloc:
        return None
    try:
        return host.encode("idna").decode("ascii").removesuffix(".")
    except UnicodeError:  # An empty label ("open..spotify.com") or one too long, which DNS cannot be asked for.
        return None


def on_domain(domain: str) -> re.Pattern[str]:
    """A host on this domain (a pattern, as link_host writes a host) or on one of its subdomains, for fullmatch."""
    return re.compile(rf"(?:[^.]+\.)*{domain}")
