"""Restore only the verified prefix of a sealed group reply after late confirmation."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.chunking import plan_parts
from ling.config import get_settings
from ling.infra.models import (
    ConversationAttemptSnapshot,
    DeliveryReceiptRow,
    Message,
    Operation,
    Turn,
    Window,
)
from ling.infra.security import SecretBox
from ling.ports.channel import delivery_text_digest

logger = logging.getLogger(__name__)


def _confirmed_text(body: str, operations: list[Operation]) -> tuple[str, bool] | None:
    """Reproduce the original layout and check the digest of every contiguous part."""
    evidence = {op.payload.get("part_ordinal"): op.payload for op in operations}
    if not evidence or len(evidence) != len(operations) or 1 not in evidence:
        return None
    first = evidence[1]
    budget, size = first.get("group_max_parts"), first.get("group_part_max_chars")
    if ("group_part_max_chars" not in first or first.get("group_paragraphs") is not True
            or type(budget) is not int or budget < 1
            or (size is not None and (type(size) is not int or size < 1))):
        return None
    parts = plan_parts(body, is_group=True, max_part_chars=size, max_group_parts=budget)
    if not parts or len(evidence) > len(parts):
        return None
    for index in range(1, len(evidence) + 1):
        item = evidence.get(index)
        if (not item or item.get("parts_total") != len(parts)
                or item.get("group_paragraphs") is not True or item.get("group_max_parts") != budget
                or "group_part_max_chars" not in item or item["group_part_max_chars"] != size
                or item.get("text_digest") != delivery_text_digest(parts[index - 1])):
            return None
    if len(evidence) == len(parts):
        return body, True
    return "\n".join(parts[:len(evidence)]), False


async def restore_group_reply(
    session: AsyncSession, window: Window, turn: Turn, operations: list[Operation],
) -> None:
    # A missing key, changed policy or unavailable asset must not roll back the receipt.
    try:
        async with session.begin_nested():
            await _restore(session, window, turn, operations)
    except Exception as exc:  # noqa: BLE001 - no content, credentials or exception text in logs
        logger.warning("群投递已对账，未能核实原文：%s", type(exc).__name__)


async def _restore(
    session: AsyncSession, window: Window, turn: Turn, operations: list[Operation],
) -> None:
    from ling.domains.conversation.service import ConversationService
    from ling.kernel.onebot_group_pilot import current_worker_source
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import runtime_window_snapshot

    if (turn.state != "completed" or window.archived or window.contact_unavailable
            or any(op.payload.get("reply_plan") != f"plan_{turn.id}" for op in operations)):
        return
    row = await session.scalar(select(Message).where(
        Message.window_id == window.id, Message.turn_id == turn.id, Message.attempt == turn.attempt,
        Message.role == "actor", Message.state == "completed", Message.pending_group_delivery.is_not(None),
        Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
    ).with_for_update().execution_options(populate_existing=True))
    if not row or not row.pending_group_delivery:
        return
    for op in operations:
        recorded = op.payload.get("reply_message_id") or op.payload.get("message_id")
        if recorded is not None and recorded != row.id:
            return
        if op.payload.get("reply_attempt", 1 if not recorded else row.attempt) != row.attempt:
            return
    original = await session.get(ConversationAttemptSnapshot, (turn.id, turn.attempt))
    settings = get_settings()
    if (not original or settings.actor_id != window.actor_id
            or (not settings.root_key and not settings.secret_key_path.exists())):
        return
    box = SecretBox(settings)
    current = await runtime_window_snapshot(ConfigService(session, box), window.id)
    if (not current.config.dialogue.group_reply_delivery_enabled
            or original.persona_id != current.resolved.persona_id.value
            or original.persona_revision != current.persona_revision
            or original.instance_scope != current.instance_scope or original.instance_id != current.instance_id
            or original.origin_status != current.origin_status
            or any(op.payload.get("target_instance_id") not in (None, current.instance_id) for op in operations)):
        return
    sources = list(await session.scalars(select(Message).where(
        Message.window_id == window.id, Message.turn_id == turn.id, Message.role == "user",
    )))
    if not sources:
        return
    for source in sources:
        if (source.retracted_at or source.recalled_at or source.memory_hidden_at or source.recovery_record_only
                or not await current_worker_source(session, window, source.id)):
            return
    sealed = box.decrypt(row.pending_group_delivery)
    prefix = f"group:{window.id}:{turn.id}:{row.id}:"
    if not sealed.startswith(prefix):
        return
    body = sealed.removeprefix(prefix)
    if row.output_modality == "voice":
        from ling.capabilities.voice_reply import VoiceReplyService

        voice = operations[0].payload
        if len(operations) != 1 or voice.get("message_id") != row.id or not row.audio_asset_id:
            return
        asset = await VoiceReplyService(session, settings=settings).media.view_for_window(
            row.audio_asset_id, requester_actor=window.actor_id, requester_window=window.id,
        )
        if (voice.get("speech") or {}).get("digest") != asset.digest:
            return
        row.speech_delivery_state = "delivered"
        row.text, complete = body, True
    else:
        verified = _confirmed_text(body, operations)
        if verified is None:
            return
        row.text, complete = verified
    # Late observation must not restart the five-minute budget window.
    if row.delivery_confirmed_at is None:
        row.delivery_confirmed_at = min(op.created_at for op in operations)
    if complete:
        row.pending_group_delivery = None
        await ConversationService(session, actor_id=window.actor_id).correct_handled_for_turn(
            turn.id, outcome="replied",
        )
    await session.flush()


async def settle_reconciled_turn(
    session: AsyncSession, operation: Operation, receipt: DeliveryReceiptRow,
) -> None:
    """Settle a late platform result in the same transaction as its receipt. Never send."""
    from ling.infra.group_budget import active_reservation, settle_marker
    from ling.kernel.visibility import is_group_visibility

    data = operation.payload
    plan = data.get("reply_plan")
    if (operation.kind != "delivery" or data.get("is_group") is not True
            or receipt.operation_id != operation.id or receipt.state not in {"sent", "delivered", "failed"}
            or not isinstance(plan, str)):
        return
    turn_id = data.get("group_turn_id") or (plan[5:] if plan.startswith("plan_") else None)
    if not isinstance(turn_id, str) or not turn_id:
        return
    pair = (await session.execute(select(Turn, Window).join(Window, Window.id == Turn.window_id).where(
        Turn.id == turn_id, Window.actor_id == operation.actor_id, Window.channel == receipt.channel,
    ))).first()
    if pair is None:
        return
    turn, window = pair
    if (not is_group_visibility(window.visibility) or data.get("window_ref") != window.platform_reference
            or data.get("channel") != window.channel):
        return
    marker = await active_reservation(session, window.id, turn.id)
    # A voice or focused poll has its own transport plan id. Only the internal
    # group_turn_id, never an external platform message id, ties it to this turn.
    ops = list(await session.scalars(select(Operation).where(
        Operation.kind == "delivery", Operation.actor_id == window.actor_id,
        Operation.payload["channel"].as_string() == window.channel,
        Operation.payload["window_ref"].as_string() == window.platform_reference,
        Operation.payload["is_group"].as_boolean().is_(True),
        ((Operation.payload["reply_plan"].as_string() == f"plan_{turn.id}")
         | (Operation.payload["group_turn_id"].as_string() == turn.id)),
    )))
    ids = {op.id for op in ops}
    if operation.id not in ids:
        return
    confirmed = set(await session.scalars(select(DeliveryReceiptRow.operation_id).where(
        DeliveryReceiptRow.operation_id.in_(ids), DeliveryReceiptRow.channel == window.channel,
        DeliveryReceiptRow.state.in_(("sent", "delivered")),
    )))
    unknown = any(op.id not in confirmed and op.state not in {"failed", "cancelled"} for op in ops)
    if marker is not None:
        await settle_marker(session, marker, confirmed=len(confirmed), uncertain=unknown, late=True)
    if operation.id in confirmed and plan == f"plan_{turn.id}":
        await restore_group_reply(session, window, turn, [op for op in ops if op.id in confirmed])
