"""Match a retained platform reply to the contiguous, current operation receipts."""

from __future__ import annotations

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.capabilities.chunking import MAX_PARTS_GROUP, plan_parts
from ling.capabilities.delivery import PART_SCOPE
from ling.infra.models import (
    DeferredReply,
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    Turn,
    Window,
)
from ling.infra.onebot_identity import account_digest
from ling.kernel.decision import PrivateReplyStatus
from ling.ports.channel import delivery_text_digest


def default_onebot_origin(
    connector: object, origin: tuple[str, str] | None, window_ref: str,
) -> dict[str, str]:
    """The trusted default route may still hold a connector outside ConnectorRuntime.

    Record the same local receipt fields as DeliveryService. Never infer a slot from the namespace.
    """
    if (origin != ("onebot", "default") or getattr(connector, "connector_id", None) != "onebot"
            or getattr(connector, "_ling_instance_key", None) is not None
            or not window_ref or getattr(connector, "instance_id", None) != window_ref.partition(":")[0]):
        return {}
    account = getattr(connector, "configured_account_id", None)
    if not isinstance(account, str) or not account or getattr(connector, "login_account_mismatch", False):
        return {}
    return {"target_instance_id": origin[1], "onebot_account": account_digest(account)}


def _matches(data: dict, window: Window, plan: str, ordinal: int) -> bool:
    if (data.get("reply_plan") != plan or type(data.get("part_ordinal")) is not int
            or data["part_ordinal"] != ordinal or data.get("channel") != window.channel
            or data.get("window_ref") != window.platform_reference
            or data.get("is_group") is not (window.visibility == "group_scope")):
        return False
    if window.channel == "onebot":
        if window.trusted_instance_key and data.get("target_instance_id") != window.trusted_instance_key[1]:
            return False
        if window.platform_account_ref and data.get("onebot_account") != account_digest(window.platform_account_ref):
            return False
    return True


async def previous_private_reply(
    db: AsyncSession, window: Window, subject_id: str, current_ids: tuple[str, ...],
) -> PrivateReplyStatus | None:
    """只核对本批之前最近的来信，不跨过沉默、撤回或仍在处理的消息追溯旧失败。"""
    if (window.visibility not in {"subject_private", "window_private"} or window.subject_id != subject_id
            or window.archived or window.recovery_owner_subject_id or window.channel == "web"):
        return None
    latest = select(Message.id).where(Message.window_id == window.id, Message.role == "user")
    if current_ids:
        first = select(func.min(Message.sequence)).where(
            Message.window_id == window.id, Message.id.in_(current_ids),
        ).correlate(None).scalar_subquery()
        latest = latest.where(Message.sequence < first)
    previous = latest.order_by(Message.sequence.desc()).limit(1).correlate(None).scalar_subquery()
    reply = aliased(Message)
    # 只读本次尝试的状态，不读取正文或解封待续发的段落。
    rows = (await db.execute(select(
        Turn.id, Turn.attempt, Turn.state, Message.handled_as, reply.id.label("reply_id"),
        reply.state.label("reply_state"), reply.output_modality, reply.speech_delivery_state,
        reply.delivery_confirmed_at, reply.pending_group_delivery.is_not(None).label("partial"),
    ).select_from(Message).join(Turn, Turn.id == Message.turn_id).outerjoin(reply, and_(
        reply.turn_id == Turn.id, reply.window_id == window.id, reply.attempt == Turn.attempt, reply.role == "actor",
    )).where(
        Message.id == previous, Message.sender_subject_id == subject_id, Turn.window_id == window.id,
        Message.handled_as.in_(("failed", "replied")), Message.recovery_record_only.is_(False),
        Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
        reply.retracted_at.is_(None), reply.recalled_at.is_(None), reply.memory_hidden_at.is_(None),
        reply.recall_attempted_at.is_(None), reply.recovery_record_only.is_not(True),
    ).limit(2))).all()
    if len(rows) != 1:
        return None
    prior = rows[0]
    if prior.state == "failed" and prior.handled_as == "failed" and not prior.delivery_confirmed_at:
        return PrivateReplyStatus.generation_failed
    if prior.state not in {"completed", "stopped"} or prior.reply_state not in {"completed", "stopped"}:
        return None
    if prior.delivery_confirmed_at:
        return PrivateReplyStatus.partial if prior.partial else PrivateReplyStatus.confirmed
    if prior.output_modality == "voice":
        return {
            "delivered": PrivateReplyStatus.confirmed,
            "uncertain": PrivateReplyStatus.uncertain,
            "failed": PrivateReplyStatus.send_failed,
        }.get(prior.speech_delivery_state)
    if prior.handled_as != "failed":
        return None
    # 生成成功不意味着发出。即使没有确认回执，也要区分发送失败和结果未知。
    plan = f"plan_{prior.id}"
    part = (await db.execute(select(Operation.state, Operation.payload).join(
        IdempotencyKey, IdempotencyKey.result_ref == Operation.id,
    ).where(
        IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == f"{plan}:1",
        Operation.kind == "delivery", Operation.actor_id == window.actor_id, Operation.subject_id == subject_id,
    ))).one_or_none()
    if (not part or not _matches(part.payload, window, plan, 1)
            or part.payload.get("reply_message_id") != prior.reply_id
            or type(part.payload.get("reply_attempt")) is not int
            or part.payload.get("reply_attempt") != prior.attempt):
        return None
    if part.state == "failed":
        return PrivateReplyStatus.send_failed
    if part.state == "uncertain":
        return PrivateReplyStatus.uncertain
    return None


