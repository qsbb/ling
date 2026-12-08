"""Bind a chosen public link to its observed source and a single destination."""
from __future__ import annotations

import hashlib
import ipaddress
import json
from urllib.parse import urlsplit

from connectors.onebot.message import CHAT_HTTP_URL
from sqlalchemy import select, text

from ling.domains.intent.service import IntentService
from ling.domains.proactive.binding import target_fingerprint
from ling.infra.models import (
    ActivityRow,
    IdempotencyKey,
    IntentRow,
    KnowledgeItem,
    Message,
    Window,
    utcnow,
)
from ling.kernel.activity_focus import conversation_surface


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def route_stamp(target: Window) -> str:
    return _digest(f"{target_fingerprint(target)}:{target.platform_account_ref or ''}")


def _public_url(item: KnowledgeItem | None) -> str | None:
    if (not item or item.owner_subject_id or item.visibility != "public" or item.source_kind != "verified_source"
            or (item.valid_until and item.valid_until <= utcnow()) or not item.source_url):
        return None
    url = item.source_url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in {"http", "https"} or not host or "." not in host or parts.username is not None
                or parts.password is not None or parts.port not in (None, 80, 443) or parts.query or parts.fragment
                or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url)
                or host.endswith((".localhost", ".local", ".internal", ".home.arpa"))):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if host.split(".")[-1].isdigit():
                return None
    except ValueError:
        return None
    return url


async def public_source_for(session, *, message: Message, url: str):
    if url not in CHAT_HTTP_URL.findall(message.text or ""):
        return None
    rows = await session.scalars(select(KnowledgeItem).where(
        KnowledgeItem.source_url == url, KnowledgeItem.visibility == "public",
        KnowledgeItem.source_kind == "verified_source", KnowledgeItem.owner_subject_id.is_(None),
    ).order_by(KnowledgeItem.observed_at.desc()))
    return next((row.id for row in rows if _public_url(row) == url), None)


async def observed_url(session, *, actor: str, source_ref: str, target: Window) -> str | None:
    parts = source_ref.split(":")
    if len(parts) != 3 or parts[0] not in {"share_msg", "share_act"}:
        return None
    kind, source_id, kid = parts
    item = await session.get(KnowledgeItem, kid, populate_existing=True)
    url = _public_url(item)
    if not url or target.actor_id != actor or target.archived or not conversation_surface(target):
        return None
    if kind == "share_msg":
        source = await session.get(Message, source_id, populate_existing=True)
        if (not source or source.state != "completed" or source.role not in {"actor", "user"}
                or source.retracted_at or source.recalled_at or source.memory_hidden_at):
            return None
        window = await session.get(Window, source.window_id, populate_existing=True)
        if (not window or window.actor_id != actor or window.archived or not conversation_surface(window)
                or url not in CHAT_HTTP_URL.findall(source.text or "")):
            return None
    else:
        activity = await session.get(ActivityRow, source_id, populate_existing=True)
        if not activity or activity.actor_id != actor or not activity.intent_id:
            return None
        origin = await session.get(IntentRow, activity.intent_id)
        if not origin or origin.window_id != target.id or origin.subject_id != target.subject_id:
            return None
        from ling.domains.intent.self_source import source_visibility

        if origin.source_kind == "self" and not await source_visibility(
            session, actor=actor, ref=origin.source_ref or "", window_id=target.id,
            subject_id=target.subject_id, kind="act",
        ):
            return None
        observation = activity.checkpoint.get("observation") or {}
        if observation.get("tool") != "search" or not any(x.get("id") == kid for x in observation.get("items", [])):
            return None
    return url


async def choose(session, *, actor: str, target: Window, ref: str, key: str, may_send: bool, origin: str):
    dedupe = f"im-share:{_digest(f'{actor}:{target.id}:{key}')}"
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": dedupe})
    url = await observed_url(session, actor=actor, source_ref=ref, target=target) if may_send else None
    prior = await session.scalar(select(IntentRow).where(IntentRow.dedupe_key == dedupe))
    if prior:
        if prior.source_ref != ref:
            raise ValueError("这次分享已经绑定其他来源")
        return ("queued" if prior.kind == "reach_out" else "draft"), prior.id
    result = await IntentService(session, actor_id=actor).propose(
        source_kind="event", source_ref=ref, kind="reach_out" if url else "note",
        goal="分享已选的公开链接" if url else "保留未发出的分享草稿",
        rationale=route_stamp(target) + ":" + _digest(url or ""),
        subject_id=target.subject_id if url else None, window_id=target.id if url else None,
        origin=origin, visibility=target.visibility if url else "actor_private", dedupe_key=dedupe,
    )
    assert result is not None
    return ("queued" if url else "draft"), result.intent_id


async def share_text(session, *, actor: str, item) -> str | None:
    target = await session.get(Window, item.window_id, populate_existing=True) if item.window_id else None
    if not target or target.subject_id != item.subject_id or target.actor_id != actor:
        return None
    url = await observed_url(session, actor=actor, source_ref=item.source_ref or "", target=target)
    return url if url and item.rationale == route_stamp(target) + ":" + _digest(url) else None

async def select_owner_share(session, *, actor: str, subject: str, request_key: str, target: Window,
                             source_id: str, choice: tuple):
    from ling.infra.security import new_id

    key = _digest(json.dumps([actor, subject, request_key]))
    fingerprint = _digest(json.dumps([source_id, target.id, route_stamp(target), choice]))
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
    selection = await session.scalar(select(IdempotencyKey).where(
        IdempotencyKey.scope == "owner_im_share", IdempotencyKey.key == key,
    ))
    if selection is None:
        selection = IdempotencyKey(id=new_id("idem"), scope="owner_im_share", key=key, result_ref=fingerprint)
        session.add(selection)
        await session.flush()
    parts = (selection.result_ref or "").split("|")
    if parts[0] != fingerprint:
        raise ValueError("这次分享已经绑定其他来源或目标")
    result = None
    if len(parts) == 3:
        result = {"state": parts[1]}
        if parts[2]:
            result["intent_id" if parts[1] in {"draft", "queued"} else "message_id"] = parts[2]
    return selection, result
