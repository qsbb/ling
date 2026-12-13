"""Persistence lookup for platform message IDs and recall markers."""

import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import IdempotencyKey, Message, Window

PLATFORM_MESSAGE_ID_SCOPE = "platform_msgid"
ONEBOT_VIEW_SOURCE_SCOPE = "onebot_view_source"
ONEBOT_ANONYMOUS_SENDER = "-"
# Older OneBot implementations used this number as the group-anonymous placeholder.
ONEBOT_ANONYMOUS_SENDER_IDS = frozenset({ONEBOT_ANONYMOUS_SENDER, "80000000"})


def notification_key(legacy: str, receiver: str | None, window_ref: str) -> str:
    """Scope trusted deliveries by receiver, including an explicitly unbound receiver."""
    if receiver is None:
        return legacy
    return hashlib.sha256(f"{receiver}\0{window_ref}\0{legacy}".encode()).hexdigest()


def recall_keys(legacy: str, receiver: str, window_ref: str) -> tuple[str, str]:
    """Readers must also honor withdrawals from older releases."""
    return notification_key(legacy, receiver, window_ref), legacy


async def platform_message_retracted(
    session: AsyncSession, *, window_id: str, platform_id: str, recall_key: str, recall_scopes: list[str],
    receiver: str | None = None,
) -> bool:
    # A recall event also exists when the original event had no text message.
    window = await session.get(Window, window_id)
    keys = {recall_key}
    if window:
        keys.add(notification_key(recall_key, window.platform_account_ref or "", window.platform_reference))
        if not window.platform_account_ref and receiver:
            keys.add(notification_key(recall_key, receiver, window.platform_reference))
    if await session.scalar(select(IdempotencyKey.id).where(
        IdempotencyKey.scope.in_(recall_scopes),
        IdempotencyKey.key.in_(keys),
    ).limit(1)) is not None:
        return True
    return await session.scalar(
        select(Message.id)
        .join(IdempotencyKey, IdempotencyKey.key == Message.id)
        .where(
            Message.window_id == window_id, Message.role == "user",
            Message.retracted_at.is_not(None),
            IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
            IdempotencyKey.result_ref == platform_id,
        ).limit(1)
    ) is not None
