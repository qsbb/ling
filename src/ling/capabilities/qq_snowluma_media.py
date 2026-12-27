"""Group narration on both vendors, plus SnowLuma OCR and media cache refresh."""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import urlsplit

from ling.capabilities.qq_observation import cdn_url, clean
from ling.capabilities.qq_params import GROUP_REF, REF, TEXT, obj
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, keybox, remember

VOICE_LIST = "get_ai_characters"
GENERATE = "get_ai_record"
SEND = "send_group_ai_record"
OCR = "ocr_image"
CACHED = {"get_image": {"image", "emoji"}, "get_record": {"audio"}}
CACHED["get_file"] = CACHED["get_image"] | CACHED["get_record"]
READS = {VOICE_LIST, OCR, *CACHED}
GROUP_VOICE = {VOICE_LIST, GENERATE, SEND}
_VOICE = {"group_id": "string", "character": "string", "text": "string"}
CONTRACTS: dict[str, tuple[dict[str, Any], str]] = {
    VOICE_LIST: ({"group_id": "string"}, "voices"),
    GENERATE: (_VOICE, "narration"),
    SEND: (_VOICE, "sent"),
    OCR: ({"image": "string"}, "ocr"),
    **{k: ({"file_id": "string"}, "cached") for k in CACHED},
}


def schema(action: str, *, sl: bool = True) -> dict:
    if action in CACHED:
        return obj(
            {
                "message_ref": REF,
                "ordinal": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "原消息附件序号。只有一个对应附件时可省略",
                },
            },
            ("message_ref",),
        )
    if action == OCR:
        return obj({"resource_ref": REF}, ("resource_ref",))
    if action == VOICE_LIST:
        properties = {"group_ref": GROUP_REF, "start": {"type": "integer", "minimum": 0}}
        if not sl:
            properties["chat_type"] = {
                "type": "integer",
                "minimum": 0,
                "maximum": 5,
                "description": "默认 1 为朗读。其他模式仅浏览平台样本",
            }
        return obj(properties)
    return obj({"group_ref": GROUP_REF, "voice_ref": REF, "text": TEXT}, ("voice_ref", "text"))


def _key(v: Any) -> bool:
    return (
        isinstance(v, str)
        and bool(re.fullmatch(r"[a-zA-Z0-9_+.=-]{1,512}", v))
        and ".." not in v
        and v != "."
    )


async def _cached(db: Any, s: BoundScope, action: str, args: dict) -> dict:
    from ling.capabilities.qq_objects import attachments, witnessed

    msg, _ = await witnessed(db, s, args["message_ref"])
    items = [
        a.platform_ref
        for a in await attachments(db, s, msg)
        if a.kind in CACHED[action] and ("ordinal" not in args or args["ordinal"] == a.ordinal)
    ]
    if len(items) != 1 or not _key(items[0].get("file_id")):
        raise ScopeError("no_unique_cached_media")
    return items[0]


async def parameters(
    db: Any, c: Any, s: BoundScope, action: str, args: dict, *, sl: bool = True
) -> tuple[dict[str, Any], str, str | None]:
    from ling.capabilities.qq_objects import selected_group, source_value

    box = keybox(c)
    if action in CACHED:
        item = await _cached(db, s, action, args)
        return {"file_id": item["file_id"]}, s.target, args["message_ref"]
    if action == OCR:
        ref = args["resource_ref"]
        return (
            {"image": await source_value(db, s, box, ref, "resource", s.target)},
            s.target,
            ref if ref.startswith("msg_") else None,
        )
    target = await selected_group(db, s, box, args)
    p: dict[str, Any] = {"group_id": target}
    if action == VOICE_LIST and not sl:
        p["chat_type"] = args.get("chat_type", 1)
    if action in {GENERATE, SEND}:
        voice, _ = await get_ref(
            db, s, box, args["voice_ref"], {"sl_voice" if sl else "nc_voice"}, target=target
        )
        p.update(character=voice["id"], text=args["text"])
    return p, target, None


def prepare(action: str, p: dict) -> None:
    if action == OCR and not cdn_url(p["image"]):
        raise ScopeError("unsupported_resource_origin")
    if action in CACHED and not _key(p["file_id"]):
        raise ScopeError("invalid_media_cache_key")


