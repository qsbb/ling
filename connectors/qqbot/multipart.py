"""QQ V2 large files: prepare -> isolated presigned PUTs -> per-part ACK -> merge.

Stage handles are never passed to a model, logged or reused for a different
target. Only the final send's native message ID is delivery evidence.
"""

from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import urlsplit

import httpx

from ling.ports.channel import ChannelError, ChannelErrorKind

from .surfaces import Target


def media_format(blob: bytes, mime: str, scopes: frozenset[str]) -> tuple[int, str]:
    if mime == "image/png" and blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return 1, "image.png"
    if mime == "image/jpeg" and blob.startswith(b"\xff\xd8\xff"):
        return 1, "image.jpg"
    if mime == "audio/silk" and blob.startswith(b"\x02#!SILK_V3"):
        return 3, "audio.silk"
    if "rich_video" in scopes and mime == "video/mp4" and len(blob) > 12 and blob[4:8] == b"ftyp":
        return 2, "video.mp4"
    if "rich_file" in scopes and mime == "application/pdf" and blob.startswith(b"%PDF-"):
        return 4, "document.pdf"
    raise ChannelError(ChannelErrorKind.unsupported, "当前账号/附件格式不符合上传合同")


def _url_ok(url: object) -> bool:
    if not isinstance(url, str) or len(url) > 8192 or "\\" in url or any(ord(c) < 33 for c in url):
        return False
    try:
        u = urlsplit(url)
        host = (u.hostname or "").lower()
        return (
            u.scheme == "https"
            and not u.username
            and not u.password
            and u.port in (None, 443)
            and any(
                host.endswith("." + suffix) or host == suffix
                for suffix in ("qq.com", "qq.com.cn", "qpic.cn", "myqcloud.com")
            )
        )
    except ValueError:
        return False


async def stage(c: Any, t: Target, blob: bytes, mime: str) -> str:
    if (
        t.surface not in {"group", "private"}
        or not c.config.supports_media
        or "multipart" not in c.config.official_scopes
        or not 0 < len(blob) <= min(c.config.media_download_max_bytes, 64 * 1024 * 1024)
    ):
        raise ChannelError(ChannelErrorKind.unsupported, "当前目标未启用分片上传或超出大小限制")
    typ, file = media_format(blob, mime, c.config.official_scopes)
    # MD5 and SHA1 are part of the wire protocol, not security boundaries.
    md5 = lambda data: hashlib.md5(data, usedforsecurity=False).hexdigest()  # noqa: E731
    pre = await c._post(
        t.path + "/upload_prepare",
        {
            "file_type": typ,
            "file_size": str(len(blob)),
            "file_name": file,
            "md5": md5(blob),
            "sha1": hashlib.sha1(blob, usedforsecurity=False).hexdigest(),
            "md5_10m": md5(blob[: 10 * 1024 * 1024]),
        },
    )
    failure = ChannelError(ChannelErrorKind.uncertain, "QQ 分片暂存未确认；未发送消息")
    if (
        not isinstance(pre, dict)
        or not isinstance(pre.get("upload_id"), str)
        or not 0 < len(pre["upload_id"]) <= 1024
    ):
        raise failure
    try:
        size = int(pre["block_size"])
    except (KeyError, ValueError, TypeError) as e:
        raise failure from e
    parts = pre.get("parts")
    if (
        size < 1
        or not isinstance(parts, list)
        or len(parts) > 128
        or len(parts) != (len(blob) + size - 1) // size
    ):
        raise failure
    plans = []
    for i, part in enumerate(parts):
        chunk = blob[i * size : (i + 1) * size]
        if (
            not isinstance(part, dict)
            or type(part.get("index")) is not int
            or part["index"] != i
            or str(part.get("block_size")) != str(len(chunk))
            or not _url_ok(part.get("presigned_url"))
        ):
            raise failure
        plans.append((part["presigned_url"], chunk))
    # Never reuse Bot access-token headers, cookies, HTTP proxy settings, or user
    # credentials on an object-storage URL; no redirects or retries after loss.
    async with httpx.AsyncClient(
        timeout=c.config.timeout_seconds,
        follow_redirects=False,
        trust_env=False,
        transport=getattr(c, "_official_storage_transport", None),
    ) as storage:
        for i, (url, chunk) in enumerate(plans):
            try:
                resp = await storage.put(url, content=chunk)
            except httpx.HTTPError as e:
                raise failure from e
            if resp.status_code not in (200, 201, 204):
                raise failure
            ack = await c._post(
                t.path + "/upload_part_finish",
                {
                    "upload_id": pre["upload_id"],
                    "part_index": i,
                    "block_size": str(len(chunk)),
                    "md5": md5(chunk),
                },
            )
            if ack != {}:
                raise failure
    merge = await c._post(
        t.path + "/files",
        {"file_type": typ, "srv_send_msg": False, "file_name": file, "upload_id": pre["upload_id"]},
    )
    if (
        not isinstance(merge, dict)
        or not isinstance(merge.get("file_info"), str)
        or not 0 < len(merge["file_info"]) <= 8192
    ):
        raise failure
    return merge["file_info"]
