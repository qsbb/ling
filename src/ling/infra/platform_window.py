"""Resolve native chat windows without rebinding their persisted delivery routes."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import (
    ConnectorInstance,
    IdempotencyKey,
    MemoryRow,
    Message,
    MessageAttachment,
    PrivateContinuity,
    Window,
    utcnow,
)
from ling.infra.security import new_id


async def begin_private_scope(db: AsyncSession, subject: str) -> None:
    await db.execute(insert(PrivateContinuity).values(
        subject_id=subject, original={}, choices={}, revision=0, updated_at=utcnow(),
    ).on_conflict_do_nothing(index_elements=[PrivateContinuity.subject_id]))


def split_window_ref(ref: str) -> tuple[str, str, str] | None:
    """拆 ``<instance>:<kind>:<target>``；不是这个形态就返回 ``None``。"""
    head, sep, target = (ref or "").rpartition(":")
    if not sep or not target:
        return None
    instance, sep2, kind = head.rpartition(":")
    if not sep2 or not instance or kind not in {"group", "private"}:
        return None
    return instance, kind, target


def platform_window_identity(actor_id: str, channel: str, account: str, reference: str) -> str | None:
    parts = split_window_ref(reference)
    if not parts or not account or len(account) > 128:
        return None
    # 'onebot' uses QQ numbers; 'qqbot' uses app-scoped open IDs.
    return hashlib.sha256(json.dumps([actor_id, channel, account, *parts[1:]],
                                    separators=(",", ":")).encode()).hexdigest()


def contact_window_identity(
    actor: str, channel: str, reference: str, receiver: str, instance: str, subject: str,
) -> str:
    """普通私聊只复用同一路径和独立联系人，不接管已验证窗口或历史档案。"""
    key = ["contact", actor, channel, reference, receiver, instance, subject]
    return hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


async def conflicting_onebot_receiver(
    db: AsyncSession, *, actor: str, instance: str, namespace: str, account: str,
) -> bool:
    """Reject a conflicting report without promoting a reported ID to a configured one."""
    from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE

    observed = select(IdempotencyKey.id).join(Message, Message.id == IdempotencyKey.key).join(
        Window, Window.id == Message.window_id,
    ).where(
        Window.actor_id == actor, Window.channel == "onebot",
        ((Window.origin_scope == "onebot") & (Window.origin_instance_id == instance))
        | (Window.origin_instance_id.is_(None) & Window.title.startswith(namespace + ":", autoescape=True)),
        IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE,
        func.split_part(IdempotencyKey.result_ref, ":", 1) != account,
    )
    return await db.scalar(observed.limit(1)) is not None


async def historical_receiver(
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


def _route_identity(identity: str, origin: tuple[str, str]) -> str:
    return hashlib.sha256(f"{identity}:{origin[0]}:{origin[1]}".encode()).hexdigest()


async def resolve_platform_window(
    db: AsyncSession, *, actor_id: str, persona_id: str, subject_id: str,
    channel: str, reference: str, account: str, instance_key: tuple[str, str] | None,
    independent_contact: bool = False,
) -> tuple[Window, bool]:
    """Group confirmed account history; keep a durable route for every independently bound sender."""
    identity = platform_window_identity(actor_id, channel, account, reference)
    parts = split_window_ref(reference)
    if identity is None or parts is None:
        raise ValueError("平台会话缺少账号或对端")
    _, kind, target = parts
    visibility = "group_scope" if kind == "group" else "subject_private"
    if independent_contact:
        if kind != "private" or instance_key is None:
            raise ValueError("普通私聊需要明确接收来源")
        identity = contact_window_identity(actor_id, channel, reference, account, instance_key[1], subject_id)
    if channel == "onebot" and kind == "private" and instance_key is not None:
        await begin_private_scope(db, subject_id)
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                     {"key": f"ling-platform-window:{identity}"})
    preferred = await db.scalar(select(Window).where(Window.platform_identity == identity))
    archived_elsewhere = (preferred is not None and preferred.origin_status == "unknown"
                          and (preferred.connector_window_ref != reference or preferred.subject_id != subject_id))
    archive_key = hashlib.sha256(json.dumps(["archive", identity, subject_id, reference]).encode()).hexdigest()
    created = False

    def new_window() -> Window:
        return Window(
            id=new_id("win"), actor_id=actor_id, persona_id=persona_id, subject_id=subject_id,
            title=reference[:128], channel=channel, visibility=visibility,
            connector_window_ref=reference, origin_status="unknown",
        )

    if independent_contact:
        if preferred is not None:
            if (preferred.subject_id != subject_id or preferred.trusted_instance_key != instance_key
                    or preferred.platform_reference != reference or preferred.platform_account_ref != account):
                raise ValueError("普通私聊归属已变化")
            return preferred, False
        contact = new_window()
        contact.platform_identity, contact.platform_account_ref = identity, account
        assert instance_key is not None
        contact.origin_scope, contact.origin_instance_id = instance_key
        contact.origin_status = "known"
        db.add(contact)
        await db.flush()
        return contact, True

    async def first_verified_window(key: str) -> tuple[Window, bool]:
        suffix = f":{kind}:{target}"
        prior = list(await db.scalars(select(Window).where(
            Window.actor_id == actor_id, Window.channel == channel, Window.visibility == visibility,
            Window.subject_id == subject_id, Window.platform_identity.is_(None), Window.historical_parent_id.is_(None),
            func.right(func.coalesce(Window.connector_window_ref, Window.title), len(suffix)) == suffix,
        ).order_by(Window.archived, Window.created_at, Window.id)))
        pinned = [row for row in prior if row.origin_manually_bound and not row.archived
                  and row.origin_status == "unknown" and (row.connector_window_ref or row.title) == reference]
        matching = []
        for window in prior:
            origin = (window.origin_scope, window.origin_instance_id)
            if window.origin_manually_bound and instance_key != origin:
                continue
            if window.origin_status == "known":
                # An archive cannot choose between independent bound sources just
                # because both use the same QQ account. Only its own namespace fits.
                if instance_key is None and (window.connector_window_ref or window.title) != reference:
                    continue
                if instance_key is not None and instance_key != origin:
                    continue
            if await historical_receiver(db, window, account=account, target=target):
                matching.append(window)
        primary = next((row for row in matching if not row.archived), None)
        if not primary and instance_key is not None and len(pinned) == 1:
            # Explicit legacy policy applies to this window only. Never attach
            # account provenance or quietly choose one of several unknown rows.
            return pinned[0], False
        if primary is None:
            primary = await db.scalar(select(Window).where(Window.platform_identity == archive_key))
        created = primary is None
        if primary is None:
            primary = new_window()
            db.add(primary)
        primary.platform_identity = key
        primary.platform_account_ref = account
        await db.flush()
        for old in matching:
            if (old.id != primary.id and (old.origin_status != "known"
                    or (old.origin_scope, old.origin_instance_id) ==
                    (primary.origin_scope, primary.origin_instance_id))):
                old.historical_parent_id = primary.id
        return primary, created

    if preferred is None:
        preferred, created = await first_verified_window(identity)
        if preferred.platform_identity is None:
            return preferred, False
    if instance_key is None:
        # A reviewed archive may identify the namespace, not establish or rebind a route.
        if (preferred.connector_window_ref != reference or preferred.subject_id != subject_id):
            candidates = await db.scalars(select(Window).where(
                Window.actor_id == actor_id, Window.channel == channel, Window.subject_id == subject_id,
                Window.visibility == visibility, Window.historical_parent_id.is_(None),
                Window.archived.is_(False), Window.connector_window_ref == reference,
            ))
            proven = []
            archive = None
            for row in candidates:
                if row.platform_identity == archive_key:
                    archive = row
                elif (row.platform_account_ref == account or (row.platform_account_ref is None
                        and await historical_receiver(db, row, account=account, target=target))):
                    proven.append(row)
            if len(proven) == 1:
                preferred = proven[0]
            else:
                # Without a unique origin, leave this reviewed archive readable on
                # its own, not attached to a different connector's active route.
                if archive is None:
                    archive = new_window()
                    archive.platform_identity = archive_key
                    archive.platform_account_ref = account
                    db.add(archive)
                    created = True
                preferred = archive
    elif (archived_elsewhere or (preferred.origin_status == "known"
            and (preferred.origin_scope, preferred.origin_instance_id) != instance_key)):
        # A second persistent instance is not a new socket for the first.
        # ASR, receipts, policy and pending workers must keep the route they were given.
        route_id = _route_identity(identity, instance_key)
        route = await db.scalar(select(Window).where(Window.platform_identity == route_id))
        if route is None:
            route, created = await first_verified_window(route_id)
            if route.platform_identity is None:
                return route, False
        old_origin = (str(preferred.origin_scope), str(preferred.origin_instance_id))
        old_slot = None if archived_elsewhere else await db.get(ConnectorInstance, old_origin)
        if (not preferred.origin_manually_bound and old_slot is not None
                and (not old_slot.enabled or old_slot.deleted_at is not None)
                and preferred.subject_id == route.subject_id):
            # Explicit replacement: keep old message/worker origins immutable but
            # make the new route the account's current visible window.
            preferred.platform_identity = _route_identity(identity, old_origin)
            await db.flush()
            route.platform_identity = identity
            route.historical_parent_id = None
            await db.flush()
            previous = await db.scalars(select(Window).where(Window.historical_parent_id == preferred.id))
            for retired in previous:
                retired.historical_parent_id = route.id
            preferred.historical_parent_id = route.id
        else:
            route.historical_parent_id = None
        preferred = route
    if instance_key is not None:
        # A proven live source can now associate an earlier source-scoped archive.
        archive = await db.scalar(select(Window).where(Window.platform_identity == archive_key))
        if archive is not None and archive.id != preferred.id:
            archive.historical_parent_id = preferred.id
        preferred.connector_window_ref = reference
        preferred.origin_scope, preferred.origin_instance_id = instance_key
        preferred.origin_status = "known"
    await db.flush()
    if kind == "group":
        from ling.infra.group_identity import attach

        await attach(db, preferred, native=preferred.origin_status == "known")
    return preferred, created
