"""Explicit owner contributions. Retain small visual samples only, never the original file."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from io import BytesIO

from PIL import Image, ImageOps

from ling.domains.media.image_format import sniff_image_mime
from ling.domains.media.video import LONG_SIDE, MAX_FRAMES, VideoReadError, extract_frames


def _thumbnail(data: bytes) -> bytes:
    try:
        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as source:
            if (Image.MAX_IMAGE_PIXELS and source.width * source.height > Image.MAX_IMAGE_PIXELS) or getattr(source, "is_animated", False):
                raise VideoReadError("请提供尺寸适中的静态图片")
            source.thumbnail((LONG_SIDE, LONG_SIDE))
            frame = ImageOps.exif_transpose(source).convert("RGB")
            frame.info.clear()
            out = BytesIO()
            frame.save(out, format="JPEG", quality=85)
            return out.getvalue()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError) as exc:
        raise VideoReadError("无法读取这张图片") from exc


async def samples(parts: list[bytes]) -> tuple[str, str, list[int], list[bytes]]:
    if not 1 <= len(parts) <= MAX_FRAMES or not all(parts):
        raise VideoReadError(f"请上传一段视频或 1 至 {MAX_FRAMES} 张图片")
    digest = sha256()
    for part in parts:
        digest.update(sha256(part).digest())
    if all(sniff_image_mime(data) in {"image/jpeg", "image/png", "image/webp"} for data in parts):
        frames = [await asyncio.to_thread(_thumbnail, data) for data in parts]
        return "album", digest.hexdigest(), [], frames
    if len(parts) != 1:
        raise VideoReadError("请把短片和图集分开上传")
    data = parts[0]
    if data[4:8] == b"ftyp":
        suffix = ".mp4"
    elif data.startswith(b"\x1a\x45\xdf\xa3"):
        suffix = ".webm"
    else:
        raise VideoReadError("支持 MP4、WebM 短片和 JPG、PNG、WebP 静态图集")
    sample = await extract_frames(data, suffix=suffix, timed_upload=True)
    if not sample.count or sample.count != len(set(sample.positions_ms)):
        raise VideoReadError("无法核对短片的采样点")
    return "clip", digest.hexdigest(), list(sample.positions_ms), sample.frames
