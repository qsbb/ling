"""Shared validation for owner-selected Git clone addresses (no network I/O)."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

DEFAULT = "https://github.com/qsbb/ling.git"
MAX_URL = 400
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PART = re.compile(r"[A-Za-z0-9_.~-]+")


def allowed_address(value: str) -> bool:
    """Allow public and private LAN repositories, never host-local services."""
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (
        ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast or ip.is_reserved
    )


def normalize(value: object) -> str | None:
    """Accept unambiguous HTTP(S) clone URLs, never userinfo, refs, or options."""
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_URL:
        return None
    if not value.isascii() or not value.isprintable() or any(c in value for c in " @?#%\\"):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host or port == 0 or len(host) > 253:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if (
            host == "localhost"
            or host.endswith(".localhost")
            or not all(_LABEL.fullmatch(label) for label in host.split("."))
            or re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", host)
        ):
            return None
    else:
        if not allowed_address(host):
            return None
        if ip.version == 6:
            host = f"[{host}]"
    authority = host + (f":{port}" if port else "")
    if parts.netloc.lower() != authority:
        return None
    path = parts.path.removesuffix("/")
    if not path or any(
        part in (".", "..") or not _PART.fullmatch(part) for part in path.split("/")[1:]
    ):
        return None
    if (parts.scheme, port) in (("http", 80), ("https", 443)):
        authority = host
    return f"{parts.scheme}://{authority}{path}"
