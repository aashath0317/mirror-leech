"""File-hoster link resolvers, copied from mirror-leech-telegram-bot.

direct_link_generator.py and url_shortener_bypass.py are the bot's own files
with only their imports changed (see _shim.py). This wrapper gives them a
small, uniform interface.
"""
import inspect
import re
from urllib.parse import urlparse

from . import direct_link_generator as _dlg
from ._shim import DirectDownloadLinkException, is_share_link
from .url_shortener_bypass import is_url_shortener

# Handled natively by Drive Stream, so never sent to the resolvers.
_NATIVE = ("mega.nz", "mega.co.nz", "drive.google.com", "docs.google.com")

# Every domain the bot's dispatcher mentions, read from its source so this list
# stays right when the copied file is refreshed from the bot.
_DOMAINS = sorted({d for d in re.findall(r'"([a-z0-9-]+(?:\.[a-z0-9-]+)+)"',
                                         inspect.getsource(_dlg.direct_link_generator))
                   if d not in _NATIVE})
_DEAD = re.compile(r'R\.I\.P')


def is_supported(link):
    host = (urlparse(link).hostname or "").lower()
    if not host or any(n in host for n in _NATIVE):
        return False
    return any(d in host for d in _DOMAINS) or is_url_shortener(host) or is_share_link(link)


def _headers(h):
    """The bot passes headers as "Name: value" strings, alone or in a list."""
    if not h:
        return {}
    out = {}
    for line in ([h] if isinstance(h, str) else h):
        name, _, value = str(line).partition(":")
        if name.strip() and value.strip():
            out[name.strip()] = value.strip()
    return out


def resolve(link):
    """Direct download links for a hoster page: [{url, headers, path, size, title}]."""
    res = _dlg.direct_link_generator(link)
    if isinstance(res, str):
        return [{"url": res, "headers": {}, "path": None, "size": None, "title": None}]
    if isinstance(res, tuple):
        return [{"url": res[0], "headers": _headers(res[1] if len(res) > 1 else None),
                 "path": None, "size": None, "title": None}]
    if isinstance(res, dict):
        hdr = _headers(res.get("header"))
        title = res.get("title") or None
        out = []
        for c in res.get("contents", []):
            path = "/".join(p for p in (c.get("path", "").strip("/"), c.get("filename", "")) if p) or None
            out.append({"url": c["url"], "headers": hdr, "path": path, "size": c.get("size"), "title": title})
        if not out:
            raise DirectDownloadLinkException("No files found behind that link")
        return out
    raise DirectDownloadLinkException(f"Unexpected resolver result: {type(res).__name__}")
