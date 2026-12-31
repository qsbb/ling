"""Select one addressed conversation before resuming its normal inbound path."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.attention.service import FAILURE_RETRY_SECONDS, MAX_WINDOWS_PER_TICK
from ling.domains.attention.tickets import LEASE, ClaimedTicket, claim_due, due_tickets
from ling.domains.conversation.service import visible_to_model
from ling.domains.phone.opportunity import Reservation
from ling.infra import group_routing
from ling.infra.db import session_scope
from ling.infra.models import AttentionTicketRow as Ticket
from ling.infra.models import Message, Window, utcnow
from ling.infra.platform_window import split_window_ref
from ling.kernel.access import check_access
from ling.kernel.phone_attention import Offer, prepare_choice, situation
from ling.kernel.visibility import GROUP_VISIBILITY, group_id_from_window_ref
from ling.settings.connector_overrides import current_access_snapshot
from ling.settings.service import ConfigService
from ling.settings.window_policy import runtime_window_snapshot


@dataclass(frozen=True)
class Admission:
    claim: ClaimedTicket
    reservation: Reservation | None = None
    device: str | None = None

    async def finish(self, now: datetime) -> None:
        """Only original messages actually seen in this window count toward the visit."""
        if not self.reservation:
            return
        async with session_scope() as db:
            row = await db.get(Ticket, self.claim.ticket_id)
            if not row or row.claim_generation != self.claim.generation:
                return
            count = await db.scalar(select(func.count()).select_from(Message).where(
                Message.window_id == row.window_id, Message.id.in_(row.message_ids), Message.role == "user",
                Message.seen_at.is_not(None), Message.retracted_at.is_(None), Message.recalled_at.is_(None),
            ))
            await self.reservation.release(db, now, device=self.device, read_count=count or 0, channel=row.channel)


@dataclass(frozen=True)
class Pending:
    ticket_id: str
    latest: str
    window: str
    offer: Offer
    sources: tuple[str, ...]
    route: tuple[str, str | None, str]


async def _pending(db: AsyncSession, row: Ticket, settings: Settings) -> Pending | None:
    """Read only identifiers, visibility and delivery facts. Never preview text, quotes or media."""
    window = await db.get(Window, row.window_id, populate_existing=True)
    if not window or window.actor_id != row.actor_id or window.archived or window.contact_unavailable:
        return None
    if bool(row.group_address) != (window.visibility == GROUP_VISIBILITY) or window.channel != row.channel:
        return None
    trusted = row.trusted_instance
    if trusted and window.trusted_instance_key != (trusted.get("scope"), trusted.get("instance_id")):
        return None
    envelope = row.envelope
    receiver = envelope.get("receiver_account_ref")
    if receiver and window.platform_account_ref and receiver != window.platform_account_ref:
        return None
    source = split_window_ref(envelope.get("window_ref") or "")
    current = split_window_ref(window.platform_reference)
    if source and current and source[1:] != current[1:]:
        return None
    access = await current_access_snapshot(db, settings=settings)
    permission = check_access(
        envelope.get("account_ref"), mode=access.mode, allow_list=access.allow_list,
        group_id=group_id_from_window_ref(window.platform_reference) if row.group_address else None,
        allow_groups=access.allow_groups,
    )
    # An explicit mention in a permitted group can be valid even when ordinary
    # unaddressed speech from this sender cannot start a discussion.
    if not permission.allowed and not (row.group_address and permission.reply_when_addressed):
        return None
    ids = tuple(await db.scalars(select(Message.id).where(
        Message.id.in_(row.message_ids), Message.window_id == row.window_id, Message.role == "user",
        Message.sender_subject_id == row.subject_id, Message.attention_state == "unseen",
        *([group_routing.eligible()] if row.group_address else []),
        Message.retracted_at.is_(None), Message.recalled_at.is_(None), visible_to_model(),
    ).order_by(Message.sequence)))
    if not ids or (row.group_address and ids != tuple(row.message_ids)):
        return None
    if row.group_address:
        for mid in ids:
            if not await group_routing.permitted(db, window.id, source_id=mid):
                return None
    kind = {"at_self": "群里有人 @ 你", "quote_self": "群里有人回复你", "name": "群里有人叫你"}.get(
        row.group_address or "", "私聊",
    )
    return Pending(
        row.id, row.latest_message_id, row.window_id, Offer(kind, len(ids), row.last_at), ids,
        (row.subject_id, window.platform_account_ref, window.platform_reference),
    )


async def _admit(db: AsyncSession, ticket_id: str, now: datetime) -> Admission | None:
    claims = await claim_due(db, now=now, selected=ticket_id)
    return Admission(claims[0]) if claims else None


async def next_admission(app: Any, *, now: datetime | None = None) -> Admission | str | None:
    """A skip/leave parks inputs without claiming them, incrementing retries or marking a read."""
    moment = now or utcnow()
    settings = app.state.settings
    actor = settings.actor_id
    async with session_scope() as db:
        query = due_tickets(moment).where(Ticket.actor_id == actor)
        first = await db.scalar(query.limit(1))
        if not first:
            return None
        if first.wait_reason == "urgent" or first.state == "claimed" or (first.attempts and not first.wait_context):
            return await _admit(db, first.id, moment)
        state = await situation(db, actor, moment)
        turn = state.turn
        if not turn.available(moment, direct=True):
            return None
        rows = (await db.scalars(query.where(
            Ticket.wait_context.is_distinct_from(turn.key),
        ).limit(MAX_WINDOWS_PER_TICK))).all()
        if not rows:
            return None
        cfg = ConfigService(db, app.state.secret_box, test_mode_default=settings.test_mode, persona_id=settings.persona_id)
        effective = await cfg.effective()
        # Explicit instant processing and already-opened retries keep their existing delivery semantics.
        candidates: list[Pending] = []
        for row in rows:
            if row.attempts or row.state == "claimed" or row.wait_reason == "urgent":
                return await _admit(db, row.id, moment)
            if effective.dialogue.direct_inbound_debug or (not row.group_address and not effective.dialogue.reply_when_available):
                return await _admit(db, row.id, moment)
            pending = await _pending(db, row, settings)
            if pending is None:
                row.state, row.last_error = "cancelled", "ticket_source_changed"
                continue
            if row.group_address and not (await runtime_window_snapshot(cfg, row.window_id)).resolved.group_attention_deferred.value:
                return await _admit(db, row.id, moment)
            candidates.append(pending)
        if not candidates:
            return "cancelled"
        continuing = turn.continuing(min(item.offer.latest for item in candidates))
        if not state.options(continuing=continuing):
            # No perceptible/usable device. There has been no subjective decision.
            reason = "sleeping" if state.attention.availability.asleep else "unavailable"
            await _park(db, candidates, turn.key, moment, reason=reason)
            return "postponed"
        if await db.scalar(select(Ticket.id).where(
            Ticket.actor_id == actor, Ticket.state == "claimed", Ticket.lease_until > moment,
        ).limit(1)):
            return None
        if not effective.resolve_profile("life.action").enabled:
            # 用户停用行动判断时，保留原会话的对话判断。模型临时故障仍走重试。
            return await _admit(db, candidates[0].ticket_id, moment)
        job = await prepare_choice(
            db, settings=settings, router=app.state.router, effective=effective, now=moment,
            state=state, direct=True, offers=[item.offer for item in candidates],
        )
        if not job:
            return None
        reservation, request = job
        choice = await request()
        returned = now or utcnow()
        fresh = await situation(db, actor, returned)
        if (fresh.turn.scene != turn.scene or fresh.turn.key != turn.key
                or (await cfg.effective()).revision != effective.revision
                or (choice.observation and not await choice.observation.current(db, returned))):
            await reservation.release(db, returned)
            return None
        if choice.status in {"look", "skip"} and choice.index is not None:
            target = candidates[choice.index]
            row = await db.scalar(query.where(Ticket.id == target.ticket_id).with_for_update(
                skip_locked=True,
            ).execution_options(populate_existing=True))
            if row is None or await _pending(db, row, app.state.settings) != target:
                await reservation.release(db, returned)
                return None
            owner = await reservation.owned(db, returned)
            if not owner:
                return None
            if choice.status == "skip":
                await _park(db, [target], turn.key, returned, reason="skip")
                await reservation.release(db, returned, status="skip")
                return "skipped"
            admitted = await _admit(db, row.id, returned)
            if not admitted:
                await reservation.release(db, returned)
                return None
            expires = returned + LEASE
            owner.opportunity = {**(owner.opportunity or {}), "opening": choice.device, "expires": expires.isoformat()}
            return Admission(admitted.claim, replace(reservation, expires=expires), choice.device)
        if choice.status in {"leave", "later"}:
            if await reservation.release(db, returned, status=choice.status, revisit=choice.revisit):
                # 放下的是这次查看，不只是候选列表第一页。选择期间刚到的提醒保留。
                await db.execute(update(Ticket).where(
                    Ticket.actor_id == actor, Ticket.state == "pending", Ticket.attempts == 0,
                    Ticket.wait_reason != "urgent", Ticket.last_at <= moment, Ticket.due_at <= moment,
                    Ticket.wait_context.is_distinct_from(turn.key),
                ).values(
                    wait_context=turn.key, wait_reason=choice.status, postponed=Ticket.postponed + 1, updated_at=returned,
                ))
                return "postponed"
            return None
        await reservation.release(db, returned, retry_after=timedelta(seconds=FAILURE_RETRY_SECONDS))
        return "retry"


async def _park(
    db: AsyncSession, candidates: list[Pending], key: str, now: datetime, *, reason: str,
) -> None:
    for item in candidates:
        # Don't park a burst that acquired another direct message while deciding.
        await db.execute(update(Ticket).where(
            Ticket.id == item.ticket_id, Ticket.state == "pending", Ticket.latest_message_id == item.latest,
        ).values(wait_context=key, wait_reason=reason, postponed=Ticket.postponed + 1, updated_at=now))
