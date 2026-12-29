"""Reconstruct only contiguous, confirmed private text. Reconciliation never sends."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.chunking import plan_parts
from ling.capabilities.delivery import PART_SCOPE
from ling.infra.models import DeliveryReceiptRow, IdempotencyKey, Message, Operation, Turn, Window
from ling.infra.onebot_identity import account_digest
from ling.infra.reply_transcript import original_text, retain_text
from ling.infra.security import SecretBox
from ling.ports.channel import delivery_text_digest

logger = logging.getLogger(__name__)


async def settle_private_receipt(
    db: AsyncSession, op: Operation, receipt: DeliveryReceiptRow, box: SecretBox | None,
) -> None:
    data = op.payload or {}
    plan = data.get("reply_plan")
    if (op.kind != "delivery" or op.state != "succeeded" or data.get("is_group") is not False
            or not isinstance(plan, str) or not plan.startswith("plan_")
            or not data.get("reply_message_id") or "private_part_max_chars" not in data
            or receipt.state not in {"sent", "delivered"} or receipt.operation_id != op.id):
        return
    try:
        async with db.begin_nested():
            await _restore(db, op, plan, receipt.channel, box)
    except Exception as exc:  # noqa: BLE001 - the platform observation must survive a failed transcript check
        logger.warning("私聊投递已对账，无法核对原回复：%s", type(exc).__name__)


async def _restore(
    db: AsyncSession, op: Operation, plan: str, channel: str, box: SecretBox | None,
) -> None:
    from ling.kernel.pending_reply import pending_sources_current

    attempt = op.payload.get("reply_attempt")
    size = op.payload.get("private_part_max_chars")
    budget = op.payload.get("private_max_parts")
    if budget is not None and (type(budget) is not int or budget < 1):
        return
    if type(attempt) is not int or (size is not None and (type(size) is not int or size < 1)):
        return
    turn = await db.get(Turn, plan.removeprefix("plan_"), with_for_update=True, populate_existing=True)
    if not turn or turn.attempt != attempt or turn.state not in {"completed", "stopped"}:
        return
    window = await db.get(Window, turn.window_id, populate_existing=True)
    if (not window or window.visibility not in {"subject_private", "window_private"} or not op.subject_id
            or window.actor_id != op.actor_id or window.subject_id != op.subject_id
            or window.channel != channel or window.archived or window.contact_unavailable):
        return
    row = await db.get(Message, op.payload["reply_message_id"], with_for_update=True, populate_existing=True)
    if (not row or row.window_id != window.id or row.turn_id != turn.id or row.attempt != attempt
            or row.role != "actor" or row.output_modality != "text" or row.memory_hidden_at
            or row.retracted_at or row.recalled_at or row.recovery_record_only):
        return
    if row.context_sources and not await pending_sources_current(
        db, window.id, row.id, op.subject_id, tuple(row.context_sources), None,
    ):
        return
    if await db.scalar(select(Message.id).where(
        Message.turn_id == turn.id, Message.role == "user", Message.window_id == window.id,
        Message.memory_hidden_at.is_not(None) | Message.retracted_at.is_not(None) | Message.recalled_at.is_not(None),
    ).limit(1)):
        return
    body = original_text(row, box)
    if not body:
        return
    parts = plan_parts(body, is_group=False, max_part_chars=size, max_private_parts=budget)
    if not parts:
        return
    # Only use successful operations still attached to the original part keys.
    # An old failed or displaced attempt must not complete a different draft.
    proofs = (await db.execute(select(IdempotencyKey.key, Operation).join(
        Operation, Operation.id == IdempotencyKey.result_ref,
    ).where(
        IdempotencyKey.scope == PART_SCOPE,
        IdempotencyKey.key.in_([f"{plan}:{n}" for n in range(1, len(parts) + 1)]),
        Operation.kind == "delivery", Operation.state == "succeeded",
        Operation.actor_id == op.actor_id, Operation.subject_id == op.subject_id,
        select(DeliveryReceiptRow.id).where(
            DeliveryReceiptRow.channel == channel, DeliveryReceiptRow.operation_id == Operation.id,
            DeliveryReceiptRow.state.in_(("sent", "delivered")),
        ).correlate(Operation).exists(),
    ))).all()
    delivered = {key: operation for key, operation in proofs}
    prefix = []
    for ordinal, part in enumerate(parts, 1):
        saved = delivered.get(f"{plan}:{ordinal}")
        if not saved:
            break
        data = saved.payload
        if (data.get("reply_message_id") != row.id or data.get("reply_attempt") != attempt
                or data.get("reply_plan") != plan or data.get("part_ordinal") != ordinal
                or data.get("parts_total") != len(parts) or data.get("is_group") is not False
                or data.get("channel") != channel or data.get("window_ref") != window.platform_reference
                or data.get("private_max_parts") != budget
                or "private_part_max_chars" not in data or data["private_part_max_chars"] != size
                or data.get("media_count") != 0 or data.get("text_digest") != delivery_text_digest(part)):
            return
        if channel == "onebot" and (
            (window.trusted_instance_key and data.get("target_instance_id") != window.trusted_instance_key[1])
            or (window.platform_account_ref and data.get("onebot_account") != account_digest(window.platform_account_ref))
        ):
            return
        prefix.append(part)
    if any(delivered[f"{plan}:{n}"].id == op.id for n in range(1, len(prefix) + 1)):
        retain_text(row, original=body, confirmed="\n".join(prefix), complete=len(prefix) == len(parts), box=box)
