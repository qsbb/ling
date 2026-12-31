"""Read an explicitly requested file, never a NapCat local path or an arbitrary URL."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from ling.capabilities.web_read import PublicWebReadError, request_public_get
from ling.ports.channel import AttachmentReadError, ChannelError, ChannelErrorKind

# Service budgets (not NapCat protocol limits). Clip callers' budgets too.
FILE_BYTES = 64 * 1024
CONTROL_BYTES = 16 * 1024
MESSAGE_BYTES = 256 * 1024
TOTAL_SECONDS = 4.0
# IDs originate only in segment.data.file_id; a canonical slash-prefixed QQ UUID
# is an ID, not a pathname to open. No basename, extension, URI or traversal here.
_OPAQUE = re.compile(
    r"(?:[a-zA-Z0-9_-]{1,256}|/(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}))"
)
EXPIRED = "real fileUUID not found!"
NO_PACKET = "packetBackend不可用"


def _location(raw: object) -> httpx.URL | None:
    if not isinstance(raw, str) or not raw or len(raw) > 4096 or "\\" in raw or "#" in raw:
        return None
    if any(ord(ch) < 32 or 127 <= ord(ch) < 160 or ch.isspace() for ch in raw):
        return None
    try:
        parts = urlsplit(raw)
        url = httpx.URL(raw)
        if (
            parts.scheme != "https" or not parts.hostname or "@" in parts.netloc
            or parts.port not in {None, 443} or url.userinfo
        ):
            return None
    except (ValueError, httpx.InvalidURL):
        return None
    return url


async def bounded_body(response: httpx.Response, limit: int) -> bytes:
    # Read wire bytes, not an automatically decompressed payload of unbounded size.
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise AttachmentReadError("failed")
    try:
        declared = int(response.headers.get("content-length", "0"))
    except ValueError:
        raise AttachmentReadError("failed") from None
    if declared < 0:
        raise AttachmentReadError("failed")
    if declared > limit:
        raise AttachmentReadError("too_large")
    if response.is_stream_consumed:
        # Some in-process transports synthesize Response(content=...). It is already resident;
        # do not return it unbounded. Actual network responses use the raw stream below.
        if len(response.content) > limit:
            raise AttachmentReadError("too_large")
        return response.content
    body = bytearray()
    if not isinstance(response.stream, httpx.AsyncByteStream):
        raise AttachmentReadError("failed")
    wire = response.stream.__aiter__()
    try:
        async for chunk in wire:
            if len(chunk) > limit - len(body):
                raise AttachmentReadError("too_large")
            body.extend(chunk)
    finally:
        # Do not leave httpx's async-generator wrapper pending at loop shutdown
        # when a mismatched Content-Length makes us stop after the first oversize chunk.
        close = getattr(wire, "aclose", None)
        if close is not None:
            await close()
    return bytes(body)


async def _download(url: httpx.URL, limit: int, *, video: bool = False) -> bytes:
    async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport:
        # No cookies, OneBot bearer header, redirects or environmental proxies.
        # The projection into a public IP retains the original Host and TLS identity.
        response = await request_public_get(transport, url)
        try:
            if response.status_code != 200:
                raise AttachmentReadError("failed")
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if mime in {"text/html", "application/xhtml+xml", "application/json"}:
                # CDN login/error/JSON envelope with HTTP 200 is not the requested file.
                raise AttachmentReadError("failed")
            if video and mime not in {"", "application/octet-stream", "video/mp4", "video/webm"}:
                raise AttachmentReadError("unsupported_type")
            if not video and mime.startswith(("image/", "audio/", "video/")):
                raise AttachmentReadError("not_text")
            return await bounded_body(response, limit)
        finally:
            await response.aclose()


async def fetch(
    call: Callable[[str, dict], Awaitable[object]], *, file_id: str | None,
    group_id: str, max_bytes: int, video: bool = False,
) -> bytes:
    if max_bytes < 1:
        raise AttachmentReadError("too_large")
    if not re.fullmatch(r"[0-9]{1,20}", group_id) or not file_id or not _OPAQUE.fullmatch(file_id):
        raise AttachmentReadError("channel_unavailable")
    try:
        async with asyncio.timeout(24 if video else TOTAL_SECONDS):
            # Only the configured connector can provide the CDN location for this
            # exact group file. Message segments and model output never provide URLs.
            data = await call("get_group_file_url", {"group_id": group_id, "file_id": file_id})
            target = _location(data.get("url")) if isinstance(data, dict) else None
            if target is None:
                raise AttachmentReadError("channel_unavailable")
            if video:
                return await _download(target, max_bytes, video=True)
            return await _download(target, min(max_bytes, FILE_BYTES))
    except ChannelError as exc:
        if exc.message == EXPIRED:
            raise AttachmentReadError("expired") from None
        if exc.kind in {ChannelErrorKind.unsupported, ChannelErrorKind.unauthorized, ChannelErrorKind.unreachable}:
            raise AttachmentReadError("channel_unavailable") from None
        raise AttachmentReadError("failed") from None
    except PublicWebReadError as exc:
        raise AttachmentReadError("channel_unavailable" if exc.reason == "blocked_address" else "failed") from None
    except (TimeoutError, httpx.TimeoutException):
        raise AttachmentReadError("timeout") from None
    except (httpx.HTTPError, OSError):
        raise AttachmentReadError("failed") from None
