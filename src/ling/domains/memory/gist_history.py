"""Restartable private history scan. An original can have many indexes but one cursor."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory import archive_gists
from ling.domains.memory.gist_decisions import blocked_for_rebuild
from ling.domains.memory.gist_store import MAX_SOURCE_LENGTH, TOPIC, schedule_history_page
from ling.domains.memory.purge import current_generation, has_open_purge
from ling.infra.gist_privacy import PRIVATE
from ling.infra.memory_privacy import active_message
from ling.infra.models import (
    MemoryEpisode,
    Message,
    MessageAttachment,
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


async def _candidates(db: AsyncSession, subject: str, policy: MemoryPolicy, through: datetime):
    """Resolve ownership before counting or paging. Only count exclusions in readable windows."""
    from ling.domains.memory.recall import platform_proof

    private = (
        Window.subject_id == subject, Window.visibility.in_(PRIVATE), Window.archived.is_(False),
        Window.recovery_owner_subject_id.is_(None),
    )
    origins = await db.scalars(select(Window).where(*private, Window.channel != "web"))
    proven = [window.id for window in origins if await platform_proof(db, window, subject) is not None]
    indexed = select(MemoryEpisode.id).where(
        MemoryEpisode.subject_id == subject, MemoryEpisode.source_message_id == Message.id,
        MemoryEpisode.window_id == Message.window_id, MemoryEpisode.turn_id == Message.turn_id,
        MemoryEpisode.archived_at.is_(None), MemoryEpisode.source_visibility == Window.visibility,
    ).correlate(Message, Window).exists()
    forward = select(MessageAttachment.id).where(
        MessageAttachment.message_id == Message.id, MessageAttachment.window_id == Window.id,
        MessageAttachment.actor_id == Window.actor_id, MessageAttachment.kind == "forward",
    ).correlate(Message, Window).exists()
    covered = select(Batch.id).where(
        Batch.subject_id == subject, Batch.message_ids.contains(array([Message.id])),
    ).correlate(Message).exists()
    reason = case(
        (or_(Message.origin != "user_statement", func.cardinality(Message.context_sources) > 0), "indirect"),
        (and_(Window.channel == "onebot", Message.text.contains("[合并转发记录"), forward), "forward"),
        (or_(func.length(Message.text) > MAX_SOURCE_LENGTH, func.btrim(Message.text) == ""), "length"),
        (~indexed, "no_index"),
        else_="eligible",
    )
    stmt = select(Message, Window).join(Window, Window.id == Message.window_id).where(
        *private, or_(Window.channel == "web", Window.id.in_(proven)),
        Message.role == "user", active_message(), Message.recovery_record_only.is_(False),
        or_(Message.sender_subject_id == subject, Message.sender_subject_id.is_(None)),
        Message.created_at <= through, Message.created_at > utcnow() - timedelta(days=policy.max_retention_days),
        ~covered, ~blocked_for_rebuild(subject),
    )
    return stmt, reason


async def eligible(db: AsyncSession, subject: str, policy: MemoryPolicy, through: datetime):
    stmt, reason = await _candidates(db, subject, policy, through)
    return stmt.where(reason == "eligible")


def status(row: Sweep | None) -> dict:
    if row is None:
        return {"state": "idle", "queued": 0, "skipped": 0}
    return {
        "state": row.state, "queued": row.queued, "skipped": row.skipped, "run": row.run_id,
        "scope": (row.selection or {}).get("scope", "messages"),
        "projected": (row.selection or {}).get("projected", 0),
    }


async def _available(db: AsyncSession, subject: str) -> bool:
    access = await db.get(SessionPolicyRow, subject, populate_existing=True)
    if access and access.mode == "sealed":
        return False
    owner = await db.get(Subject, subject, populate_existing=True)
    return bool(owner and not owner.merged_into) and not await has_open_purge(db, subject_id=subject)


async def preview(
    db: AsyncSession, subject: str, policy: MemoryPolicy, window_id: str | None = None,
    *, model: dict[str, str] | None = None,
) -> dict:
    result = status(await db.get(Sweep, subject))
    if not await _available(db, subject):
        return {**status(None), "eligible": 0, "excluded": {}}
    stmt, reason = await _candidates(db, subject, policy, utcnow())
    records = stmt.with_only_columns(reason.label("reason"), maintain_column_froms=True).subquery()
    rows = await db.execute(select(records.c.reason, func.count()).group_by(records.c.reason))
    counts = {reason: count for reason, count in rows}
    imports = await archive_gists.preview(db, subject, policy, window_id, model_ref=model["model_ref"] if model else None)
    imports["model"] = model
    result["imports"] = imports
    result["messages"] = counts.pop("eligible", 0)
    result["eligible"] = result["messages"] + imports["eligible"]
    result["excluded"] = counts
    return result


async def interrupted(db: AsyncSession, subject: str, generation: int) -> str | None:
    """An active scan with no worker for its current page needs a new step."""
    active = select(OutboxEvent.id).where(
        OutboxEvent.subject_id == subject, OutboxEvent.topic == TOPIC,
        OutboxEvent.forget_generation == generation, OutboxEvent.state.in_(("pending", "in_flight")),
        OutboxEvent.payload["sweep"].as_string() == Sweep.run_id,
        OutboxEvent.payload["step"].as_integer() == Sweep.step,
    ).correlate(Sweep).exists()
    run = await db.scalar(select(Sweep.run_id).where(
        Sweep.subject_id == subject, Sweep.state == "running", ~active,
    ))
    return run if run and await _available(db, subject) else None


async def _queue(db: AsyncSession, row: Sweep) -> None:
    db.add(OutboxEvent(
        id=new_id("obx"), topic=TOPIC, subject_id=row.subject_id,
        forget_generation=await current_generation(db, row.subject_id),
        payload={"sweep": row.run_id, "step": row.step},
        available_at=utcnow() + timedelta(seconds=5),
    ))


async def control(
    db: AsyncSession, subject: str, action: str, run: str | None,
    *, scope: str = "all", window_id: str | None = None, model_ref: str | None = None,
    scope_ref: str | None = None, policy: MemoryPolicy | None = None,
) -> dict | None:
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    row = await db.get(Sweep, subject, with_for_update=True)
    if action == "start":
        if not await _available(db, subject):
            return None
        if row and row.state in {"running", "paused"}:
            return status(row)
        dest = None
        if scope != "messages":
            dest = archive_gists.choose(await archive_gists.destinations(db, subject), window_id)
            if not dest and (window_id or scope == "imports"):
                return None
        approved: list[str] = []
        if model_ref:
            if not dest or not policy:
                return None
            digest, approved, _ = await archive_gists.model_scope(db, subject, policy, dest, model_ref)
            if not approved or digest != scope_ref:
                return None
        if row is None:
            row = Sweep(subject_id=subject)
            db.add(row)
        row.run_id, row.state, row.through = new_id("scan"), "running", utcnow()
        row.selection = {
            "scope": scope, "window": dest.window.id if dest else None,
            "stamp": dest.stamp if dest else None, "projected": 0,
            "model_ref": model_ref, "approved": approved,
        }
        row.cursor_at = row.cursor_id = None
        row.step = row.queued = row.skipped = 0
    elif not row or run != row.run_id or row.state not in {"running", "paused"}:
        return None
    else:
        row.step += 1
        row.state = {"resume": "running", "pause": "paused", "cancel": "cancelled"}[action]
        if row.state == "cancelled":
            row.selection = {**(row.selection or {}), "approved": []}
    if row.state == "running":
        await _queue(db, row)
    return status(row)


async def advance(db: AsyncSession, payload: dict, policy: MemoryPolicy) -> int | None:
    subject = await db.scalar(select(Sweep.subject_id).where(Sweep.run_id == payload["sweep"]))
    if not subject:
        return None
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    row = await db.get(Sweep, subject, with_for_update=True, populate_existing=True)
    if not row or row.state != "running" or row.run_id != payload["sweep"] or row.step != payload.get("step"):
        return None
    if not policy.can_consolidate or not await _available(db, subject):
        row.state = "paused"
        return None
    selection = row.selection or {}
    if selection.get("scope") == "imports" or selection.get("messages_done"):
        return await _advance_imports(db, row, policy)
    query = await eligible(db, subject, policy, row.through)
    if row.cursor_at is not None:
        query = query.where(tuple_(Message.created_at, Message.id) > (row.cursor_at, row.cursor_id))
    page = (await db.execute(query.order_by(Message.created_at, Message.id).limit(PAGE + 1))).all()
    current = page[:PAGE]
    added = 0
    if current:
        added = await schedule_history_page(
            db, rows=((msg, window) for msg, window in current), subject_id=subject, policy=policy,
        )
        row.queued += added
        row.skipped += len(current) - added
        last = current[-1][0]
        row.cursor_at, row.cursor_id = last.created_at, last.id
    if len(page) <= PAGE and selection.get("window"):
        row.selection = {**selection, "messages_done": True}
        return added + await _advance_imports(db, row, policy)
    row.step += 1
    if len(page) <= PAGE:
        row.state = "complete"
    else:
        await _queue(db, row)
    return added


async def _advance_imports(db: AsyncSession, row: Sweep, policy: MemoryPolicy) -> int:
    selection = row.selection or {}
    dest = archive_gists.choose(await archive_gists.destinations(db, row.subject_id), selection.get("window"))
    if not dest or dest.stamp != selection.get("stamp"):
        # Revoked sources no longer belong in this scan. A new grant needs a fresh selection.
        row.state = "complete"
        row.selection = {**selection, "approved": []}
        return 0
    count, pending, more = await archive_gists.project(
        db, row.subject_id, dest, policy, through=row.through, limit=PAGE,
        model_ref=selection.get("model_ref"), approved=selection.get("approved"),
    )
    row.step += 1
    row.queued += pending
    row.selection = {
        **selection, "projected": selection.get("projected", 0) + count,
        "approved": selection.get("approved", []) if more else [],
    }
    if more:
        await _queue(db, row)
    else:
        row.state = "complete"
    return count + pending
