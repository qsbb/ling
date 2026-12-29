"""One group reply consumes one slot, independent of its number of bubbles."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.group_identity import current_group, related_windows
from ling.infra.group_limits import MAX_MINUTES, RECENT_MINUTES, GroupLimit, exhausted, period
from ling.infra.group_routing import permitted
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    Window,
    utcnow,
)
from ling.infra.security import new_id

_SCOPE = "group_turn_reservation"


@dataclass(frozen=True)
class ParticipationCounts:
    turns: int
    parts: int
    pending: int
    minutes: int = RECENT_MINUTES

    @property
    def occupied(self) -> int:
        return self.turns + self.pending

    def describe(self) -> str:
        text = f"本群最近{self.minutes}分钟已确认发言 {self.turns} 轮，共 {self.parts} 条。"
        return text + (f"另有 {self.pending} 轮发送尚未确认。" if self.pending else "")


async def participation_counts(
    session: AsyncSession, window_id: str, *, minutes: int = RECENT_MINUTES,
) -> ParticipationCounts:
    cutoff = utcnow() - timedelta(minutes=minutes)
    # Web messages are visible directly. Older actor events without an associated
    # generation were inserted by the channel, and have no draft phase.
    confirmed_at = func.coalesce(Message.delivery_confirmed_at, Message.created_at)
    # A completed message carries the time of the *last* bubble. A reservation
    # already confirmed at the start of the turn takes precedence over it.
    windows = await related_windows(session, window_id)
    prefixes = sorted((wid + ":" for wid in windows), key=len, reverse=True)
    earlier_turn = select(IdempotencyKey.id).where(
        IdempotencyKey.scope == _SCOPE, IdempotencyKey.key == Message.window_id + ":" + Message.turn_id,
        IdempotencyKey.created_at < cutoff, IdempotencyKey.result_ref.not_in(("", "pending")),
    ).exists()
    rows = await session.execute(select(Message.turn_id, Message.id).join(
        Window, Window.id == Message.window_id,
    ).where(
        Message.window_id.in_(windows), Message.role == "actor", Message.text != "",
        Message.state == "completed", confirmed_at >= cutoff, ~earlier_turn,
        (Message.delivery_confirmed_at.is_not(None) | (Window.channel == "web") | Message.turn_id.is_(None)),
    ))
    parts = {turn or mid: 1 for turn, mid in rows}
    marks = await session.execute(select(IdempotencyKey.key, IdempotencyKey.result_ref).where(
        IdempotencyKey.scope == _SCOPE,
        or_(*(IdempotencyKey.key.startswith(prefix, autoescape=True) for prefix in prefixes)),
        IdempotencyKey.created_at >= cutoff,
    ))
    pending: set[str] = set()
    unconfirmed: set[str] = set()
    for key, value in marks:
        turn = next(key[len(prefix):] for prefix in prefixes if key.startswith(prefix))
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
            Window.id.in_(windows), DeliveryReceiptRow.channel == Window.channel,
            Operation.kind == "delivery", Operation.payload["is_group"].as_boolean().is_(True),
            Operation.payload["window_ref"].as_string() == func.coalesce(Window.connector_window_ref, Window.title),
            plan.in_(["plan_" + t for t in unconfirmed]), DeliveryReceiptRow.state.in_(("sent", "delivered")),
        ).group_by(plan))
        for name, count in recovered:
            turn = name.removeprefix("plan_")
            pending.discard(turn)
            parts[turn] = max(parts.get(turn, 0), count)
    return ParticipationCounts(len(parts), sum(parts.values()), len(pending), minutes)


async def reserve_turn(
    session: AsyncSession, window_id: str, turn_id: str, *, limit: GroupLimit, exempt: bool = False,
    resume_plan: bool = False, source_id: str | None = None, arrival_id: str | None = None,
) -> bool:
    """Serialize the final admission only. Release the row lock before network I/O."""
    from sqlalchemy.dialects.postgresql import insert

    # Every route for one audience contends on the same row, even when mentions
    # address different bots. Quota exemptions never bypass the handoff.
    await current_group(session, window_id, lock=True, include_excluded=True)
    if not await permitted(session, window_id, turn_id=turn_id, source_id=source_id, arrival_id=arrival_id):
        await session.commit()
        return False
    active = await session.scalar(select(Window.id).where(
        Window.id == window_id, Window.archived.is_(False), Window.contact_unavailable_reason.is_(None),
    ).with_for_update())
    prior = None
    if active and resume_plan:
        # Only an authenticated copy of the original plan may reuse its slot.
        prior = await session.scalar(select(IdempotencyKey).where(
            IdempotencyKey.scope == _SCOPE, IdempotencyKey.key == f"{window_id}:{turn_id}",
        ).with_for_update().execution_options(populate_existing=True))
    minutes = period(limit)
    cutoff = utcnow() - timedelta(minutes=minutes)
    own = int(prior is not None and prior.created_at >= cutoff)
    admitted = False
    allowed = exempt or limit == "unlimited"
    if active and not allowed:
        counts = await participation_counts(session, window_id, minutes=minutes)
        allowed = not exhausted(limit, counts.occupied - own)
    if active and allowed:
        if prior is not None:
            if not own and prior.result_ref in (None, "", "pending"):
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
        await settle_marker(session, marker, confirmed=confirmed, uncertain=uncertain, late=False)


async def settle_marker(
    session: AsyncSession, marker: IdempotencyKey, *, confirmed: int, uncertain: bool, late: bool,
) -> None:
    saved = (marker.result_ref or "").removeprefix("partial:")
    previous = int(saved) if saved.isdecimal() else 0
    if confirmed > previous:
        marker.result_ref = f"partial:{confirmed}" if uncertain else str(confirmed)
        if not late and previous == 0:
            marker.created_at = utcnow()
    elif not uncertain and confirmed == previous:
        if confirmed:
            marker.result_ref = str(confirmed)
        else:
            await session.delete(marker)
    elif uncertain and confirmed == previous and confirmed:
        marker.result_ref = f"partial:{confirmed}"
    await session.flush()


async def active_reservation(
    session: AsyncSession, window_id: str, turn_id: str,
) -> IdempotencyKey | None:
    """Serialize late receipts without extending an expired reservation."""
    return await session.scalar(select(IdempotencyKey).where(
        IdempotencyKey.scope == _SCOPE, IdempotencyKey.key == f"{window_id}:{turn_id}",
        IdempotencyKey.created_at >= utcnow() - timedelta(minutes=MAX_MINUTES),
    ).with_for_update().execution_options(populate_existing=True))


async def expire_reservations(session: AsyncSession) -> None:
    # Transport deduplication and reconciliation use permanent operation keys,
    # independent of the longest supported rolling window.
    cutoff = utcnow() - timedelta(minutes=MAX_MINUTES)
    # Keep the start until even the final bubble has aged out of every window.
    recent_tail = select(Message.id).where(
        Message.window_id + ":" + Message.turn_id == IdempotencyKey.key,
        Message.role == "actor", Message.delivery_confirmed_at >= cutoff,
    ).exists()
    await session.execute(delete(IdempotencyKey).where(
        IdempotencyKey.scope == _SCOPE, IdempotencyKey.created_at < cutoff, ~recent_tail,
    ))
