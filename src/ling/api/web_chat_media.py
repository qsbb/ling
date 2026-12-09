"""Original media explicitly attached to an Agent chat turn, read only for that generation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from sqlalchemy import select

from ling.domains.media.service import MediaEvidenceService
from ling.infra.db import independent_session_scope
from ling.infra.models import Message, Window
from ling.ports.config import EffectiveConfig
from ling.ports.model import ChatMessageIn, ImagePart, VideoPart

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
VIDEO_SUFFIXES = {"video/mp4": ".mp4", "video/webm": ".webm"}


def _boxes(buf: memoryview):
    """Iterate ISO BMFF box headers without trusting sizes or copying payloads."""
    offset = 0
    while offset + 8 <= len(buf):
        size = int.from_bytes(buf[offset:offset + 4], "big")
        tag = bytes(buf[offset + 4:offset + 8])
        head = 8
        if size == 1:
            if offset + 16 > len(buf):
                return
            size = int.from_bytes(buf[offset + 8:offset + 16], "big")
            head = 16
        if size == 0:
            size = len(buf) - offset
        if size < head or offset + size > len(buf):
            return
        yield tag, buf[offset + head:offset + size]
        offset += size


def sniff_upload(data: bytes) -> str | None:
    from ling.api.routes.media import _sniff_image_mime

    if image := _sniff_image_mime(data):
        return image
    if len(data) >= 12 and data[4:8] == b"ftyp":
        for tag, movie in _boxes(memoryview(data)):
            if tag == b"moov" and any(
                h[8:12] == b"vide" for t, tr in _boxes(movie) if t == b"trak"
                for m, md in _boxes(tr) if m == b"mdia" for k, h in _boxes(md) if k == b"hdlr"
            ):
                return "video/mp4"
    # WebM CodecID elements for the format's three standardized video codecs.
    if (data.startswith(b"\x1a\x45\xdf\xa3") and b"\x42\x82\x84webm" in data[:4096]
            and any(b"\x86\x85" + codec in data for codec in (b"V_VP8", b"V_VP9", b"V_AV1"))):
        return "video/webm"
    return None


def read_upload(media_root: Path, evidence_id: str, media_ref: str) -> tuple[bytes, str] | None:
    """Only the file written by this upload endpoint, never a connector URL or another upload."""
    if not media_ref.startswith("file:"):
        return None
    path = Path(media_ref[5:])
    if path.stem != evidence_id or not path.is_absolute():
        return None
    try:
        if path.resolve().parent != media_root.resolve() or path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as item:
            data = item.read(MAX_UPLOAD_BYTES + 1)
    except (OSError, RuntimeError, ValueError):
        return None
    mime = sniff_upload(data) if 0 < len(data) <= MAX_UPLOAD_BYTES else None
    return (data, mime) if mime else None


def original_loader(
    *, config: EffectiveConfig, actor_id: str, subject_id: str, window_id: str,
    turn_id: str, media_root: Path, attachments: Sequence[tuple[str, str]],
) -> Callable[[], Awaitable[list[ChatMessageIn]]] | None:
    if not attachments:
        return None
    from ling.domains.media.routing import use_dialogue_original

    selected = [(key, kind) for key, kind in attachments if use_dialogue_original(config, kind)]
    if not selected:
        return None

    async def load() -> list[ChatMessageIn]:
        parts: list[ChatMessageIn] = []
        async with independent_session_scope() as db:
            # The original input can be recalled between a post/retry and backend execution.
            source = await db.scalar(select(Message).join(Window, Window.id == Message.window_id).where(
                Window.channel == "web", Window.actor_id == actor_id, Window.subject_id == subject_id,
                Message.window_id == window_id, Message.turn_id == turn_id, Message.role == "user",
                Message.recalled_at.is_(None), Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
            ))
            if source is None:
                return []
            linked = {(att.get("evidence_id"), att.get("kind")) for att in source.attachments_json or ()
                      if isinstance(att, dict)}
            media = MediaEvidenceService(db, actor_id=actor_id)
            for key, kind in selected:
                if (key, kind) not in linked:
                    continue
                row = await media.get(key, window_id=window_id, require_authorization=True)
                if not row or row.subject_id != subject_id or row.kind != kind:
                    continue
                loaded = await asyncio.to_thread(read_upload, media_root, key, row.media_ref)
                if not loaded or loaded[1].split("/", 1)[0] != kind:
                    parts.append(ChatMessageIn(role="user", content="此条附件原件不可读，不能依据其内容回答。"))
                    continue
                data, mime = loaded
                parts.append(ChatMessageIn(role="user", content="本条消息附带的原件：",
                    images=(ImagePart.from_bytes(data, mime),) if kind == "image" else (),
                    videos=(VideoPart.from_bytes(data, mime),) if kind == "video" else ()))
        return parts

    return load
