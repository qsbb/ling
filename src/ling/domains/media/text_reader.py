"""One-turn plain-text attachments; sizes are hard limits, not trust in QQ metadata."""

import hashlib
import unicodedata
from dataclasses import dataclass

from ling.ports.channel import AttachmentReadError as AttachmentReadError

MAX_BYTES = 64 * 1024
MAX_CHARS = 2400
MAX_FILES = 4
DEADLINE_SECONDS = 4
RETRY_SECONDS = 600


@dataclass(frozen=True)
class TextRead:
    excerpt: str
    chars: int
    sha256: str


def preflight(name: str | None, declared: int | None) -> None:
    if not (name or "").casefold().endswith((".md", ".markdown", ".txt")):
        raise AttachmentReadError("unsupported_type")
    if declared is not None and declared > MAX_BYTES:
        raise AttachmentReadError("too_large")


def read_text(body: bytes, *, limit: int = MAX_CHARS) -> TextRead:
    if len(body) > MAX_BYTES:
        raise AttachmentReadError("too_large")
    if b"\x00" in body:
        raise AttachmentReadError("not_text")
    try:
        text = body.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        raise AttachmentReadError("not_text") from None
    text = "".join(c for c in text if c in "\n\t" or not unicodedata.category(c).startswith("C"))
    return TextRead(text[:limit], len(text), hashlib.sha256(body).hexdigest())
