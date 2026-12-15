"""One group reply consumes one slot, independent of its number of bubbles."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    Turn,
    Window,
    utcnow,
)
from ling.infra.security import new_id

_SCOPE = "group_turn_reservation"
_MINUTES = 5


@dataclass(frozen=True)
class ParticipationCounts:
    turns: int
    parts: int
    pending: int

    @property
    def occupied(self) -> int:
        return self.turns + self.pending

    def describe(self) -> str:
        text = f"本群最近{_MINUTES}分钟已确认发言 {self.turns} 轮，共 {self.parts} 条。"
        return text + (f"另有 {self.pending} 轮发送尚未确认。" if self.pending else "")


async def participation_counts(
    session: AsyncSession, window_id: str, *, minutes: int = _MINUTES,
) -> ParticipationCounts:
    cutoff = utcnow() - timedelta(minutes=minutes)
    # Web messages are visible directly. Older actor events without an associated
    # generation were inserted by the channel, and have no draft phase.
    confirmed_at = func.coalesce(Message.delivery_confirmed_at, Message.created_at)
    rows = await session.execute(select(Message.turn_id, Message.id).join(
        Window, Window.id == Message.window_id,
    ).where(
        Message.window_id == window_id, Message.role == "actor", Message.text != "",
        Message.state == "completed", confirmed_at >= cutoff,
        (Message.delivery_confirmed_at.is_not(None) | (Window.channel == "web") | Message.turn_id.is_(None)),
    ))
    parts = {turn or mid: 1 for turn, mid in rows}
    prefix = window_id + ":"
    marks = await session.execute(select(IdempotencyKey.key, IdempotencyKey.result_ref).where(
        IdempotencyKey.scope == _SCOPE, IdempotencyKey.key.startswith(prefix, autoescape=True),
        IdempotencyKey.created_at >= cutoff,
    ))
    pending: set[str] = set()
    unconfirmed: set[str] = set()
    for key, value in marks:
        turn = key[len(prefix):]
        count = (value or "").removeprefix("partial:")
        if count.isdecimal() and int(count):
            parts[turn] = int(count)
        elif turn not in parts:
            pending.add(turn)
        if not value or value == "pending" or value.startswith("partial:"):
            unconfirmed.add(turn)
    # A connector may have confirmed a part before interruption or late reconciliation.
    # Multiple receipts for one operation are a single platform action.
    if unconfirmed:
        plan = func.coalesce(
            "plan_" + Operation.payload["group_turn_id"].as_string(), Operation.payload["reply_plan"].as_string(),
        )
        recovered = await session.execute(select(plan, func.count(func.distinct(Operation.id))).join(
            DeliveryReceiptRow, DeliveryReceiptRow.operation_id == Operation.id,
        ).join(Window, Window.actor_id == Operation.actor_id).where(
            Window.id == window_id, DeliveryReceiptRow.channel == Window.channel,
            Operation.kind == "delivery", Operation.payload["is_group"].as_boolean().is_(True),
            Operation.payload["window_ref"].as_string() == func.coalesce(Window.connector_window_ref, Window.title),
            plan.in_(["plan_" + t for t in unconfirmed]), DeliveryReceiptRow.state.in_(("sent", "delivered")),
        ).group_by(plan))
        for name, count in recovered:
            turn = name.removeprefix("plan_")
            pending.discard(turn)
            parts[turn] = max(parts.get(turn, 0), count)
    return ParticipationCounts(len(parts), sum(parts.values()), len(pending))


async def reserve_turn(
    session: AsyncSession, window_id: str, turn_id: str, *, limit: int, exempt: bool = False,
    resume_plan: bool = False,
) -> bool:
    """Serialize the final admission only. Release the row lock before network I/O."""
    from sqlalchemy.dialects.postgresql import insert

    active = await session.scalar(select(Window.id).where(
        Window.id == window_id, Window.archived.is_(False), Window.contact_unavailable_reason.is_(None),
    ).with_for_update())
    prior = None
    if active and resume_plan:
        # Only an authenticated copy of the original plan may reuse its slot.
        prior = await session.scalar(select(IdempotencyKey).where(
            IdempotencyKey.scope == _SCOPE, IdempotencyKey.key == f"{window_id}:{turn_id}",
        ).with_for_update().execution_options(populate_existing=True))
    cutoff = utcnow() - timedelta(minutes=_MINUTES)
    own = int(prior is not None and prior.created_at >= cutoff)
    admitted = False
    if active and (exempt or (await participation_counts(session, window_id)).occupied - own < limit):
        if prior is not None:
            if not own:
                prior.created_at, prior.result_ref = utcnow(), "pending"
            admitted = True
        else:
            key = await session.scalar(insert(IdempotencyKey).values(
                id=new_id("idem"), scope=_SCOPE, key=f"{window_id}:{turn_id}", result_ref="pending",
            ).on_conflict_do_nothing(constraint="uq_idempotency_scope_key").returning(IdempotencyKey.id))
            admitted = key is not None
    await session.commit()
    return admitted


async def settle_turn(
    session: AsyncSession, window_id: str, turn_id: str, *, confirmed: int, uncertain: bool,
) -> None:
    marker = await session.scalar(select(IdempotencyKey).where(
        IdempotencyKey.scope == _SCOPE, IdempotencyKey.key == f"{window_id}:{turn_id}",
    ).with_for_update().execution_options(populate_existing=True))
    if marker is not None:
        await _settle_marker(session, marker, confirmed=confirmed, uncertain=uncertain, late=False)


async def _settle_marker(
    session: AsyncSession, marker: IdempotencyKey, *, confirmed: int, uncertain: bool, late: bool,
) -> None:
    saved = (marker.result_ref or "").removeprefix("partial:")
    previous = int(saved) if saved.isdecimal() else 0
    if confirmed > previous:
        marker.result_ref = f"partial:{confirmed}" if uncertain else str(confirmed)
        if not late:
            marker.created_at = utcnow()
    elif not uncertain and confirmed == previous:
        if confirmed:
            marker.result_ref = str(confirmed)
        else:
            await session.delete(marker)
    elif uncertain and confirmed == previous and confirmed:
        marker.result_ref = f"partial:{confirmed}"
    await session.flush()


async def settle_reconciled_turn(
    session: AsyncSession, operation: Operation, receipt: DeliveryReceiptRow,
) -> None:
    """Settle a late platform result in the same transaction as its receipt. Never send."""
    from ling.domains.attention.group_receipts import restore_group_reply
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
    marker = await session.scalar(select(IdempotencyKey).where(
        IdempotencyKey.scope == _SCOPE, IdempotencyKey.key == f"{window.id}:{turn.id}",
        IdempotencyKey.created_at >= utcnow() - timedelta(minutes=_MINUTES),
    ).with_for_update().execution_options(populate_existing=True))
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
        await _settle_marker(session, marker, confirmed=len(confirmed), uncertain=unknown, late=True)
    if operation.id in confirmed and plan == f"plan_{turn.id}":
        await restore_group_reply(session, window, turn, [op for op in ops if op.id in confirmed])


async def expire_reservations(session: AsyncSession) -> None:
    # Transport deduplication and reconciliation use permanent operation keys,
    # independent of this five-minute resource window.
    await session.execute(delete(IdempotencyKey).where(
        IdempotencyKey.scope == _SCOPE,
        IdempotencyKey.created_at < utcnow() - timedelta(minutes=_MINUTES),
    ))
