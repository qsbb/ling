"""Persistence lookup for platform message IDs and recall markers."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import IdempotencyKey, Message

PLATFORM_MESSAGE_ID_SCOPE = "platform_msgid"


async def platform_message_retracted(
    session: AsyncSession, *, window_id: str, platform_id: str, recall_key: str, recall_scopes: list[str],
) -> bool:
    # A recall event also exists when the original event had no text message.
    if await session.scalar(select(IdempotencyKey.id).where(
        IdempotencyKey.scope.in_(recall_scopes),
        IdempotencyKey.key == recall_key,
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