def valid_result(action: str, data: Any) -> bool:
    if action == VOICE_LIST:
        return isinstance(data, list) and all(
            isinstance(group, dict)
            and isinstance(group.get("type"), str)
            and isinstance(group.get("characters"), list)
            and all(
                isinstance(voice, dict)
                and isinstance(voice.get("character_id"), str)
                and 0 < len(voice["character_id"]) <= 512
                and voice["character_id"].isprintable()
                and isinstance(voice.get("character_name"), str)
                and bool(voice["character_name"].strip())
                for voice in group["characters"]
            )
            for group in data
        )
    if action == GENERATE:
        return cdn_url(data)
    if not isinstance(data, dict):
        return False
    if action == OCR:
        return (
            isinstance(data.get("language"), str)
            and isinstance(data.get("texts"), list)
            and all(
                isinstance(row, dict)
                and isinstance(row.get("text"), str)
                and type(row.get("confidence")) in (int, float)
                and 0 <= row["confidence"] <= 100
                and math.isfinite(row["confidence"])
                for row in data["texts"]
            )
        )
    return (
        action in CACHED
        and isinstance(data.get("file_name"), str)
        and isinstance(data.get("file_size"), str)
        and bool(re.fullmatch("[0-9]{1,19}", data["file_size"]))
        and cdn_url(data.get("url"))
        and data.get("file") == data["url"]
    )


def _identity(url: str) -> tuple:
    parsed = urlsplit(url)
    # A fresh CDN signature can change. Resource keys and paths cannot.
    return (
        parsed.hostname,
        parsed.path,
        sorted(q for q in parsed.query.split("&") if q and not q.startswith("rkey=")),
    )


async def observe(
    db: Any,
    s: BoundScope,
    box: Any,
    action: str,
    args: dict,
    p: dict,
    data: Any,
    *,
    sl: bool = True,
) -> dict | None:
    if action in GROUP_VOICE and not valid_result(action, data):
        return None
    if action == OCR:
        return {
            "language": clean(data["language"]),
            "texts": [
                {"text": clean(x["text"]), "confidence": x["confidence"]}
                for x in data["texts"][:50]
            ],
            "incomplete": len(data["texts"]) > 50
            or any(len(x["text"]) > 200 for x in data["texts"][:50]),
        }
    if action in CACHED:
        try:
            item = await _cached(db, s, action, args)
        except ScopeError:
            return None
        original = item.get("url") or item.get("media_ref")
        if (
            p["file_id"] != item["file_id"]
            or not isinstance(original, str)
            or not cdn_url(original)
            or _identity(original) != _identity(data["url"])
        ):
            return None
        return {
            "file_size": int(data["file_size"]),
            "content_state": "metadata_only",
            "resource_ref": await remember(
                db,
                s,
                box,
                kind="sl_asset",
                source_message=args["message_ref"],
                value={"url": data["url"], "label": "原聊天媒体 · " + clean(data["file_name"])},
            ),
        }
    if action == GENERATE:
        return {
            "resource_ref": await remember(
                db,
                s,
                box,
                kind="sl_asset" if sl else "resource",
                value={"url": data, "label": "合成朗读 · " + clean(p["text"])} if sl else data,
            ),
            "group_delivery": "unknown",
        }
    choices = [(group["type"], v) for group in data for v in group["characters"]]
    start = args.get("start", 0)
    rows = []
    for category, voice in choices[start : start + 30]:
        name = clean(voice["character_name"])
        row = {"category": clean(category), "name": name}
        if p.get("chat_type", 1) == 1:
            row["voice_ref"] = await remember(
                db,
                s,
                box,
                kind="sl_voice" if sl else "nc_voice",
                target=p["group_id"],
                value={"id": voice["character_id"], "name": name},
            )
        if cdn_url(voice.get("preview_url")):
            row["preview_ref"] = await remember(
                db,
                s,
                box,
                kind="sl_asset" if sl else "resource",
                value={"url": voice["preview_url"], "label": "音色样本 · " + name}
                if sl
                else voice["preview_url"],
            )
        rows.append(row)
    out: dict[str, Any] = {"voices": rows}
    if start + len(rows) < len(choices):
        out["next_start"] = start + len(rows)
    return out
