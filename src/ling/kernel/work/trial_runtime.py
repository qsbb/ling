"""Spend a single trial permission from the existing work loop, without holding locks across inference."""

from datetime import timedelta

from sqlalchemy import delete, or_, select, update

from ling.domains.work import service
from ling.infra.db import session_scope
from ling.infra.models import Message, User, WorkRow, utcnow
from ling.infra.security import SecretBox
from ling.infra.work_trial import WorkTrial
from ling.kernel.behavior import request_behavior
from ling.kernel.life_association import Withdrawn
from ling.kernel.work import boundaries, calls, invitation, trial, trial_text

# Same decision window as creating a private manuscript. A lost claim never makes a second call.
LEASE = timedelta(seconds=90)


async def busy(db, actor, now):
    return await db.scalar(select(WorkTrial.id).where(
        WorkTrial.actor_id == actor, WorkTrial.state == "writing",
        WorkTrial.claimed_at > now - LEASE, WorkTrial.expires_at > now,
    ).limit(1)) is not None


async def _current(db, settings, work, row, now):
    current = work.source.get("invitation")
    if not current or row.expires_at <= now or row.actor_id != settings.actor_id:
        return
    user = await db.get(User, row.owner_id)
    msg = await db.get(Message, row.invitation_id)
    if not user or user.subject_id != row.subject_id or not msg:
        return
    target = (work.id, work.revision, work.progress.get("verified"), current["opportunity"])
    async for edition, parent, _ in invitation.readings(
        db, settings, user, msg.window_id, now, target=target, write=True,
    ):
        view = await trial.exchange(db, settings, user, edition, parent, now, chosen=row.reply_id)
        reply = view.selected(row, now)
        if reply:
            return view, reply


async def _claim(db, settings, now, *, ready=True):
    actor = settings.actor_id
    owned = WorkTrial.actor_id == actor
    # A covered or idle reading should not need a model call or a new periodic job.
    if not await db.scalar(select(WorkTrial.id).where(owned, or_(
        WorkTrial.state.in_(trial.ACTIVE), WorkTrial.expires_at <= now,
    )).limit(1)):
        return
    await service.serialize(db, actor)
    await db.execute(delete(WorkTrial).where(owned, WorkTrial.expires_at <= now))
    await db.execute(update(WorkTrial).where(
        owned, WorkTrial.state == "writing", WorkTrial.claimed_at <= now - LEASE,
    ).values(state="interrupted", finished_at=now))
    if not ready or await busy(db, actor, now) or await calls.busy(db, actor, now):
        return
    if await db.scalar(select(WorkRow.id).where(
        WorkRow.actor_id == actor, WorkRow.state == "thinking", WorkRow.wake_at > now,
    ).limit(1)):
        return
    candidate = (await db.execute(select(WorkRow, WorkTrial).join(
        WorkTrial, WorkTrial.work_id == WorkRow.id,
    ).where(owned, WorkTrial.state == "pending").order_by(
        WorkTrial.created_at, WorkTrial.id,
    ).with_for_update(of=WorkRow, skip_locked=True).limit(1))).first()
    if not candidate:
        return
    work, row = candidate
    current = await _current(db, settings, work, row, now)
    if not current:
        row.state, row.finished_at = "changed", now
        return
    if await boundaries.attention(db, actor, now) is None:
        return
    view, reply = current
    parts = view.parts(reply)
    observation = {
        "你的角色": view.persona, "原定稿": view.body, "读者写的话": parts["comment"],
        **({"读者引用的原文": parts["quote"]} if "quote" in parts else {}),
    }
    row.state, row.claimed_at = "writing", now
    return row.work_id, row.id, view.cfg, observation


async def _active(db, settings, work_id, ident, now):
    work = await db.get(WorkRow, work_id, with_for_update=True)
    row = await db.get(WorkTrial, work_id)
    if (not work or not row or row.id != ident or row.state != "writing"
            or row.actor_id != settings.actor_id or row.claimed_at + LEASE <= now):
        return None, None
    current = await _current(db, settings, work, row, now)
    return row, current


async def advance(settings, router, *, clock=utcnow):
    async with session_scope() as db:
        claim = await _claim(db, settings, clock(), ready=router is not None)
    if not claim:
        return False
    work_id, ident, cfg, observation = claim

    async def recheck():
        async with session_scope() as db:
            row, current = await _active(db, settings, work_id, ident, clock())
            if not current or min(row.expires_at, row.claimed_at + LEASE) <= clock():
                raise Withdrawn

    try:
        # The router rechecks after queueing. An immediate request can also
        # cross the deadline while the claim transaction is committing.
        await recheck()
        response = await request_behavior(
            router, cfg, prompt=trial_text.PROMPT, observation=observation, profile="life.action",
            # An edit can contain both 16,000-character versions and its JSON envelope.
            require_stop=True, timeout=60, limit=40000, recheck_authorization=recheck,
        )
    except Withdrawn:
        response = {}
    async with session_scope() as db:
        row, current = await _active(db, settings, work_id, ident, clock())
        if row:
            row.finished_at = clock()
            if not current or row.expires_at <= row.finished_at:
                row.state = "changed"
            elif not response:
                row.state = "failed"
            else:
                try:
                    trial_text.accept(SecretBox(settings), row, current[0].body, response)
                except ValueError:
                    row.state = "invalid"
    return True
