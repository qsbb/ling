"""Verify the current group's readable original messages before using their derivatives."""

import asyncio
import logging
from collections import defaultdict

from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.domains.conversation.service import PLATFORM_MESSAGE_ID_SCOPE, platform_message_origin_key
from ling.domains.group_origins import approved_origins
from ling.infra.group_identity import current_group, interval, same_route
from ling.infra.models import GroupIdentity, GroupSource, IdempotencyKey, Message, Window
from ling.infra.platform_messages import PLATFORM_MESSAGE_ORIGIN_SCOPE
from ling.ports.channel import (
    GroupHistoryAccess,
    GroupHistoryAssertion,
    GroupHistoryOrigin,
    GroupHistoryProvider,
)
from ling.ports.config import MemoryPolicy

logger = logging.getLogger(__name__)


async def _cross_sources(
    session: AsyncSession, window: Window, origins: frozenset[GroupHistoryOrigin],
) -> frozenset[str]:
    group = await current_group(session, window.id)
    if not group or not window.trusted_instance_key:
        return frozenset()
    keys = {(item.instance, item.account, item.message_id) for item in origins
            if item.group == group.external_id and all(
                isinstance(v, str) and 0 < len(v) <= 128 and v.strip() == v
                for v in (item.instance, item.account, item.message_id)
            )}
    if not keys:
        return frozenset()
    origin = aliased(IdempotencyKey)
    # Count *all* mappings first, including unavailable originals. A recalled
    # or excluded duplicate must not turn an ambiguous ID into a unique one.
    rows = await session.execute(
        select(Window, Message.id, IdempotencyKey.result_ref, origin.result_ref, GroupSource.excluded)
        .select_from(GroupSource).join(GroupIdentity, GroupIdentity.id == GroupSource.group_id)
        .join(Window, Window.id == GroupSource.window_id).join(Message, interval())
        .join(IdempotencyKey, and_(IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE, IdempotencyKey.key == Message.id))
        .outerjoin(origin, and_(origin.scope == PLATFORM_MESSAGE_ORIGIN_SCOPE, origin.key == Message.id))
        .where(same_route(), GroupSource.group_id == group.id, GroupSource.evidence == "native",
               tuple_(GroupSource.instance, GroupSource.receiver, IdempotencyKey.result_ref).in_(keys))
    )
    candidates: dict[tuple[str | None, str | None, str | None], list[str | None]] = defaultdict(list)
    for source, mid, native, stamp, excluded in rows:
        key = source.trusted_instance_key
        valid = key and not excluded and (stamp is None or stamp == platform_message_origin_key(
            key, source.platform_reference, source.platform_account_ref,
        ))
        candidates[(source.origin_instance_id, source.platform_account_ref, native)].append(mid if valid else None)
    unique = {mapped[0] for mapped in candidates.values() if len(mapped) == 1 and mapped[0]}
    approved = await approved_origins(session, window.id, unique)
    return frozenset(mid for chosen in approved.values() for mid in chosen)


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
            proof = await connector.whole_group_history(window_ref)
        ids = proof.local if isinstance(proof, GroupHistoryAssertion) else proof
        originals = proof.originals if isinstance(proof, GroupHistoryAssertion) else frozenset()
        if not matches():
            return skip("mismatch")
        if (not isinstance(ids, frozenset) or not isinstance(originals, frozenset) or len(ids) + len(originals) > 2000
                or not all(isinstance(origin, GroupHistoryOrigin) for origin in originals)
                or not all(isinstance(mid, str) and 0 < len(mid) <= 128 for mid in ids)):
            return skip("unavailable")
        if not ids and not originals:
            return skip("no_sources")
        async with session.begin_nested():
            additional = await _cross_sources(session, window, originals) if originals else frozenset()
            excluded = select(GroupSource.id).where(
                interval(), GroupSource.excluded.is_(True),
            ).correlate(Message).exists()
            # A reused platform identifier must not authorize two different originals.
            rows = await session.execute(
                select(func.min(Message.id), func.bool_and(
                    ~excluded & Message.retracted_at.is_(None) & Message.recalled_at.is_(None)
                    & Message.memory_hidden_at.is_(None) & Message.recovery_record_only.is_(False)
                    & (Message.state == "completed") & Message.role.in_(("user", "actor"))
                )).join(IdempotencyKey, IdempotencyKey.key == Message.id).where(
                    Message.window_id == window.id, IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
                    IdempotencyKey.result_ref.in_(ids),
                ).group_by(IdempotencyKey.result_ref).having(func.count() == 1)
            )
            source_ids = additional | frozenset(mid for mid, valid in rows if valid)
            return GroupHistoryAccess(window.id, source_ids, provider=connector) if source_ids else skip("no_sources")
    except Exception as exc:  # noqa: BLE001 - unavailable proof suppresses shared recall
        logger.info("群历史可见性核验未完成 error=%s", type(exc).__name__)
        return skip("unavailable")
