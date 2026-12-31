"""可恢复的直接提醒。私聊短暂合并连发，群内点名单独绑定发送人和原件。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import ColumnElement, and_, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.domains.attention.availability import Availability
from ling.infra.models import AttentionTicketRow, Message, utcnow

__all__ = [
    "BURST_QUIET_MS",
    "LEASE",
    "MAX_ATTEMPTS",
    "MAX_BURST_COUNT",
    "MAX_BURST_WAIT",
    "ClaimedTicket",
    "TicketNote",
    "burst_quiet",
    "claim_due",
    "finish",
    "followup_for",
    "note_inbound",
    "postpone",
    "retry_later",
    "saved_ordinary_kind",
]

logger = logging.getLogger("ling.domains.attention.tickets")

#: 连发合并：从这段的第一条起最多等多久（docs/ATTENTION-DESIGN.md §4.1 私聊初值）。
MAX_BURST_WAIT = timedelta(seconds=3)
#: 连发合并：攒满几条就不再等。
MAX_BURST_COUNT = 4
#: 认领后若运行者停止续租，其他副本最迟在这个间隔后可接手。
LEASE = timedelta(seconds=300)
#: 续跑失败（渠道暂不可用、可重投的处理失败）最多重试几次。
MAX_ATTEMPTS = 5


#: 连发合并：最后一条到达后再等多久（毫秒）。只列异步 IM 渠道。
#:
#: 取值必须与 `kernel/inbound_aggregator.DEFAULT_DEBOUNCE_MS` 里防抖大于 0 的
#: 那几项一致（领域层不能反向依赖 kernel，所以这里各存一份，由
#: `tests/unit/test_attention_tickets_unit.py` 断言两边没有漂开）。
BURST_QUIET_MS: dict[str, int] = {
    "onebot": 1000,
    "qqbot": 1000,
    "wechat": 1000,
}


_ORDINARY_KIND_PREFIX = "ok:"


def saved_ordinary_kind(value: str | None) -> str | None:
    """Unprefixed tickets predate provenance checks and must not narrate old scenes."""
    if value and value.startswith(_ORDINARY_KIND_PREFIX):
        kind = value.removeprefix(_ORDINARY_KIND_PREFIX)
        if kind in {"rest", "resting", "focus", "errand", "asleep"}:
            return kind
    return None


def burst_quiet(channel: str) -> timedelta:
    """最后一条到达后再等多久。"""
    head = (channel or "").split(".", 1)[0]
    return timedelta(milliseconds=int(BURST_QUIET_MS.get(head, 1000)))


@dataclass(frozen=True)
class TicketNote:
    """一次登记的结果（给入站返回值与日志用）。"""

    ticket_id: str
    due_at: datetime
    wait_reason: str
    count: int
    busy_kind: str | None
    message_ids: tuple[str, ...]


@dataclass(frozen=True)
class ClaimedTicket:
    ticket_id: str
    generation: int

    def owns(self, row: AttentionTicketRow, *, now: datetime) -> bool:
        until = _utc(row.lease_until)
        return (
            row.id == self.ticket_id and row.state == "claimed" and row.claim_generation == self.generation
            and until is not None and until > now
        )

    def _active(self, moment: datetime) -> ColumnElement[bool]:
        return and_(
            AttentionTicketRow.id == self.ticket_id,
            AttentionTicketRow.state == "claimed",
            AttentionTicketRow.claim_generation == self.generation,
            AttentionTicketRow.lease_until > moment,
        )

    async def current(self, session: AsyncSession, *, now: datetime | None = None) -> bool:
        """重新查库，避免沿用模型调用前载入的 ORM 对象。"""
        return await session.scalar(
            select(AttentionTicketRow.id).where(self._active(now or utcnow()))
        ) is not None

    async def renew(self, session: AsyncSession, *, now: datetime | None = None) -> bool:
        """只延长仍有效的本次认领，不复活过期票据，也不改变重试次数。"""
        moment = now or utcnow()
        renewed = await session.scalar(
            update(AttentionTicketRow)
            .where(self._active(moment))
            .values(lease_until=func.greatest(AttentionTicketRow.lease_until, moment + LEASE))
            .returning(AttentionTicketRow.id)
        )
        return renewed is not None


def _utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        from datetime import UTC

        return value.replace(tzinfo=UTC)
    return value


async def _lock_window(session: AsyncSession, window_id: str) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"ling-attention-ticket:{window_id}"},
    )


async def _pending_for_window(
    session: AsyncSession, window_id: str, *, exclude: str | None = None
) -> AttentionTicketRow | None:
    query = select(AttentionTicketRow).where(
        AttentionTicketRow.window_id == window_id,
        AttentionTicketRow.group_address.is_(None),
        AttentionTicketRow.state == "pending",
    )
    if exclude is not None:
        query = query.where(AttentionTicketRow.id != exclude)
    return await session.scalar(query.with_for_update())


def _schedule(
    *,
    now: datetime,
    first_at: datetime,
    count: int,
    channel: str,
    window_id: str,
    availability: Availability,
    reply_when_available: bool,
    urgent: bool,
    previous_due: datetime | None,
    previous_reason: str | None,
) -> tuple[datetime, str]:
    """算这张票据的到期时刻与等待原因。纯函数。"""
    if urgent or previous_reason == "urgent":
        due = now if previous_due is None else min(previous_due, now)
        return due, "urgent"
    if count >= MAX_BURST_COUNT:
        burst_due = now
    else:
        burst_due = min(now + burst_quiet(channel), first_at + MAX_BURST_WAIT)
    if reply_when_available and availability.busy:
        return burst_due, "busy"
    return burst_due, "burst"


async def note_inbound(
    session: AsyncSession,
    *,
    actor_id: str,
    window_id: str,
    subject_id: str,
    message_id: str,
    envelope: dict,
    channel: str,
    trusted_instance: dict | None,
    availability: Availability,
    reply_when_available: bool,
    urgent: bool,
    group_address: str | None = None,
    mention_ids: tuple[str, ...] = (),
    now: datetime | None = None,
) -> TicketNote:
    """登记私聊或群内点名。不同群消息分别保留发送人、撤回和回复目标。

    调用方负责：消息已经以 ``attention_state='unseen'`` 落库、平台 id 已记下。
    本函数只 ``flush``，提交由调用方做。
    """
    from ling.infra.security import new_id

    moment = now or utcnow()
    await _lock_window(session, window_id)
    row = None if group_address else await _pending_for_window(session, window_id)
    if row is None:
        row = AttentionTicketRow(
            id=new_id("atk"),
            actor_id=actor_id,
            window_id=window_id,
            subject_id=subject_id,
            message_ids=[*mention_ids, message_id],
            group_address=group_address,
            latest_message_id=message_id,
            envelope=envelope,
            channel=channel,
            trusted_instance=trusted_instance,
            first_at=moment,
            last_at=moment,
            due_at=moment,
            wait_reason="burst",
            state="pending",
            claim_generation=0,
            attempts=0,
            postponed=0,
        )
        session.add(row)
        previous_due: datetime | None = None
        previous_reason: str | None = None
    else:
        previous_due = _utc(row.due_at)
        previous_reason = str(row.wait_reason or "")
        ids = list(row.message_ids or [])
        if message_id not in ids:
            ids.append(message_id)
        row.message_ids = ids
        row.latest_message_id = message_id
        row.envelope = envelope
        row.subject_id = subject_id
        row.channel = channel
        row.trusted_instance = trusted_instance
        row.last_at = moment
        row.wait_context = None
    first_at = _utc(row.first_at) or moment
    due, reason = _schedule(
        now=moment,
        first_at=first_at,
        count=len(row.message_ids or []),
        channel=channel,
        window_id=window_id,
        availability=availability,
        reply_when_available=reply_when_available,
        urgent=urgent,
        previous_due=previous_due,
        previous_reason=previous_reason,
    )
    if group_address:
        due = moment
    row.due_at = due
    row.wait_reason = reason
    # Only the ordinary projection may survive the scene. Old raw labels have
    # no evidence of their source and are never narrated after an upgrade.
    ordinary = availability.ordinary
    row.busy_kind = f"{_ORDINARY_KIND_PREFIX}{ordinary.kind}" if ordinary.busy else None
    row.updated_at = moment
    await session.flush()
    return TicketNote(
        ticket_id=row.id,
        message_ids=tuple(row.message_ids),
        due_at=due,
        wait_reason=reason,
        count=len(row.message_ids or []),
        busy_kind=ordinary.kind if ordinary.busy else None,
    )


def due_tickets(moment: datetime):
    """按会话互斥。过期的处理权先恢复，下一批继续收，不能同时打开两轮。"""
    running = aliased(AttentionTicketRow)
    in_flight = select(running.id).where(
        running.window_id == AttentionTicketRow.window_id, running.state == "claimed",
    ).exists()
    ticket = AttentionTicketRow
    return select(ticket).where(or_(
        (ticket.state == "pending") & (ticket.due_at <= moment) & ~in_flight,
        (ticket.state == "claimed") & (ticket.lease_until <= moment),
    )).order_by((ticket.wait_reason == "urgent").desc(), ticket.due_at, ticket.id)


async def claim_due(
    session: AsyncSession, *, now: datetime | None = None, limit: int = 5, selected: str | None = None,
) -> list[ClaimedTicket]:
    """仅认领已选中的票据。补发、租约恢复仍可直接按原顺序认领。"""
    moment = now or utcnow()
    query = due_tickets(moment)
    if selected:
        query = query.where(AttentionTicketRow.id == selected)
    rows = (await session.scalars(query.limit(limit).with_for_update(skip_locked=True))).all()
    claimed: list[ClaimedTicket] = []
    windows: set[str] = set()
    for row in rows:
        if row.window_id in windows:
            continue
        windows.add(row.window_id)
        row.wait_context = None
        row.state = "claimed"
        row.lease_until = moment + LEASE
        row.claim_generation = int(row.claim_generation or 0) + 1
        row.attempts = int(row.attempts or 0) + 1
        row.updated_at = moment
        claimed.append(ClaimedTicket(row.id, int(row.claim_generation)))
    if rows:
        await session.flush()
    return claimed


async def _owned(
    session: AsyncSession, ticket_id: str, generation: int, *, now: datetime | None = None,
) -> AttentionTicketRow | None:
    row = await session.scalar(
        select(AttentionTicketRow)
        .where(AttentionTicketRow.id == ticket_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None or not ClaimedTicket(ticket_id, generation).owns(row, now=now or utcnow()):
        return None
    return row


async def finish(
    session: AsyncSession,
    ticket_id: str,
    generation: int,
    *,
    state: str = "done",
    error: str | None = None,
    now: datetime | None = None,
) -> bool:
    """终结一张自己持有的票据。代次不符（已被别人重新认领）返回 False。"""
    if state not in {"done", "cancelled"}:
        raise ValueError(f"票据只能终结为 done/cancelled：{state!r}")
    moment = now or utcnow()
    result = await session.execute(
        update(AttentionTicketRow)
        .where(ClaimedTicket(ticket_id, generation)._active(moment))
        .values(
            state=state,
            lease_until=None,
            last_error=(error or None) and str(error)[:200],
            updated_at=moment,
        )
    )
    return bool(getattr(result, "rowcount", 0) == 1)


async def _return_to_pending(
    session: AsyncSession, row: AttentionTicketRow, *, due_at: datetime, now: datetime
) -> AttentionTicketRow:
    """把一张认领中的票据放回待处理；窗口里已有新 pending 就并进去。"""
    await _lock_window(session, row.window_id)
    other = None if row.group_address else await _pending_for_window(session, row.window_id, exclude=row.id)
    if other is None:
        row.state = "pending"
        row.due_at = due_at
        row.lease_until = None
        row.updated_at = now
        await session.flush()
        return row
    # 新票据里是更晚的消息：本票据的消息排在前面，最早时刻取两者较早。
    merged = list(row.message_ids or [])
    for message_id in other.message_ids or []:
        if message_id not in merged:
            merged.append(message_id)
    other.message_ids = merged
    first_other = _utc(other.first_at)
    first_row = _utc(row.first_at)
    if first_row is not None and (first_other is None or first_row < first_other):
        other.first_at = first_row
    other_due = _utc(other.due_at) or due_at
    due_candidates = [other_due, due_at]
    if str(row.wait_reason or "") == "urgent":
        other.wait_reason = "urgent"
        row_due = _utc(row.due_at)
        if row_due is not None:
            due_candidates.append(row_due)
    other.due_at = min(due_candidates)
    other.updated_at = now
    row.state = "cancelled"
    row.lease_until = None
    row.last_error = f"merged_into:{other.id}"
    row.updated_at = now
    await session.flush()
    return other


async def followup_for(
    session: AsyncSession, claim: ClaimedTicket, *, window_id: str, subject_id: str, merge: bool,
    visible: ColumnElement[bool],
) -> AttentionTicketRow | None:
    """查看同窗本人仍可见的补充。未外发时将原批一起交给下一轮。"""
    pending = await session.scalar(select(AttentionTicketRow).where(
        AttentionTicketRow.window_id == window_id,
        AttentionTicketRow.subject_id == subject_id,
        AttentionTicketRow.group_address.is_(None),
        AttentionTicketRow.state == "pending",
    ).execution_options(populate_existing=True))
    if pending is None:
        return None
    usable = await session.scalar(select(Message.id).where(
        Message.id.in_(pending.message_ids), Message.window_id == window_id,
        Message.sender_subject_id == subject_id, Message.role == "user",
        Message.attention_state == "unseen", Message.retracted_at.is_(None), visible,
    ).limit(1))
    if not usable:
        return None
    if not merge:
        return pending
    row = await _owned(session, claim.ticket_id, claim.generation)
    if row is None or row.window_id != window_id or row.subject_id != subject_id:
        return None
    # 沿用下一批的到期时间，连发期间不额外重置等待或失败次数。
    return await _return_to_pending(session, row, due_at=pending.due_at, now=utcnow())


async def postpone_ticket(
    session: AsyncSession,
    ticket_id: str,
    generation: int,
    *,
    due_at: datetime,
    now: datetime | None = None,
    asleep: bool = False,
    wait_context: str | None = None,
) -> AttentionTicketRow | None:
    """复核时仍无法查看，消息保持未读，推迟到 ``due_at`` 再看。"""
    moment = now or utcnow()
    row = await _owned(session, ticket_id, generation, now=moment)
    if row is None:
        return None
    row.postponed = int(row.postponed or 0) + 1
    row.wait_context = wait_context
    if asleep:
        # 更早的紧急来源可能已撤回，或是她排队后才睡着。不要因下一次空闲扫描全量开窗。
        row.wait_reason = "busy"
        row.busy_kind = f"{_ORDINARY_KIND_PREFIX}asleep"
    # 推迟不算失败重试。
    row.attempts = max(0, int(row.attempts or 0) - 1)
    return await _return_to_pending(session, row, due_at=due_at, now=moment)


async def postpone(
    session: AsyncSession, ticket_id: str, generation: int, *, due_at: datetime,
    now: datetime | None = None,
) -> bool:
    return (await postpone_ticket(session, ticket_id, generation, due_at=due_at, now=now)) is not None


async def retry_later(
    session: AsyncSession,
    ticket_id: str,
    generation: int,
    *,
    error: str,
    now: datetime | None = None,
) -> Literal["retry", "merged", "cancelled"] | None:
    """返回实际去向。认领已失效时不改动票据，返回 None。"""
    moment = now or utcnow()
    row = await _owned(session, ticket_id, generation, now=moment)
    if row is None:
        return None
    row.last_error = str(error)[:200]
    attempts = int(row.attempts or 0)
    if attempts >= MAX_ATTEMPTS:
        row.state = "cancelled"
        row.lease_until = None
        row.updated_at = moment
        await session.flush()
        logger.warning("待看票据重试次数用尽，已作废 ticket=%s error=%s", ticket_id, error)
        return "cancelled"
    backoff = timedelta(seconds=min(300, 5 * (2 ** max(0, attempts - 1))))
    pending = await _return_to_pending(session, row, due_at=moment + backoff, now=moment)
    return "retry" if pending.id == ticket_id else "merged"