async def confirmed_segments(
    db: AsyncSession, row: Message, window: Window, subject_id: str, source_ids: list[str],
) -> list[str]:
    """Never reopen the sealed suffix. Recheck every part key, including the first."""
    if (not row.text or row.role != "actor" or row.window_id != window.id or window.channel == "web"
            or not row.turn_id or row.memory_hidden_at or row.recalled_at or row.retracted_at
            or row.recall_attempted_at or row.recovery_record_only):
        return []
    turn = await db.get(Turn, row.turn_id)
    if not turn or turn.window_id != window.id or turn.attempt != row.attempt or turn.state not in {"completed", "stopped"}:
        return []
    plan = f"plan_{turn.id}"
    deferred = None
    if turn.client_turn_id.startswith("focus_"):
        if len(source_ids) != 1:
            return []
        plan = f"focus_{source_ids[0]}"
    if turn.client_turn_id.startswith("deferred:"):
        deferred = await db.get(DeferredReply, turn.client_turn_id.removeprefix("deferred:"), populate_existing=True)
        if (not deferred or deferred.state != "delivered" or deferred.delivered_turn_id != turn.id
                or deferred.subject_id != subject_id or deferred.actor_id != window.actor_id
                or deferred.window_id != window.id or deferred.source_message_id not in source_ids
                or not deferred.delivery_target
                or deferred.delivery_target.get("window_ref") != window.platform_reference):
            return []
    elif not row.delivery_confirmed_at:
        return []
    proofs = dict((await db.execute(select(IdempotencyKey.key, Operation.payload).join(
        Operation, Operation.id == IdempotencyKey.result_ref,
    ).where(
        IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key.startswith(f"{plan}:", autoescape=True),
        Operation.kind == "delivery", Operation.state == "succeeded",
        Operation.actor_id == window.actor_id, Operation.subject_id == subject_id,
        select(DeliveryReceiptRow.id).where(
            DeliveryReceiptRow.channel == window.channel, DeliveryReceiptRow.operation_id == Operation.id,
            DeliveryReceiptRow.state.in_(("sent", "delivered")),
        ).correlate(Operation).exists(),
    ))).tuples().all())
    if row.output_modality == "voice":
        # A spoken script can differ from the caption. Only count the confirmed interaction.
        voice = proofs.get(f"{plan}:0")
        if (voice and _matches(voice, window, plan, 0) and voice.get("message_id") == row.id
                and row.speech_delivery_state == "delivered" and row.audio_asset_id
                and (voice.get("speech") or {}).get("digest")):
            return [""]
        return []
    first = proofs.get(f"{plan}:1")
    if not first or row.output_modality != "text":
        return []
    group = window.visibility == "group_scope"
    size_key = "group_part_max_chars" if group else "private_part_max_chars"
    size = first.get(size_key)
    budget = first.get("group_max_parts") if group else MAX_PARTS_GROUP
    private_budget = first.get("private_max_parts")
    if private_budget is not None and (type(private_budget) is not int or private_budget < 1):
        return []
    total = first.get("parts_total")
    if (type(total) is not int or total < 1 or type(budget) is not int or budget < 1
            or (size is not None and (type(size) is not int or size < 1))):
        return []
    parts = [row.text] if deferred else plan_parts(
        row.text, is_group=group, max_part_chars=size, max_group_parts=budget, max_private_parts=private_budget,
    )
    if len(parts) > total:
        return []
    result: list[str] = []
    for index, part in enumerate(parts, 1):
        data = proofs.get(f"{plan}:{index}")
        if (not data or not _matches(data, window, plan, index)
                or type(data.get("reply_attempt")) is not int or data["reply_attempt"] != row.attempt
                or type(data.get("parts_total")) is not int or data["parts_total"] != total
                or data.get("private_max_parts") != private_budget
                or data.get(size_key) != size or data.get("media_count") != 0
                or data.get("text_digest") != delivery_text_digest(part)):
            break
        if deferred:
            if (total != 1 or data.get("source") != "onebot.deferred_reply"
                    or data.get("deferred_turn_id") != turn.id or data.get("deferred_reply_id") != deferred.id
                    or data.get("claim_generation") != deferred.claim_generation):
                break
        elif data.get("reply_message_id") != row.id:
            break
        if group and (data.get("group_paragraphs") is not True or data.get("group_max_parts") != budget):
            break
        result.append(part)
    return result
