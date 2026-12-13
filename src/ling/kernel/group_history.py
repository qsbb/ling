"""Verify the current group's readable original messages before using their derivatives."""

import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.models import IdempotencyKey, Message, Window
from ling.ports.channel import GroupHistoryAccess, GroupHistoryProvider
from ling.ports.config import MemoryPolicy

logger = logging.getLogger(__name__)


async def verified_history(
    session: AsyncSession, *, window: Window, window_ref: str, connector: object, policy: MemoryPolicy,
) -> GroupHistoryAccess | None:
    if (
        window.visibility != "group_scope"
        or policy.shared_events != "enabled"
        or not isinstance(connector, GroupHistoryProvider)
    ):
        return None
    try:
        async with asyncio.timeout(0.5):
            platform_ids = await connector.whole_group_history(window_ref)
        if not platform_ids or len(platform_ids) > 2000:
            return None
        async with session.begin_nested():
            source_ids = await session.scalars(
                select(Message.id).join(IdempotencyKey, IdempotencyKey.key == Message.id).where(
                    Message.window_id == window.id, IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
                    IdempotencyKey.result_ref.in_(platform_ids),
                )
            )
            return GroupHistoryAccess(window.id, frozenset(source_ids))
    except Exception as exc:  # noqa: BLE001 - unavailable proof suppresses shared recall
        logger.info("群历史可见性核验未完成 error=%s", type(exc).__name__)
        return None
