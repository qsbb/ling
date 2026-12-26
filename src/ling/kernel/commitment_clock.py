"""单次约定的到期处理。排队、时间占用、提醒送达和真正履约各自有依据。"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.delivery import PART_SCOPE, DeliveryService
from ling.contracts.v1 import OperationState, Origin
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import ConversationService
from ling.domains.goals.service import CommitmentView, GoalsService, readable_commitment
from ling.domains.identity.service import IdentityService
from ling.domains.proactive.sources import REASON_COMMITMENT_DUE
from ling.infra.db import session_scope
from ling.infra.models import (
    CommitmentRow,
    DeliveryReceiptRow,
    IdempotencyKey,
    Operation,
    ProactiveOpportunity,
    Window,
)
from ling.kernel.visibility import is_group_window_ref
from ling.ports.channel import ChannelConnector, OutboundMessage

ConnectorFor = Callable[..., Awaitable[ChannelConnector | None]]


async def _recipient(db: AsyncSession, row: CommitmentRow, *, original: bool) -> Window | None:
    """有指定窗口就只认该窗口。没有指定窗口时查同一人的最近私聊。"""
    query = select(Window).where(
        Window.actor_id == row.actor_id, Window.subject_id == row.subject_id,
        Window.visibility.in_(("subject_private", "window_private")), Window.archived.is_(False),
        Window.contact_unavailable_reason.is_(None),
    )
    if row.window_id:
        query = query.where(Window.id == row.window_id)
    elif original:
        return None
    else:
        query = query.where(
            Window.channel.in_(("onebot", "qqbot")), Window.visibility == "subject_private",
        ).order_by(Window.last_message_at.desc().nulls_last(), Window.id).limit(1)
    target = await db.scalar(query.execution_options(populate_existing=True))
    if not target:
        return None
    if target.channel == "web":
        return target
    if not target.platform_reference or is_group_window_ref(target.platform_reference):
        return None
    if original and not await ConsentService(db).is_active(row.subject_id, "proactive_contact"):
        return None
    if target.trusted_instance_key:
        if not await IdentityService(db).owns_private_window(target, row.subject_id):
            return None
    elif original:
        return None
    return target


async def _retire_parallel_choice(db: AsyncSession, row: CommitmentRow) -> bool:
    """旧版同时生成的主动候选只能用于追溯。当它可能已经投递时不再尝试。"""
    op = ProactiveOpportunity
    match = (
        op.actor_id == row.actor_id, op.subject_id == row.subject_id,
        op.reason_code == REASON_COMMITMENT_DUE, op.source_event_id == f"commitment:{row.id}",
    )
    await db.execute(update(op).where(
        *match, op.state.in_(("candidate", "drafting", "bound_candidate")),
        op.sent_at.is_(None), op.delivery_operation_id.is_(None),
    ).values(state="rejected", rejected_reason="已交由约定提醒单独处理", draft_text=None))
    # A prior delivery for an earlier due time is historical when an
    # explicitly rescheduled promise has a new event of its own.
    prior = await db.scalar(select(op).where(
        *([op.created_at >= row.updated_at] if row.previous_due_at and row.reminder_event_id else []),
        *match, or_(op.state.in_(("sent", "uncertain", "dispatching")), op.sent_at.is_not(None)),
    ).limit(1))
    if not prior:
        return False
    await GoalsService(db, actor_id=row.actor_id).mark_delivery(
        row.id, operation_id=prior.delivery_operation_id,
        delivery_state="sent" if prior.sent_at and prior.delivery_operation_id else "uncertain",
    )
    return True


async def settle_receipt(db: AsyncSession, operation: Operation, receipt: DeliveryReceiptRow) -> None:
    """Only the exact reminder that crossed the boundary may record this receipt."""
    payload = operation.payload
    if (
        operation.kind != "delivery" or receipt.operation_id != operation.id
        or receipt.channel != payload.get("channel")
        or receipt.state not in {"sent", "delivered", "failed", "unsupported"}
    ):
        return
    if payload.get("source") == "commitment":
        cid = payload.get("commitment_id")
    elif payload.get("source") == "proactive":
        # Older deliveries were linked through a proactive opportunity.
        prior = ProactiveOpportunity
        source = await db.scalar(select(prior.source_event_id).where(
            prior.id == payload.get("opportunity_id"),
            prior.actor_id == operation.actor_id, prior.subject_id == operation.subject_id,
            prior.delivery_operation_id == operation.id,
            prior.reason_code == REASON_COMMITMENT_DUE,
        ))
        if not source or not source.startswith("commitment:"):
            return
        cid = source.removeprefix("commitment:")
    else:
        return
    if not isinstance(cid, str) or not cid:
        return
    row = await db.scalar(select(CommitmentRow).where(
        CommitmentRow.id == cid, CommitmentRow.actor_id == operation.actor_id,
        CommitmentRow.subject_id == operation.subject_id, CommitmentRow.delivery_operation_id == operation.id,
        CommitmentRow.delivery_state == "uncertain", CommitmentRow.state.in_(("uncertain", "cancelled")),
    ).with_for_update().execution_options(populate_existing=True))
    if row is not None:
        await GoalsService(db, actor_id=row.actor_id).mark_delivery(
            row.id, operation_id=operation.id, delivery_state=receipt.state,
        )


async def _external(
    db: AsyncSession, row: CommitmentRow, target: Window, commitment: CommitmentView,
    connector_for: ConnectorFor,
) -> None:
    """在越过渠道边界前持久化不确定状态。中断恢复时只能查回执，不能盲发第二次。"""
    actor = row.actor_id
    goals = GoalsService(db, actor_id=actor)
    instance = target.trusted_instance_key
    window_ref = target.platform_reference
    connector = (
        await connector_for(instance[0], window_ref, instance_key=instance)
        if instance else await connector_for("", window_ref)
    )
    if connector is None:
        await goals.mark_delivery(row.id, operation_id=None, delivery_state="unsupported")
        return
    plan = f"reminder:{row.reminder_event_id or row.id}"
    window_id, account_ref = target.id, target.platform_account_ref

    async def before_send() -> bool:
        # Persist the operation and its single-part claim before I/O. Use a
        # new transaction to check the live recipient, permission and source.
        op = await db.scalar(select(Operation).join(IdempotencyKey, IdempotencyKey.result_ref == Operation.id).where(
            IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == f"{plan}:0",
            Operation.actor_id == actor, Operation.subject_id == row.subject_id,
        ))
        if op is None or op.state != OperationState.running.value:
            return False
        op.state = OperationState.uncertain.value
        await goals.mark_delivery(row.id, operation_id=op.id, delivery_state="uncertain")
        await db.commit()

        # Reconciliation locks the operation before it settles the promise.
        await db.refresh(op, with_for_update=True)
        if op.state != OperationState.uncertain.value:
            return False
        # Keep reconciliation away from this in-flight operation, but don't
        # block a change to the reservation during the network round trip.
        current = await db.scalar(select(CommitmentRow).where(
            CommitmentRow.id == commitment.commitment_id, CommitmentRow.actor_id == actor,
            CommitmentRow.state == "uncertain", CommitmentRow.delivery_operation_id == op.id,
            readable_commitment(),
        ).execution_options(populate_existing=True))
        if current is None or current.reminder_event_id != commitment.reminder_event_id:
            return False
        route = await _recipient(db, current, original=commitment.conversation_source)
        return bool(
            route and route.id == window_id and route.platform_reference == window_ref
            and route.trusted_instance_key == instance and route.platform_account_ref == account_ref
            and await delivery.instance_available(connector)
        )

    delivery = DeliveryService(db, before_send=before_send)
    result = await delivery.deliver(
        connector=connector, actor_id=actor, subject_id=row.subject_id, require_proactive=True,
        message=OutboundMessage(operation_id=plan, window_ref=window_ref, text=row.text, is_group=False),
        plan_id=plan, part_ordinal=0, payload_extra={
            "source": "commitment", "commitment_id": row.id,
            **({"rescheduled_event": row.reminder_event_id} if row.previous_due_at else {}),
            **({"target_instance_id": instance[1]} if instance else {}),
        },
    )
    latest = await db.get(CommitmentRow, commitment.commitment_id, populate_existing=True, with_for_update=True)
    if (
        latest is None or latest.reminder_event_id != commitment.reminder_event_id
        or latest.state not in {"active", "uncertain", "cancelled"}
        or (latest.state != "active" and latest.delivery_operation_id != result.operation_id)
    ):
        return
    state = "sent" if result.delivered else str(result.receipt.state if result.receipt else result.state)
    if state not in {"sent", "delivered", "failed", "uncertain", "unsupported"}:
        state = "uncertain" if state in {"running", "proposed", "queued"} else "failed"
    await goals.mark_delivery(row.id, operation_id=result.operation_id, delivery_state=state)


async def dispatch(
    payload: dict, *, actor: str, clock: Callable[[], datetime], connector_for: ConnectorFor,
) -> None:
    """单条时钟及维护补偿共用同一次核对。每一条单独提交，互相不保留锁。"""
    cid = payload.get("commitment_id")
    event = payload.get("event_id")
    if ("commitment_id" in payload or "event_id" in payload) and (
        not isinstance(cid, str) or not cid or not isinstance(event, str) or not event
    ):
        return
    async with session_scope() as db:
        due = await GoalsService(db, actor_id=actor).due_commitments(commitment_id=cid, now=clock())
    for commitment in due:
        if event and commitment.reminder_event_id != event:
            continue
        async with session_scope() as db:
            row = await db.scalar(select(CommitmentRow).where(
                CommitmentRow.id == commitment.commitment_id, CommitmentRow.actor_id == actor,
                CommitmentRow.state == "active", CommitmentRow.due_at <= clock(), readable_commitment(),
            ).with_for_update())
            if (
                row is None or row.due_at != commitment.due_at or row.reminder_event_id != commitment.reminder_event_id
                or await _retire_parallel_choice(db, row)
            ):
                continue
            goals = GoalsService(db, actor_id=actor)
            target = await _recipient(db, row, original=commitment.conversation_source)
            if target is None:
                await goals.mark_delivery(row.id, operation_id=None, delivery_state="unsupported")
            elif target.channel == "web":
                receipt = await ConversationService(db, actor_id=actor).add_message(
                    target.id, role="actor", text=row.text, origin=Origin.simulated,
                )
                op = await DeliveryService(db).create_operation(
                    kind="delivery.local", actor_id=actor, subject_id=row.subject_id,
                    payload={"source": "commitment", "commitment_id": row.id, "message_id": receipt.message_id},
                )
                op.state = OperationState.succeeded.value
                await db.flush()
                await goals.mark_delivery(row.id, operation_id=op.id, delivery_state="delivered")
            else:
                await _external(db, row, target, commitment, connector_for)
