"""QQ file cards are only candidates. Verify the selected bytes before exposing them."""
from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from ling.domains.media.video import MAX_CHAT_VIDEO_BYTES, _run_decoder
from ling.ports.channel import AttachmentReadError

_SUFFIXES = {".mp4": "video/mp4", ".webm": "video/webm"}


def video_file(kind: str, name: str | None) -> bool:
    return kind == "file" and Path(name or "").suffix.casefold() in _SUFFIXES


async def verified_mime(data: bytes, *, name: str | None = None) -> str:
    """Force a local demuxer and require a video stream, excluding attached artwork."""
    if len(data) > MAX_CHAT_VIDEO_BYTES:
        raise AttachmentReadError("too_large")
    if len(data) >= 12 and data[4:8] == b"ftyp":
        container, mime = "mov", "video/mp4"
    elif data.startswith(b"\x1aE\xdf\xa3") and b"webm" in data[:128]:
        container, mime = "matroska", "video/webm"
    else:
        raise AttachmentReadError("unsupported_type")
    if name is not None and _SUFFIXES.get(Path(name).suffix.casefold()) != mime:
        raise AttachmentReadError("unsupported_type")
    probe = shutil.which("ffmpeg")
    if not probe:
        raise AttachmentReadError("channel_unavailable")
    # Unlink on success, failed validation and cancellation. No media cache or source URL on disk.
    with tempfile.TemporaryDirectory(prefix="ling-qq-video-") as directory:
        source = Path(directory) / "clip"
        source.write_bytes(data)
        try:
            code, result, _ = await _run_decoder(
                probe, "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-f", container,
                "-i", str(source), "-map", "0:V:0", "-frames:v", "1", "-vf", "scale=1:1",
                "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        except (OSError, TimeoutError):
            raise AttachmentReadError("failed") from None
    if code or len(result) != 1:
        raise AttachmentReadError("unsupported_type")
    return mime


async def fetch_video_file(connector, *, group: str, ref: dict, name: str | None,
                           size: int | None) -> tuple[bytes, str]:
    read = getattr(connector, "fetch_group_video", None)
    file_id = ref.get("file_id")
    if (not video_file("file", name) or ref.get("segment_type") != "file" or ref.get("is_dir")
            or not group or not isinstance(file_id, str) or not file_id or not callable(read)):
        raise AttachmentReadError("unsupported_type")
    if size is not None and size > MAX_CHAT_VIDEO_BYTES:
        raise AttachmentReadError("too_large")
    data = await read(group_id=group, file_id=file_id, max_bytes=MAX_CHAT_VIDEO_BYTES)
    return data, await verified_mime(data, name=name)
