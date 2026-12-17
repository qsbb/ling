"""Restartable private history scan. An original can have many indexes but one cursor."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import any_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.experience import has_forward_preview
from ling.domains.memory.gist_decisions import blocked_for_rebuild
from ling.domains.memory.gist_store import TOPIC, schedule
from ling.domains.memory.purge import current_generation, has_open_purge
from ling.infra.gist_privacy import PRIVATE
from ling.infra.memory_privacy import active_message
from ling.infra.models import (
    MemoryEpisode,
    Message,
    OutboxEvent,
    SessionPolicyRow,
    Subject,
    Window,
    utcnow,
)
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import MemoryGistSweep as Sweep
from ling.infra.security import new_id
from ling.ports.config import MemoryPolicy

PAGE = 32


def _eligible(subject: str, policy: MemoryPolicy, through: datetime):
    episode = select(MemoryEpisode.id).where(
        MemoryEpisode.subject_id == subject, MemoryEpisode.source_message_id == Message.id,
        MemoryEpisode.window_id == Message.window_id, MemoryEpisode.turn_id == Message.turn_id,
        MemoryEpisode.archived_at.is_(None), MemoryEpisode.source_visibility == Window.visibility,
    ).correlate(Message, Window).exists()
    covered = select(Batch.id).where(
        Batch.subject_id == subject, Message.id == any_(Batch.message_ids),
    ).correlate(Message).exists()
    return select(Message, Window).join(Window, Window.id == Message.window_id).where(
        Window.subject_id == subject, Window.visibility.in_(PRIVATE), Window.archived.is_(False),
        Window.recovery_owner_subject_id.is_(None), Message.role == "user", active_message(),
        Message.recovery_record_only.is_(False), Message.created_at <= through,
        Message.created_at > utcnow() - timedelta(days=policy.max_retention_days), episode, ~covered,
        ~blocked_for_rebuild(subject),
    )


def status(row: Sweep | None) -> dict:
    if row is None:
        return {"state": "idle", "queued": 0, "skipped": 0}
    return {"state": row.state, "queued": row.queued, "skipped": row.skipped, "run": row.run_id}


async def _available(db: AsyncSession, subject: str) -> bool:
    access = await db.get(SessionPolicyRow, subject, populate_existing=True)
    return not (access and access.mode == "sealed") and not await has_open_purge(db, subject_id=subject)


async def preview(db: AsyncSession, subject: str, policy: MemoryPolicy) -> dict:
    result = status(await db.get(Sweep, subject))
    enabled = await _available(db, subject)
    result["eligible"] = (
        await db.scalar(select(func.count()).select_from(_eligible(subject, policy, utcnow()).subquery()))
        if enabled else 0
    )
    return result


async def _queue(db: AsyncSession, row: Sweep) -> None:
    db.add(OutboxEvent(
        id=new_id("obx"), topic=TOPIC, subject_id=row.subject_id,
        forget_generation=await current_generation(db, row.subject_id),
        payload={"sweep": row.run_id, "step": row.step},
        available_at=utcnow() + timedelta(seconds=5),
    ))


async def control(
    db: AsyncSession, subject: str, action: str, run: str | None,
) -> dict | None:
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    row = await db.get(Sweep, subject, with_for_update=True)
    if action == "start":
        if not await _available(db, subject):
            return None
        if row and row.state in {"running", "paused"}:
            return status(row)
        if row is None:
            row = Sweep(subject_id=subject)
            db.add(row)
        row.run_id, row.state, row.through = new_id("scan"), "running", utcnow()
        row.cursor_at = row.cursor_id = None
        row.step = row.queued = row.skipped = 0
    elif not row or run != row.run_id or row.state not in {"running", "paused"}:
        return None
    else:
        row.step += 1
        row.state = {"resume": "running", "pause": "paused", "cancel": "cancelled"}[action]
    if row.state == "running":
        await _queue(db, row)
    return status(row)


async def advance(db: AsyncSession, payload: dict, policy: MemoryPolicy) -> None:
    subject = await db.scalar(select(Sweep.subject_id).where(Sweep.run_id == payload["sweep"]))
    if not subject:
        return
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    row = await db.get(Sweep, subject, with_for_update=True, populate_existing=True)
    if not row or row.state != "running" or row.run_id != payload["sweep"] or row.step != payload.get("step"):
        return
    if not policy.can_consolidate or not await _available(db, subject):
        row.state = "paused"
        return
    query = _eligible(subject, policy, row.through)
    if row.cursor_at is not None:
        query = query.where(tuple_(Message.created_at, Message.id) > (row.cursor_at, row.cursor_id))
    page = (await db.execute(query.order_by(Message.created_at, Message.id).limit(PAGE + 1))).all()
    for original, window in page[:PAGE]:
        if not await has_forward_preview(db, window, original) and await schedule(
            db, window=window, subject_id=subject, source=original, reply=None, policy=policy, historical=True,
        ):
            row.queued += 1
        else:
            row.skipped += 1
        row.cursor_at, row.cursor_id = original.created_at, original.id
    row.step += 1
    if len(page) <= PAGE:
        row.state = "complete"
    else:
        await _queue(db, row)
