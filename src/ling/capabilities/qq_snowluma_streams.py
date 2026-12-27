"""SnowLuma file transfers. Only the connector can name a local stream object."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from typing import Any

from connectors.onebot.business import invoke

from ling.capabilities.qq_observation import cdn_url
from ling.capabilities.qq_params import REF, obj
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember
from ling.ports.channel import ChannelError, ChannelErrorKind

UPLOAD = "upload_file_stream"
DOWNLOAD = "download_file"
FILE = "download_file_stream"
IMAGE = "download_file_image_stream"
RECORD = "download_file_record_stream"
READS = {FILE, IMAGE, RECORD}
_TAG = r"[0-9a-f]{32}"
_NAME = rf"ling_{_TAG}\.bin"
_SHA = r"[a-f0-9]{64}"
LIMIT = 1024 * 1024
RETENTION = 600
CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    UPLOAD: (
        {
            "stream_id": "string",
            "is_complete?": "boolean",
            "filename?": "string",
            "file_size?": "integer",
            "expected_sha256?": "string",
            "total_chunks?": "integer",
            "chunk_data?": "string",
            "chunk_index?": "integer",
            "file_retention?": "integer",
        },
        "chunk_or_complete",
    ),
    DOWNLOAD: ({"url": "string", "name": "string"}, "saved"),
    **{k: ({"file": "string"}, "verified_bytes") for k in READS},
}


def schema(action: str) -> dict:
    if action not in READS:
        return obj({"resource_ref": REF}, ("resource_ref",))
    desc = "包含对应图片或语音的原消息"
    if action == FILE:
        desc += "，也可用本会话流式上传得到的文件引用或已选的 QQ 资源"
    return obj(
        {
            "file_ref": {**REF, "description": desc},
            "ordinal": {
                "type": "integer",
                "minimum": 0,
                "description": "原消息中有多个对应附件时按附件序号选择",
            },
        },
        ("file_ref",),
    )


def _under(path: Any, suffix: str) -> bool:
    if not isinstance(path, str) or not 0 < len(path) <= 2048 or not path.isprintable():
        return False
    normalized = path.replace("\\", "/")
    return (
        bool(re.match(r"^(?:[a-zA-Z]:)?/(?!/)", normalized))
        and all(part not in {".", ".."} for part in normalized.split("/"))
        and normalized.endswith("/" + suffix)
    )


def _staged(path: str, receiver: str, tag: str) -> bool:
    return _under(path, f"upload/{receiver}/{tag}__ling_{tag}.bin")


def prepare(action: str, p: dict) -> None:
    if action == DOWNLOAD:
        if not cdn_url(p["url"]) or not re.fullmatch(_NAME, p["name"]):
            raise ScopeError("invalid_saved_source")
        return
    if action in READS:
        if cdn_url(p["file"]):
            return
        match = re.search(
            r"/upload/([1-9][0-9]{3,19})/(" + _TAG + r")__", p["file"].replace("\\", "/")
        )
        if action != FILE or not match or not _staged(p["file"], *match.groups()):
            raise ScopeError("invalid_stream_source")
        return
    tag = p["stream_id"]
    if not re.fullmatch(_TAG, tag):
        raise ScopeError("invalid_upload_identifier")
    if p == {"stream_id": tag, "is_complete": True}:
        return
    if (
        set(p)
        != {
            "stream_id",
            "filename",
            "file_size",
            "expected_sha256",
            "total_chunks",
            "chunk_data",
            "chunk_index",
            "file_retention",
        }
        or p["filename"] != f"ling_{tag}.bin"
        or p["chunk_index"] != 0
        or p["total_chunks"] != 1
        or p["file_retention"] != RETENTION * 1000
        or not 0 < p["file_size"] <= LIMIT
        or len(p["chunk_data"]) != 4 * ((p["file_size"] + 2) // 3)
    ):
        raise ScopeError("invalid_upload_chunk")
    try:
        body = base64.b64decode(p["chunk_data"], validate=True)
    except ValueError:
        raise ScopeError("invalid_upload_chunk") from None
    if len(body) != p["file_size"] or hashlib.sha256(body).hexdigest() != p["expected_sha256"]:
        raise ScopeError("invalid_upload_digest")


def valid_result(action: str, p: dict, data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if action == DOWNLOAD:
        return _under(data.get("file"), "data/downloads/" + p["name"])
    if action in READS:
        return (
            type(data.get("file_size")) is int
            and 0 <= data["file_size"] <= LIMIT
            and isinstance(data.get("content_sha256"), str)
            and bool(re.fullmatch(_SHA, data["content_sha256"]))
        )
    if data.get("stream_id") != p["stream_id"] or not all(
        type(data.get(k)) is int and data[k] == 1 for k in ("received_chunks", "total_chunks")
    ):
        return False
    if not p.get("is_complete"):
        return data.get("type") == "stream" and data.get("status") == "chunk_received"
    return (
        data.get("type") == "response"
        and data.get("status") == "file_complete"
        and type(data.get("file_size")) is int
        and 0 < data["file_size"] <= LIMIT
        and data.get("file_name") == f"ling_{p['stream_id']}.bin"
        and isinstance(data.get("file_path"), str)
        and isinstance(data.get("sha256"), str)
        and bool(re.fullmatch(_SHA, data["sha256"]))
    )


async def stage(db: Any, c: Any, s: BoundScope, ref: str, body: bytes) -> dict:
    from ling.capabilities import qq_snowluma

    tag = secrets.token_hex(16)
    sha = hashlib.sha256(body).hexdigest()
    part = {
        "stream_id": tag,
        "total_chunks": 1,
        "chunk_index": 0,
        "filename": f"ling_{tag}.bin",
        "file_size": len(body),
        "expected_sha256": sha,
        "chunk_data": base64.b64encode(body).decode("ascii"),
        "file_retention": RETENTION * 1000,
    }
    for p in (part, {"stream_id": tag, "is_complete": True}):
        if await c.verified_recovery_receiver(refresh=True) != s.receiver:
            raise ScopeError("upload_account_changed")
        data = await invoke(c, UPLOAD, qq_snowluma.prepare(UPLOAD, p))
        if not valid_result(UPLOAD, p, data):
            raise ChannelError(ChannelErrorKind.uncertain, "流式上传回执不完整")
    if (
        data["file_size"] != len(body)
        or data["sha256"] != sha
        or not _staged(data["file_path"], s.receiver, tag)
        or await c.verified_recovery_receiver(refresh=True) != s.receiver
    ):
        raise ChannelError(ChannelErrorKind.uncertain, "未核实本账号暂存内容")
    source = ref if ref.startswith("msg_") else None
    if not source:
        _, row = await get_ref(db, s, keybox(c), ref, {"sl_asset", "resource"}, target=s.target)
        source = row.source_message
    handle = await remember(
        db,
        s,
        keybox(c),
        kind="sl_stream",
        source_message=source,
        ttl=RETENTION,
        value={"path": data["file_path"], "tag": tag, "size": len(body), "sha256": sha},
    )
    return {"file_ref": handle, "sha256": sha, "file_size": len(body)}


async def _read(
    db: Any, s: BoundScope, box: Any, action: str, args: dict
) -> tuple[str, dict | None]:
    from ling.capabilities.qq_objects import attachments, witnessed

    ref = args["file_ref"]
    if ref.startswith("msg_"):
        msg, _ = await witnessed(db, s, ref)
        kinds = {
            IMAGE: {"image", "emoji"},
            RECORD: {"audio"},
            FILE: {"image", "emoji", "audio", "file", "video"},
        }[action]
        matches = [
            a.platform_ref
            for a in await attachments(db, s, msg)
            if a.kind in kinds and ("ordinal" not in args or a.ordinal == args["ordinal"])
        ]
        if len(matches) != 1:
            raise ScopeError("choose_one_stream_attachment")
        data = matches[0]
        url = data.get("url") or data.get("media_ref")
    else:
        if action != FILE or "ordinal" in args:
            raise ScopeError("expected_original_stream_attachment")
        v, row = await get_ref(
            db, s, box, ref, {"sl_stream", "sl_asset", "resource"}, target=s.target
        )
        if row.kind == "sl_stream":
            if not _staged(v["path"], s.receiver, v["tag"]):
                raise ScopeError("wrong_stream_account")
            return v["path"], v
        url = v["url"] if row.kind == "sl_asset" else v
    if not isinstance(url, str) or not cdn_url(url):
        raise ScopeError("no_verified_qq_resource")
    return url, None


async def parameters(
    db: Any, c: Any, s: BoundScope, action: str, args: dict
) -> tuple[dict, str, str | None]:
    from ling.capabilities.qq_objects import source_value
    from ling.capabilities.qq_resources import source_bytes

    if action in READS:
        file, _ = await _read(db, s, keybox(c), action, args)
        ref = args["file_ref"]
        return {"file": file}, s.target, ref if ref.startswith("msg_") else None
    ref = args["resource_ref"]
    if not ref.startswith("msg_"):
        await get_ref(db, s, keybox(c), ref, {"resource", "sl_asset"}, target=s.target)
    if action == UPLOAD:
        body = await source_bytes(db, c, s, ref)
        return await stage(db, c, s, ref, body), s.target, None
    url = await source_value(db, s, keybox(c), ref, "resource", s.target)
    return {"url": url, "name": f"ling_{secrets.token_hex(16)}.bin"}, s.target, None


async def observe(
    db: Any, s: BoundScope, box: Any, action: str, args: dict, p: dict, data: dict
) -> dict | None:
    try:
        file, v = await _read(db, s, box, action, args)
    except ScopeError:
        return None
    if file != p["file"] or (
        v and (v["size"] != data["file_size"] or v["sha256"] != data["content_sha256"])
    ):
        return None
    return {"content_sha256": data["content_sha256"], "file_size": data["file_size"]}
