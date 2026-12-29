"""Match a platform consumer to one committed turn attempt, without replaying generation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.conversation.service import ReplyReceiptTarget
from ling.infra import db
from ling.infra.models import (
    ActorEvent,
    DeliveryReceiptRow,
    Message,
    Operation,
    Turn,
    Window,
    utcnow,
)
from ling.infra.security import new_id
from ling.kernel import turn_settlement
from ling.kernel.turn_settlement import TurnStreamEvent

logger = logging.getLogger(__name__)
_TERMINALS = {"turn.completed", "turn.stopped", "turn.failed"}


def _matches(item: TurnStreamEvent, target: ReplyReceiptTarget) -> bool:
    data = item.data
    attempt = data.get("attempt")
    if item.event == "delta":
        # The stream is private to this run and deltas only count as reading.
        return (data.get("turn_id", target.turn_id) == target.turn_id
                and ("attempt" not in data or (type(attempt) is int and attempt == target.attempt)))
    if item.event == "turn.completed" and "attempt" not in data and "turn_id" not in data:
        # A local staged object carries its own attempt. Untagged plain text
        # has no such evidence and must go through a durable lookup.
        from ling.kernel.turn import StagedReply

        draft = data.get("staged_reply")
        return (isinstance(draft, StagedReply) and type(draft.attempt) is int
                and draft.attempt == target.attempt and not data.get("message"))
    return (data.get("turn_id") == target.turn_id and type(attempt) is int and attempt == target.attempt)


async def platform_events(
    queue: asyncio.Queue, *, target: ReplyReceiptTarget, actor_id: str, subject_id: str, timeout: float,
    total: bool = False,
) -> AsyncIterator[TurnStreamEvent]:
    """Accept a single matching outcome. Deltas prove reading, never delivery."""
    deferred = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout if total else None
    while True:
        try:
            remaining = deadline - loop.time() if deadline is not None else timeout
            item = await asyncio.wait_for(queue.get(), remaining)
        except TimeoutError:
            yield TurnStreamEvent("turn.timeout")
            return
        if item is None:
            break
        if not _matches(item, target):
            continue
        if item.event == "turn.deferred":
            deferred = item
        elif item.event == "delta":
            yield item
        elif item.event in _TERMINALS:
            if item.data.get("superseded"):
                yield TurnStreamEvent("turn.superseded")
                return
            if item.data.get("replayed") or item.data.get("state", item.event[5:]) != item.event[5:]:
                break
            if deferred and item.event == "turn.completed":
                yield deferred
            yield item
            return
        elif item.event in {"turn.checking", "turn.resumed"}:
            break

    result = await recheck(target, actor_id, item, subject_id=subject_id)
    saved_delay = result.data.get("deferred")
    if result.event == "turn.completed" and isinstance(saved_delay, dict):
        yield TurnStreamEvent("turn.deferred", saved_delay)
    yield result


async def recheck(
    target: ReplyReceiptTarget, actor_id: str, item: TurnStreamEvent | None = None, *, subject_id: str,
) -> TurnStreamEvent:
    try:
        async with asyncio.timeout(5):
            candidate = None
            verify = getattr(turn_settlement, "recheck_private_result", None)
            if item and item.event == "turn.checking" and verify:
                candidate = await verify(item)
            async with db.independent_session_scope() as session:
                return await saved_result(session, target, actor_id, candidate, subject_id=subject_id)
    except Exception as exc:  # A missing connection cannot prove that the write failed.
        logger.warning("轮次确认暂不可用 turn=%s attempt=%s type=%s",
                       target.turn_id, target.attempt, type(exc).__name__)
        return TurnStreamEvent("turn.checking")


async def saved_result(
    session: AsyncSession, target: ReplyReceiptTarget, actor_id: str,
    candidate: TurnStreamEvent | None = None, *, subject_id: str | None = None,
) -> TurnStreamEvent:
    pair = (await session.execute(select(Turn, Window).join(Window, Window.id == Turn.window_id).where(
        Turn.id == target.turn_id, Turn.window_id == target.window_id, Window.actor_id == actor_id,
    ).with_for_update(of=Turn))).first()
    checking = TurnStreamEvent("turn.checking")
    if not pair:
        return checking
    turn, window = pair
    if turn.attempt != target.attempt:
        return TurnStreamEvent("turn.superseded")
    delivery = await _previous_delivery(session, target, window)
    if delivery:
        return delivery
    if turn.state in {"failed", "stopped"}:
        return TurnStreamEvent(f"turn.{turn.state}", {"state": turn.state})
    if turn.state != "completed":
        return checking

    events = [event for event in await session.scalars(select(ActorEvent).where(
        ActorEvent.causation_id == turn.id, ActorEvent.window_id == window.id,
        ActorEvent.actor_id == actor_id, ActorEvent.type == "turn.completed",
        ActorEvent.subject_id == subject_id if subject_id else true(),
        ActorEvent.valid_until.is_(None) | (ActorEvent.valid_until > utcnow()),
    )) if type(event.payload.get("attempt")) is int and event.payload["attempt"] == target.attempt
        and event.payload.get("turn_id") == turn.id and event.payload.get("window_id") == window.id]
    if len(events) != 1:
        return checking
    payload = events[0].payload
    data: dict[str, Any] = {"state": "completed", "turn_id": turn.id, "attempt": turn.attempt}
    if payload.get("recall_result"):
        data.update(decision="recall", recall_result=payload["recall_result"])
    elif payload.get("deferred"):
        data.update(deferred=payload["deferred"])
    elif payload.get("decision") == "silence":
        data.update(decision="silence")
    elif payload.get("suppressed") is True:
        data.update(decision="deferred_by_floor", suppressed_reason="本轮未取得发言权")
    elif (payload.get("staged") is True and payload.get("suppressed") is False
          and "message_id" in payload and payload["message_id"] is None
          and candidate and candidate.event == "turn.completed" and _matches(candidate, target)
          and candidate.data.get("turn_id") == turn.id and candidate.data.get("attempt") == turn.attempt
          and candidate.data.get("staged_reply") is not None):
        return candidate
    elif payload.get("staged") is False and payload.get("suppressed") is False and payload.get("message_id"):
        row = await session.scalar(select(Message).where(
            Message.id == payload["message_id"], Message.turn_id == turn.id, Message.window_id == window.id,
            Message.attempt == turn.attempt, Message.role == "actor", Message.state == "completed",
            Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
            Message.recovery_record_only.is_(False), Message.recall_attempted_at.is_(None),
        ))
        if not row or not row.text or row.pending_group_delivery or row.delivery_confirmed_at:
            return checking
        if (candidate and candidate.event == "turn.completed" and _matches(candidate, target)
                and candidate.data.get("turn_id") == turn.id and candidate.data.get("attempt") == turn.attempt
                and isinstance(message := candidate.data.get("message"), dict)
                and message.get("message_id") == row.id):
            return candidate
        data.update(reply_event_id=events[0].id, message=dict(
            message_id=row.id, text=row.text, output_modality=row.output_modality, speech_state=row.speech_state,
        ))
    else:
        return checking
    return TurnStreamEvent("turn.completed", data)


async def _previous_delivery(
    session: AsyncSession, target: ReplyReceiptTarget, window: Window,
) -> TurnStreamEvent | None:
    """A previous send, even one without a receipt, precludes starting a new plan."""
    operations = list(await session.scalars(select(Operation).where(
        Operation.kind == "delivery", Operation.actor_id == window.actor_id,
        ((Operation.payload["reply_plan"].as_string() == f"plan_{target.turn_id}")
         | (Operation.payload["group_turn_id"].as_string() == target.turn_id)),
    )))
    if not operations:
        return None
    ids = set(await session.scalars(select(DeliveryReceiptRow.operation_id).where(
        DeliveryReceiptRow.operation_id.in_([op.id for op in operations]),
        DeliveryReceiptRow.channel == window.channel, DeliveryReceiptRow.state.in_(("sent", "delivered")),
    )))
    total = operations[0].payload.get("parts_total")
    confirmed: set[int] = set()
    for op in operations:
        data = op.payload
        part = data.get("part_ordinal")
        if (type(total) is not int or total <= 0 or type(part) is not int or not 1 <= part <= total
                or data.get("parts_total") != total or data.get("channel") != window.channel
                or data.get("window_ref") != window.platform_reference
                or (window.trusted_instance_key and window.channel == "onebot"
                    and data.get("target_instance_id") != window.trusted_instance_key[1])
                or (window.visibility != "group_scope" and op.subject_id != window.subject_id)
                or type(data.get("reply_attempt")) is not int or data["reply_attempt"] != target.attempt):
            return TurnStreamEvent("turn.checking")
        if op.id in ids:
            confirmed.add(part)
    prefix = 0
    while prefix + 1 in confirmed:
        prefix += 1
    return TurnStreamEvent("turn.receipts", {"parts_sent": prefix, "parts_total": total})


async def remember_check(
    session: AsyncSession, *, target: ReplyReceiptTarget, actor_id: str, subject_id: str,
    window: Window, source_id: str | None, poll_id: str | None = None,
    resume_text: bool = False, addressed: bool = False, passive_reply: str | None = None,
) -> str | None:
    """Keep identifiers only. A checking marker never authorizes an external operation."""
    from ling.kernel.visibility import is_group_visibility

    turn = await session.get(Turn, target.turn_id, with_for_update=True, populate_existing=True)
    if not turn or turn.window_id != target.window_id or turn.attempt != target.attempt:
        return None
    existing = await pending_check(session, target)
    if existing:
        return existing
    marker = Operation(
        id=new_id("op"), kind="turn.checking", state="proposed", actor_id=actor_id, subject_id=subject_id,
        payload={
            "reply_window_id": target.window_id, "turn_id": target.turn_id, "reply_attempt": target.attempt,
            "channel": window.channel, "window_ref": window.platform_reference,
            "is_group": is_group_visibility(window.visibility), "group_addressed": addressed,
            "source_id": source_id, "poll_id": poll_id, "resume_text": resume_text,
            **({"passive_reply": passive_reply} if resume_text and passive_reply else {}),
            "instance": list(window.trusted_instance_key or ()),
        },
    )
    session.add(marker)
    source = await session.get(Message, source_id, populate_existing=True) if source_id else None
    if (source and source.window_id == window.id and source.role == "user"
            and not source.retracted_at and source.handled_as in {None, "pending", "replied"}):
        source.handled_as, source.handled_reason = "pending", "turn_checking"
    await session.flush()
    return marker.id


async def pending_check(session: AsyncSession, target: ReplyReceiptTarget) -> str | None:
    return await session.scalar(select(Operation.id).where(
        Operation.kind.in_(("turn.checking", "delivery.pending")),
        Operation.state.in_(("proposed", "running")),
        Operation.payload["turn_id"].as_string() == target.turn_id,
        Operation.payload["reply_window_id"].as_string() == target.window_id,
        Operation.payload["reply_attempt"].as_integer() == target.attempt,
    ))


async def reconcile_checks() -> None:
    """Rotate unresolved rows. Only ordinary inbound text may enter existing pending delivery."""
    from ling.domains.goals.delivery_reconcile import RECONCILE_BATCH
    from ling.infra.models import AttentionPollLogRow

    async with db.session_scope() as session:
        markers = await session.scalars(select(Operation).where(
            ((Operation.kind == "turn.checking") & (Operation.state == "proposed"))
            | ((Operation.kind == "delivery.pending") & (Operation.state == "running")
               & (Operation.payload["reason"].as_string() == "turn_checking")),
        ).order_by(Operation.updated_at, Operation.id).limit(RECONCILE_BATCH).with_for_update(skip_locked=True))
        for marker in markers:
            marker.updated_at = utcnow()
            info = marker.payload
            target = ReplyReceiptTarget(info["reply_window_id"], info["turn_id"], info["reply_attempt"], None)
            result = await saved_result(session, target, marker.actor_id, subject_id=marker.subject_id)
            data: dict = result.data
            if result.event == "turn.superseded":
                marker.state, marker.detail = "cancelled", "turn_superseded"
                continue
            if result.event == "turn.checking" or (marker.state == "running" and result.event != "turn.receipts"):
                continue
            source = await session.get(Message, info["source_id"]) if info.get("source_id") else None
            window = await session.get(Window, target.window_id)
            if (not window or window.archived or window.contact_unavailable
                    or window.channel != info["channel"] or window.platform_reference != info["window_ref"]
                    or list(window.trusted_instance_key or ()) != info["instance"]
                    or not source or source.window_id != window.id or source.role != "user"
                    or source.retracted_at or source.recalled_at or source.memory_hidden_at):
                marker.state = "cancelled"
                continue
            outcome = ""
            if result.event == "turn.receipts":
                if data["parts_sent"] == data["parts_total"]:
                    outcome = "replied"
            elif result.event == "turn.failed":
                outcome = "failed"
            elif result.event == "turn.stopped":
                outcome = "stopped"
            elif data.get("deferred"):
                outcome = "deferred"
            elif data.get("decision") in {"silence", "deferred_by_floor", "recall"}:
                outcome = "recall" if data["decision"] == "recall" else "ignored"
            elif message := data.get("message"):
                if window.channel == "web":
                    outcome = "replied" if (message["output_modality"] == "text"
                                             or message["speech_state"] == "ready") else "failed"
                elif (info["resume_text"] and message["output_modality"] == "text"
                      and source.turn_id == target.turn_id and source.sender_subject_id == marker.subject_id):
                    marker.kind = "delivery.pending"
                    marker.payload = {**info, "reply_plan": f"plan_{target.turn_id}",
                                      "reason": "turn_checking", "reply_message_id": message["message_id"],
                                      "reply_event_id": data["reply_event_id"]}
            if outcome:
                marker.state = "succeeded"
                marker.detail = data.get("decision") if outcome == "ignored" else outcome
                if outcome == "recall" and isinstance(recall := data.get("recall_result"), dict):
                    state = recall.get("state")
                    if state in ("recalled", "uncertain", "unsupported", "expired", "not_found", "rejected"):
                        marker.detail = f"self_recall_{state}"
                if source.handled_as == "pending" and source.handled_reason == "turn_checking":
                    source.handled_as, source.handled_reason = outcome, "turn_reconciled"
                if info.get("poll_id"):
                    poll = await session.get(AttentionPollLogRow, info["poll_id"])
                    if poll and poll.window_id == window.id and poll.decision == "checking":
                        poll.decision, poll.reason = outcome, "turn_reconciled"
