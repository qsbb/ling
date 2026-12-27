"""Surface interrupted private work without exposing job payloads or reviving stale versions."""

from __future__ import annotations

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory import gist_history
from ling.domains.memory.gist_store import TOPIC, enqueue
from ling.domains.memory.purge import current_generation
from ling.infra.gist_privacy import available_batch
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import OutboxEvent as Job
from ling.infra.models import Subject, utcnow
from ling.ports.config import MemoryPolicy

_ACTIVE = ("pending", "in_flight")
_PAGE = 32


def _unfinished(subject: str, days: int) -> tuple:
    return (
        Batch.subject_id == subject, Batch.version > Batch.processed, Batch.sealed.is_(False),
        Batch.kind.in_(("live", "history", "archive")), available_batch(ready=False, retention_days=days),
    )


def _current(subject: str, generation: int) -> tuple:
    return Job.subject_id == subject, Job.topic == TOPIC, Job.forget_generation == generation


def _running(subject: str, generation: int) -> ColumnElement[bool]:
    return select(Job.id).where(
        *_current(subject, generation), Job.state.in_(_ACTIVE),
        Job.payload["batch_id"].as_string() == Batch.id, Job.payload["version"].as_integer() == Batch.version,
    ).correlate(Batch).exists()


def _interrupted_periods(subject: str, generation: int, days: int):
    # A single period task considers the whole window. A successful later
    # pass, another claim or a newer parent revision makes the failure stale.
    jobs = select(
        Job.id, Job.state,
        func.row_number().over(
            partition_by=Batch.window_id, order_by=(Job.created_at.desc(), Job.id.desc()),
        ).label("position"),
        func.bool_or(Job.state.in_(_ACTIVE)).over(partition_by=Batch.window_id).label("busy"),
    ).join_from(Job, Batch, Job.payload["period"].as_string() == Batch.id).where(
        *_current(subject, generation), Job.payload["version"].as_integer() == Batch.version,
        Batch.subject_id == subject, Batch.kind.in_(("live", "history")),
        available_batch(retention_days=days),
    ).subquery()
    return select(jobs.c.id).where(jobs.c.position == 1, jobs.c.state == "dead", ~jobs.c.busy)


async def summary(db: AsyncSession, subject: str, policy: MemoryPolicy) -> dict[str, int | None]:
    generation = await current_generation(db, subject)
    days = policy.max_retention_days
    # Measure the wait of the current revision, not the age of the conversation.
    # Material that is no longer readable must not affect even the oldest wait.
    pending, interrupted, oldest = (await db.execute(select(
        func.count(), func.count().filter(~_running(subject, generation)), func.min(Batch.updated_at),
    ).select_from(Batch).where(*_unfinished(subject, days)))).one()
    periods = await db.scalar(select(func.count()).select_from(
        _interrupted_periods(subject, generation, days).subquery(),
    ))
    scan = await gist_history.interrupted(db, subject, generation)
    return {
        "pending": pending, "retryable": interrupted + (periods or 0) + int(scan is not None),
        "oldest_pending_seconds": max(0, int((utcnow() - oldest).total_seconds())) if oldest else None,
    }


async def retry_pending(db: AsyncSession, subject: str, policy: MemoryPolicy) -> int:
    if not policy.can_consolidate:
        return 0
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    generation = await current_generation(db, subject)
    days = policy.max_retention_days
    scan = await gist_history.interrupted(db, subject, generation)
    if scan is not None:
        await gist_history.control(db, subject, "resume", scan)
    # Match the worker's dead-letter transition, scoped to this owner and
    # the latest valid period per window. Never reset an in-flight attempt.
    revived = list(await db.scalars(update(Job).where(
        Job.id.in_(_interrupted_periods(subject, generation, days).limit(_PAGE)),
        Job.state == "dead",
    ).values(state="pending", attempts=0, available_at=utcnow()).returning(Job.id).execution_options(
        synchronize_session=False,
    )))
    batches = list(await db.scalars(select(Batch).where(
        *_unfinished(subject, days), ~_running(subject, generation),
    ).order_by(Batch.updated_at, Batch.id).limit(_PAGE).with_for_update()))
    for batch in batches:
        await enqueue(db, batch)
    return len(batches) + len(revived) + int(scan is not None)
