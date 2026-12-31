"""A filename can nominate a video for inspection. Only the decoder verifies its bytes."""

from pathlib import Path

_SUFFIXES = {".mp4": "video/mp4", ".webm": "video/webm"}


def video_file_mime(name: str | None) -> str | None:
    return _SUFFIXES.get(Path(name or "").suffix.casefold())


def video_file(kind: str, name: str | None) -> bool:
    return kind == "file" and video_file_mime(name) is not None
