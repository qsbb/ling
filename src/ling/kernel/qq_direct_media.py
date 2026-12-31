"""Prepare a selected QQ original for this dialogue request, never as transcript text."""
from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.media.chat_video import verified_mime
from ling.domains.media.service import MediaEvidenceService
from ling.domains.media.video import (
    MAX_CHAT_VIDEO_BYTES,
    MAX_VIDEO_BYTES,
    VideoReadError,
    extract_frames,
    guess_video_suffix,
)
from ling.infra.models import MessageAttachment, Window
from ling.kernel.quote_media import current_media_source
from ling.kernel.quote_resolver import ContentOrigin
from ling.ports.channel import AttachmentReadError, ChannelError
from ling.ports.model import ChatMessageIn, ImagePart, VideoPart


def _original_mime(data: bytes, kind: str, provided: str) -> str | None:
    declared = (provided or "").partition(";")[0].strip().lower()
    if kind == "video":
        if len(data) >= 12 and data[4:8] == b"ftyp":
            return "video/mp4" if declared in {"", "application/octet-stream"} else (
                declared if declared.startswith("video/") else None
            )
        if data.startswith(b"\x1aE\xdf\xa3"):
            return declared if declared.startswith("video/") else "video/webm"
        return declared if declared.startswith("video/") else None
    for header, mime in ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
                         (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif")):
        if data.startswith(header):
            return mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return declared if declared.startswith("image/") else None


async def video_frames(data: bytes, mime: str, platform_id: str, ordinal: int) -> ChatMessageIn:
    frames = await extract_frames(data, suffix=guess_video_suffix(mime), timed_upload=True)
    return ChatMessageIn(
        role="user", content=f"QQ 消息 {platform_id} 的附件 {ordinal + 1}（视频抽帧，仅部分画面，无音轨）",
        images=tuple(ImagePart.from_bytes(frame, "image/jpeg") for frame in frames.frames),
    )


async def direct_original(db: AsyncSession, *, window: Window, origin: ContentOrigin, connector,
                          row: MessageAttachment, message_id: str, platform_id: str, author: str,
                          ) -> tuple[str, ChatMessageIn | None]:
    """Recheck the exact record and same media grant before and after fetching bytes."""
    media = MediaEvidenceService(db, actor_id=window.actor_id)
    matches = getattr(connector, "recovery_header_matches", None)
    fetch = getattr(connector, "fetch_media", None)

    async def source():
        if (not callable(matches) or not matches(origin.receiver_account_ref)
                or not await current_media_source(db, window, message_id, origin) or not row.evidence_id):
            return None
        evidence = await media.get(row.evidence_id, window_id=window.id, require_authorization=True)
        return evidence if evidence and evidence.subject_id == author and evidence.kind == row.kind else None

    evidence = await source()
    if not evidence:
        return "unavailable", None
    if not callable(fetch):
        return "channel_unavailable", None
    try:
        async with asyncio.timeout(24):
            data, mime = await fetch(evidence.media_ref)
    except (TimeoutError, ChannelError, ValueError, OSError):
        return "failed", None
    if not data or (row.kind == "video" and len(data) > MAX_CHAT_VIDEO_BYTES):
        return "unavailable", None
    if row.kind == "video" and len(data) > MAX_VIDEO_BYTES:
        try:
            sample = await video_frames(data, await verified_mime(data), platform_id, row.ordinal)
        except (AttachmentReadError, VideoReadError, OSError):
            return "unsupported_type", None
        return ("original_attached", sample) if await source() else ("unavailable", None)
    mime = _original_mime(data, row.kind, mime)
    if not mime:
        return "unsupported_type", None
    if not await source():
        return "unavailable", None
    return "original_attached", ChatMessageIn(
        role="user", content=f"QQ 消息 {platform_id} 的附件 {row.ordinal + 1}（原始媒体）",
        images=(ImagePart.from_bytes(data, mime),) if row.kind != "video" else (),
        videos=(VideoPart.from_bytes(data, mime),) if row.kind == "video" else (),
    )
