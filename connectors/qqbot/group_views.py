"""Official account/group read models; avoid exporting join tokens or raw cursors."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from ling.capabilities.qq_state import BoundScope, ScopeError, keybox, remember
from ling.ports.channel import ChannelError, ChannelErrorKind

from . import evidence
from .surfaces import Target

PAGES = {
    "members": ("members", "members", "member"),
    "requests": ("join_request_list", "list", "request"),
    "blacklist": ("member_blacklist", "users", "blacklisted"),
}


async def page(
    c: Any, s: BoundScope, ref: str, t: Target, name: str, cursor_ref: str | None
) -> dict[str, Any]:
    path, attr, kind = PAGES[name]
    query = ""
    if cursor_ref:
        v = await evidence.resolve(c, s, ref, cursor_ref, "cursor")
        if v.get("view") != name:
            raise ScopeError("wrong_view")
        query = "?" + urlencode({"cursor": v["token"]})
    raw = await c.api_get(t.path + "/" + path + query)
    if not isinstance(raw, dict) or not isinstance(raw.get(attr), list) or len(raw[attr]) > 100:
        raise ChannelError(ChannelErrorKind.uncertain, "群查询结果形状与合同不符")
    witnessed_requests = {}
    if kind == "request":
        witnessed_requests = {
            r["value"]["token"]: r["ref"]
            for r in await evidence.entries(c, s, ref, {"request"}, include_values=True)
        }
    items = []
    async with evidence.factory(c)() as db:
        box = keybox(c)
        for item in raw[attr]:
            if not isinstance(item, dict) or not (
                member := evidence.atom(item.get("member_openid"))
            ):
                continue
            v = {"member": member}
            token: Any = member
            if kind == "request":
                token = item.get("join_request_id")
                if (
                    not isinstance(token, str)
                    or not 0 < len(token) <= 1024
                    or item.get("auto_approved") is not None
                ):
                    continue
                v["token"] = token
            if kind == "request":
                handle = witnessed_requests.get(token)
                # Listing a pending application is an observation. Only a matching
                # authenticated original event supplies a mutable review handle.
                items.append(
                    {
                        "handle": handle,
                        "review_available": handle is not None,
                        **{
                            k: item[k][:96]
                            for k in ("username", "apply_source")
                            if isinstance(item.get(k), str)
                        },
                    }
                )
                continue
            handle = await remember(
                db,
                s,
                box,
                kind="qo_" + kind,
                target=evidence.locator(ref),
                value=v,
                event_key=f"{ref}/{token}",
                ttl=86400 if kind == "request" else 600,
            )
            items.append(
                {
                    "handle": handle,
                    **{
                        k: item[k][:96]
                        for k in ("username", "member_role", "apply_source")
                        if isinstance(item.get(k), str)
                    },
                }
            )
        cursor = raw.get("next_cursor")
        if cursor and (not isinstance(cursor, str) or len(cursor) > 1024):
            raise ChannelError(ChannelErrorKind.uncertain, "后续游标不可用")
        next_ref = (
            await remember(
                db,
                s,
                box,
                kind="qo_cursor",
                target=evidence.locator(ref),
                value={"view": name, "token": cursor},
                ttl=300,
            )
            if cursor
            else None
        )
    return {"items": items, "next": next_ref, "complete": not bool(cursor)}


async def remember_push(c: Any, s: BoundScope, ref: str, allowed: bool, group: bool) -> None:
    when = datetime.now(UTC).timestamp()
    event = ("GROUP_MSG_" if group else "C2C_MSG_") + ("RECEIVE" if allowed else "REJECT")
    async with evidence.factory(c)() as db:
        await remember(
            db,
            s,
            keybox(c),
            kind="qo_push",
            target=evidence.locator(ref),
            value={"event": event, "at": when},
            ttl=86400,
        )
