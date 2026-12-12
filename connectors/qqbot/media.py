"""Prepare a QQ v2 file upload from caller-supplied bytes, never a URL/path.

A file_info is scoped to the destination. Do not cache or transport it across
conversations. srv_send_msg=False separates staging from visible delivery.
"""

from __future__ import annotations

import base64
import binascii

from ling.contracts.v1 import AttachmentKind
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

MAX_INLINE_BYTES = 5_000_000
FORMATS = {
    AttachmentKind.image: (1, ("image/png", "image/jpeg")),
    AttachmentKind.audio: (3, ("audio/silk",)),
}


def upload_body(message: OutboundMessage, scopes: frozenset[str] = frozenset()) -> dict | None:
    count = len(message.media_refs) + len(message.attachments)
    if not count:
        return None
    if count != 1:
        raise ChannelError(
            ChannelErrorKind.unsupported, "QQ 富媒体一次仅能发送一个附件，请分条发送"
        )
    if message.attachments:
        item = message.attachments[0]
        kind, ref, mime = item.kind, item.ref, (item.mime_type or "").lower()
        if item.caption and item.caption != message.text:
            raise ChannelError(ChannelErrorKind.unsupported, "QQ 富媒体附件说明须由正文明确承载")
    else:
        kind, ref, mime = AttachmentKind.image, message.media_refs[0], ""
    formats = dict(FORMATS)
    if "rich_video" in scopes:
        formats[AttachmentKind.video] = (2, ("video/mp4",))
    if "rich_file" in scopes:
        formats[AttachmentKind.file] = (4, ("application/pdf",))
    if kind not in formats:
        raise ChannelError(ChannelErrorKind.unsupported, "此 QQ 富媒体类型暂未适配")
    file_type, mime_types = formats[kind]
    if ref.startswith("base64://"):
        encoded = ref[9:]
    elif ref.startswith("data:"):
        header, sep, encoded = ref[5:].partition(",")
        if not sep or not header.endswith(";base64") or header[:-7].lower() not in mime_types:
            raise ChannelError(ChannelErrorKind.unsupported, "QQ 富媒体 data URI 类型不匹配")
        if mime and mime != header[:-7].lower():
            raise ChannelError(ChannelErrorKind.rejected, "QQ 富媒体 MIME 与附件声明不一致")
        mime = header[:-7].lower()
    else:
        raise ChannelError(
            ChannelErrorKind.unsupported, "QQ 富媒体仅接收已授权的内联字节，不读取外部 URL 或路径"
        )
    if mime and mime not in mime_types:
        raise ChannelError(ChannelErrorKind.unsupported, "QQ 富媒体不支持该编码")
    if not encoded or len(encoded) > 4 * ((MAX_INLINE_BYTES + 2) // 3):
        raise ChannelError(ChannelErrorKind.rejected, "QQ 富媒体内容为空或超过直传上限")
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ChannelError(ChannelErrorKind.rejected, "QQ 富媒体 base64 无效") from exc
    if len(blob) > MAX_INLINE_BYTES:
        raise ChannelError(ChannelErrorKind.rejected, "QQ 富媒体超过直传上限")
    detected = ""
    if blob.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = "image/png"
    elif blob.startswith(b"\xff\xd8\xff"):
        detected = "image/jpeg"
    elif blob.startswith(b"\x02#!SILK_V3") and len(blob) > 10:
        detected = "audio/silk"
    elif len(blob) >= 12 and blob[4:8] == b"ftyp":
        detected = "video/mp4"
    elif blob.startswith(b"%PDF-"):
        detected = "application/pdf"
    if detected not in mime_types or (mime and detected != mime):
        raise ChannelError(ChannelErrorKind.rejected, "QQ 富媒体内容与声明的图片/语音格式不匹配")
    safe_name = {"image/png": "image.png", "image/jpeg": "image.jpg", "audio/silk": "audio.silk",
                 "video/mp4": "video.mp4", "application/pdf": "document.pdf"}[detected]
    return {"file_type": file_type, "file_data": encoded, "srv_send_msg": False, "file_name": safe_name}
