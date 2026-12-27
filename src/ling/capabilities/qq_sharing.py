"""Original-message-only link cards and upload-only merged forwards."""

from __future__ import annotations

import re
from typing import Any

from ling.capabilities.qq_observation import cdn_url, clean
from ling.capabilities.qq_state import BoundScope, ScopeError, get_ref, remember

CARD = "send_tuwen_ark"
UPLOAD = "upload_forward_msg"


def public_link(text: str, position: int | None = None) -> tuple[str, str]:
    from urllib.parse import urlsplit

    from connectors.onebot.message import source_links

    links = list(source_links(text).values())
    if position is None:
        if len(links) != 1:
            raise ScopeError("choose_one_original_link")
        position = 1
    if not 1 <= position <= len(links):
        raise ScopeError("missing_original_link")
    url, _ = links[position - 1]
    from ling.capabilities.web_read import _checked_url

    parsed = _checked_url(url)
    host = parsed.raw_host.decode("ascii")
    if (
        parsed.scheme != "https"
        or urlsplit(url).fragment
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)
        or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
    ):
        raise ScopeError("unsupported_public_link")
    return url, host


async def card_fields(db: Any, s: BoundScope, args: dict) -> dict:
    from ling.capabilities.qq_objects import attachments, witnessed

    msg, _ = await witnessed(db, s, args["jump_message_ref"])
    url, _ = public_link(msg.text or "", args.get("link_index"))
    fields = {k: args[k] for k in ("title", "desc", "summary") if k in args}
    fields["jump_url"] = url
    if ref := args.get("preview_image_ref"):
        preview, _ = await witnessed(db, s, ref)
        images = [a for a in await attachments(db, s, preview) if a.kind == "image"]
        if len(images) != 1:
            raise ScopeError("choose_one_original_image")
        image = images[0].platform_ref or {}
        value = image.get("url") or image.get("media_ref")
        if not cdn_url(value):
            raise ScopeError("unsupported_preview_origin")
        fields["preview_url"] = value
    return fields


def valid_upload(p: dict, data: Any) -> bool:
    return (
        isinstance(data, dict)
        and type(data.get("message_id")) is int
        and data["message_id"] == 0
        and isinstance(data.get("res_id"), str)
        and 0 < len(data["res_id"]) <= 512
        and data["res_id"].isprintable()
        and bool(data["res_id"].strip())
        and data["res_id"] == data.get("forward_id")
        and (
            ("group_id" not in p and "group_id" not in data)
            or (
                "group_id" in p
                and type(data.get("group_id")) is int
                and str(data["group_id"]) == p["group_id"]
            )
        )
    )


async def _current(db: Any, s: BoundScope, refs: list[str], expected: list[str]) -> None:
    from ling.capabilities.qq_objects import witnessed

    actual = [(await witnessed(db, s, item))[1] for item in refs]
    if actual != expected:
        raise ScopeError("forward_sources_changed")


async def uploaded(db: Any, s: BoundScope, box: Any, args: dict, p: dict, data: dict) -> str:
    refs = args["source_message_refs"]
    ids = [node["data"]["id"] for node in p["message"]]
    await _current(db, s, refs, ids)
    return await remember(
        db,
        s,
        box,
        kind="sl_forward",
        value={"id": data["res_id"], "refs": refs, "ids": ids},
        source_message=refs[0],
    )


async def forward_id(db: Any, s: BoundScope, box: Any, ref: str) -> tuple[str, int | None]:
    value, row = await get_ref(db, s, box, ref, {"forward", "sl_forward"}, target=s.target)
    if row.kind == "forward":
        return value, None
    await _current(db, s, value["refs"], value["ids"])
    return value["id"], len(value["refs"])


def forward_contents(data: Any, expected: int | None = None) -> dict | None:
    """Summarize external nodes without issuing handles for nested users or attachments."""
    from connectors.onebot.message import parse_message

    nodes = data.get("messages", data.get("message")) if isinstance(data, dict) else data
    if not isinstance(nodes, list) or (expected is not None and len(nodes) != expected):
        return None
    items = []
    incomplete = len(nodes) > 25
    for node in nodes[:25]:
        if isinstance(node, dict) and node.get("type") == "node":
            node = node.get("data")
        if not isinstance(node, dict):
            return None
        content = node.get("message") or node.get("content") or node.get("raw_message")
        if not isinstance(content, (str, list)):
            return None
        sender = node.get("sender")
        name = sender.get("nickname") if isinstance(sender, dict) else None
        name = name or node.get("nickname") or node.get("name")
        parsed = parse_message(content)
        incomplete |= len(parsed.text) > 200 or bool(parsed.forward_ids)
        items.append(
            {
                "nickname": clean(name) if isinstance(name, str) else "",
                "text": clean(parsed.text),
                "attachment_types": sorted({x.kind for x in parsed.attachments}),
                "nested_forwards": len(parsed.forward_ids),
            }
        )
    return {"messages": items, "incomplete": incomplete}
