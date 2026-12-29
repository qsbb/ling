"""Validate late contact receipts against the immutable route and confirmed prefix."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.chunking import plan_parts
from ling.capabilities.delivery import PART_SCOPE
from ling.domains.delivery_keys import digest, target_fingerprint
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Operation,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Window,
)
from ling.ports.channel import delivery_text_digest


async def confirmed_parts(
    db: AsyncSession, row: ProactiveOpportunity, binding: ProactiveDraftBinding, last: Operation,
) -> tuple[list[str], int] | None:
    """Only contiguous, platform-confirmed operations on the original part keys count."""
    meta, body = binding.snapshot or {}, row.draft_text
    limit = last.payload.get("private_part_max_chars")
    budget = last.payload.get("private_max_parts")
    if budget is not None and (type(budget) is not int or budget < 1):
        return None
    if limit is not None and (type(limit) is not int or limit <= 0):
        return None
    if not body or not meta.get("turn_id") or not binding.target_window_id:
        return None
    plan = "plan_" + meta["turn_id"]
    parts = plan_parts(body, is_group=False, max_part_chars=limit, max_private_parts=budget)
    if not parts or len(parts) != meta.get("parts_total"):
        return None
    keys = [f"{plan}:{index}" for index in range(1, len(parts) + 1)]
    proofs = (await db.execute(select(IdempotencyKey.key, Operation).join(
        Operation, IdempotencyKey.result_ref == Operation.id,
    ).where(
        IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key.in_(keys), Operation.kind == "delivery",
        Operation.actor_id == row.actor_id, Operation.subject_id == row.subject_id,
        Operation.state == "succeeded",
        select(DeliveryReceiptRow.id).where(
            DeliveryReceiptRow.operation_id == Operation.id,
            DeliveryReceiptRow.state.in_(("sent", "delivered")),
            DeliveryReceiptRow.channel == last.payload.get("channel"),
        ).correlate(Operation).exists(),
    ))).all()
    delivered = {key: op for key, op in proofs}
    prefix = []
    for ordinal, key in enumerate(keys, 1):
        saved = delivered.get(key)
        if saved is None:
            break
        data = saved.payload
        if (data.get("contact_turn") != meta["turn_id"] or data.get("contact_attempt") != meta["turn_attempt"]
                or data.get("source") != "proactive" or data.get("opportunity_id") != row.id
                or data.get("target_window_id") != binding.target_window_id
                or data.get("account_digest") != meta["account_digest"] or data.get("is_group") is not False
                or data.get("reply_plan") != plan or data.get("parts_total") != len(parts)
                or data.get("part_ordinal") != ordinal or data.get("contact_body") != digest(body)
                or data.get("window_ref") != last.payload.get("window_ref")
                or data.get("channel") != last.payload.get("channel")
                or data.get("text_digest") != delivery_text_digest(parts[ordinal - 1])):
            return None
        prefix.append(parts[ordinal - 1])
    return prefix, len(parts)


async def projection_target(
    session: AsyncSession, row: ProactiveOpportunity, binding: ProactiveDraftBinding, operation: Operation,
) -> Window | None:
    """A platform receipt survives a reassignment. The words cannot cross that boundary."""
    from ling.kernel.pending_reply import needs_recheck, projections_current

    meta = binding.snapshot or {}
    if not row.target_window_id or row.target_window_id != binding.target_window_id:
        return None
    window = await session.get(Window, row.target_window_id, populate_existing=True, with_for_update=True)
    if (not window or window.archived or window.visibility != "subject_private"
            or window.actor_id != row.actor_id or window.subject_id != row.subject_id
            or window.platform_reference != operation.payload.get("window_ref")
            or window.channel != operation.payload.get("channel")
            or target_fingerprint(window) != meta.get("target_fingerprint")
            or digest(window.platform_account_ref) != meta.get("account_digest")
            or needs_recheck(meta.get("turn_sources", [])) and not await projections_current(
                session, sources=meta.get("turn_sources", []), subject_id=row.subject_id, window_id=window.id,
            )):
        return None
    return window
