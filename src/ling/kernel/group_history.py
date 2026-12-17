"""Verify the current group's readable original messages before using their derivatives."""

import asyncio
import logging

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE
from ling.infra.models import IdempotencyKey, Message, Window
from ling.ports.channel import GroupHistoryAccess, GroupHistoryProvider
from ling.ports.config import MemoryPolicy

logger = logging.getLogger(__name__)


async def verified_history(
    session: AsyncSession, *, window: Window, window_ref: str, connector: object, policy: MemoryPolicy,
) -> GroupHistoryAccess | None:
    if window.visibility != "group_scope":
        return None

    def skip(reason: str) -> GroupHistoryAccess:
        return GroupHistoryAccess(window.id, frozenset(), reason)

    if policy.shared_events != "enabled" or not policy.max_injected_memories:
        return skip("disabled")
    if not isinstance(connector, GroupHistoryProvider):
        return skip("unavailable")

    def matches() -> bool:
        if window.archived or window.platform_reference != window_ref:
            return False
        channel = getattr(connector, "connector_id", None)
        instance = getattr(connector, "_ling_instance_key", None)
        return (
            channel == window.channel and bool(window.platform_account_ref)
            and window.platform_account_ref == getattr(connector, "configured_account_id", None)
            and window_ref.startswith(f"{getattr(connector, 'instance_id', '')}:group:")
            and (not window.trusted_instance_key or instance == window.trusted_instance_key)
            and getattr(connector, "_ling_runtime_active", True) is not False
        )

    try:
        if not matches():
            return skip("mismatch")
        async with asyncio.timeout(0.5):
            ids = await connector.whole_group_history(window_ref)
        if not matches():
            return skip("mismatch")
        if (not isinstance(ids, frozenset) or len(ids) > 2000
                or not all(isinstance(mid, str) and 0 < len(mid) <= 128 for mid in ids)):
            return skip("unavailable")
        if not ids:
            return skip("no_sources")
        async with session.begin_nested():
            # A reused platform identifier must not authorize two different originals.
            rows = await session.execute(
                select(func.min(Message.id), func.bool_and(
                    Message.retracted_at.is_(None) & Message.recalled_at.is_(None)
                    & Message.memory_hidden_at.is_(None) & Message.recovery_record_only.is_(False)
                    & (Message.state == "completed") & Message.role.in_(("user", "actor"))
                )).join(IdempotencyKey, IdempotencyKey.key == Message.id).where(
                    Message.window_id == window.id, IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
                    IdempotencyKey.result_ref.in_(ids),
                ).group_by(IdempotencyKey.result_ref).having(func.count() == 1)
            )
            source_ids = frozenset(mid for mid, valid in rows if valid)
            return GroupHistoryAccess(window.id, source_ids, provider=connector) if source_ids else skip("no_sources")
    except Exception as exc:  # noqa: BLE001 - unavailable proof suppresses shared recall
        logger.info("群历史可见性核验未完成 error=%s", type(exc).__name__)
        return skip("unavailable")
