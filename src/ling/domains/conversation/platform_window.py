"""One account and one native target share one window, independent of transport."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.service import split_window_ref
from ling.infra.models import IdempotencyKey, MemoryRow, Message, MessageAttachment, Window
from ling.infra.security import new_id


def platform_window_identity(actor_id: str, channel: str, account: str, reference: str) -> str | None:
    parts = split_window_ref(reference)
    if not parts or not account or len(account) > 128:
        return None
    # 'onebot' uses QQ numbers; 'qqbot' uses app-scoped open IDs.
    return hashlib.sha256(json.dumps([actor_id, channel, account, *parts[1:]],
                                    separators=(",", ":")).encode()).hexdigest()


async def _historical_receiver(
    db: AsyncSession, window: Window, *, account: str, target: str,
) -> bool:
    # The former window title or a current listener is not historical evidence.
    # Only messages with recorded provenance may establish a window's account.
    if window.channel != "onebot":
        return False
    people = select(Message.id).where(Message.window_id == window.id, Message.role == "user")
    view = IdempotencyKey
    observations = select(view.key).where(
        view.scope == "onebot_view_source", view.key == Message.id,
        func.split_part(view.result_ref, ":", 1) == account,
    ).exists()
    attached = select(MessageAttachment.id).where(
        MessageAttachment.message_id == Message.id, MessageAttachment.window_id == window.id,
        MessageAttachment.actor_id == window.actor_id,
        MessageAttachment.platform_ref["receiver"].as_string() == account,
    ).exists()
    opposite_attachment = select(MessageAttachment.id).where(
        MessageAttachment.window_id == window.id,
        MessageAttachment.actor_id == window.actor_id,
        MessageAttachment.platform_ref["receiver"].as_string().is_not(None),
        MessageAttachment.platform_ref["receiver"].as_string() != account,
    ).exists()
    opposite_observation = select(view.key).join(Message, Message.id == view.key).where(
        Message.window_id == window.id, view.scope == "onebot_view_source",
        func.split_part(view.result_ref, ":", 1) != account,
    ).exists()
    if await db.scalar(select(opposite_attachment | opposite_observation)):
        return False
    if await db.scalar(people.limit(1)) is not None:
        if await db.scalar(people.where(~observations, ~attached).limit(1)) is not None:
            return False
        # An old imported collection with another receiver still vetoes grouping.
        imports = select(MemoryRow.id).where(MemoryRow.source_window_id == window.id)
        mismatch = imports.where(
            func.coalesce(MemoryRow.import_source["bot_qq"].as_string(), "") != account,
            MemoryRow.import_source.is_not(None),
        )
        return await db.scalar(mismatch.limit(1)) is None
    if await db.scalar(select(Message.id).where(Message.window_id == window.id).limit(1)) is not None:
        return False
    imports = select(MemoryRow.id).where(MemoryRow.source_window_id == window.id)
    return (
        await db.scalar(imports.limit(1)) is not None
        and await db.scalar(imports.where(
            (func.coalesce(MemoryRow.import_source["bot_qq"].as_string(), "") != account)
            | (func.coalesce(MemoryRow.import_source["group_id"].as_string(), "") != target),
        ).limit(1)) is None
    )


async def resolve_platform_window(
    db: AsyncSession, *, actor_id: str, persona_id: str, subject_id: str,
    channel: str, reference: str, account: str, instance_key: tuple[str, str] | None,
) -> tuple[Window, bool]:
    """Serialize verified inbound and explicitly confirmed imports on the same key."""
    identity = platform_window_identity(actor_id, channel, account, reference)
    parts = split_window_ref(reference)
    if identity is None or parts is None:
        raise ValueError("平台会话缺少账号或对端")
    _, kind, target = parts
    visibility = "group_scope" if kind == "group" else "subject_private"
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"ling-platform-window:{identity}"})
    preferred = await db.scalar(select(Window).where(Window.platform_identity == identity))
    created = False
    if preferred is None:
        suffix = f":{kind}:{target}"
        prior = list(await db.scalars(select(Window).where(
            Window.actor_id == actor_id, Window.channel == channel, Window.visibility == visibility,
            Window.subject_id == subject_id, Window.platform_identity.is_(None), Window.historical_parent_id.is_(None),
            func.right(func.coalesce(Window.connector_window_ref, Window.title), len(suffix)) == suffix,
        ).order_by(Window.archived, Window.created_at, Window.id)))
        matching = []
        for window in prior:
            if await _historical_receiver(db, window, account=account, target=target):
                matching.append(window)
        if preferred is None:
            # Adopting an old ID preserves its settings and bookmarks without
            # copying anything. Rows that cannot be verified stay where they are.
            preferred = next((row for row in matching if not row.archived), None)
            if preferred is None:
                preferred = Window(
                    id=new_id("win"), actor_id=actor_id, persona_id=persona_id,
                    subject_id=subject_id, title=reference[:128], channel=channel,
                    visibility=visibility, connector_window_ref=reference, origin_status="unknown",
                )
                db.add(preferred)
                created = True
        preferred.platform_identity = identity
        preferred.platform_account_ref = account
        if created:
            await db.flush()
        for old in matching:
            if old.id != preferred.id:
                old.historical_parent_id = preferred.id
    if instance_key is not None:
        # Real ingress can refresh the route. An imported archive never can.
        preferred.connector_window_ref = reference
        preferred.origin_scope, preferred.origin_instance_id = instance_key
        preferred.origin_status = "known"
    await db.flush()
    return preferred, created
