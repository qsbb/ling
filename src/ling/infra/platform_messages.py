"""Persistence lookup for platform message IDs and recall markers."""

import hashlib

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.infra.models import IdempotencyKey, Message, Window

FOCUSED_OBSERVE_ONLY = "qq_focused_participation_passive"
FOCUSED_ACCOUNT_KEY = "qq_focused_group_sender"
PLATFORM_MESSAGE_ID_SCOPE = "platform_msgid"
PLATFORM_MESSAGE_ORIGIN_SCOPE = "platform_message_origin"
ONEBOT_VIEW_SOURCE_SCOPE = "onebot_view_source"
QUOTED_FILE_BACKFILL = "quoted_file_backfill"
ONEBOT_ANONYMOUS_SENDER = "-"
# Older OneBot implementations used this number as the group-anonymous placeholder.
ONEBOT_ANONYMOUS_SENDER_IDS = frozenset({ONEBOT_ANONYMOUS_SENDER, "80000000"})


def group_input_after(sequence: int) -> ColumnElement[bool]:
    """A recovered quote gets a new sequence, but is still part of the original input."""
    return ((Message.sequence > sequence) & Message.recovery_record_only.is_(False)
            & Message.handled_reason.is_distinct_from(QUOTED_FILE_BACKFILL))


def notification_key(legacy: str, receiver: str | None, window_ref: str) -> str:
    """Scope trusted deliveries by receiver, including an explicitly unbound receiver."""
    if receiver is None:
        return legacy
    return hashlib.sha256(f"{receiver}\0{window_ref}\0{legacy}".encode()).hexdigest()


def recall_keys(legacy: str, receiver: str, window_ref: str) -> tuple[str, str]:
    """Readers must also honor withdrawals from older releases."""
    return notification_key(legacy, receiver, window_ref), legacy


def media_event_key(event_id: str, origin: str | None) -> str:
    if origin is None:
        return event_id
    return "legacy_" + hashlib.sha256((origin + event_id).encode()).hexdigest()


async def has_recall_marker(session: AsyncSession, *, scopes: list[str], keys: set[str]) -> bool:
    return await session.scalar(select(IdempotencyKey.id).where(
        IdempotencyKey.scope.in_(scopes),
        IdempotencyKey.key.in_(keys),
    ).limit(1)) is not None


async def platform_message_retracted(
    session: AsyncSession, *, window_id: str, platform_id: str, recall_key: str, recall_scopes: list[str],
    receiver: str | None = None, message_origin: str | None = None,
) -> bool:
    # A recall event also exists when the original event had no text message.
    window = await session.get(Window, window_id)
    keys = {recall_key}
    if window:
        keys.add(notification_key(recall_key, window.platform_account_ref or "", window.platform_reference))
        if not window.platform_account_ref and receiver:
            keys.add(notification_key(recall_key, receiver, window.platform_reference))
    if await has_recall_marker(session, scopes=recall_scopes, keys=keys):
        return True
    query = (
        select(Message.id)
        .join(IdempotencyKey, IdempotencyKey.key == Message.id)
        .where(
            Message.window_id == window_id, Message.role == "user",
            Message.retracted_at.is_not(None),
            IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
            IdempotencyKey.result_ref == platform_id,
        )
    )
    if message_origin:
        # A row proven to belong to another receiver cannot withdraw this audio.
        # Rows predating origin stamps still block an ambiguous read.
        stamp = aliased(IdempotencyKey)
        query = query.where(~select(stamp.id).where(
            stamp.scope == PLATFORM_MESSAGE_ORIGIN_SCOPE, stamp.key == Message.id,
            stamp.result_ref != message_origin,
        ).exists())
    return await session.scalar(query.limit(1)) is not None
