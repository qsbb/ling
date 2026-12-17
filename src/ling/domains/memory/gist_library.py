"""Owner-facing projections. The index never serializes evidence or text from a turn."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import any_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.experience import has_forward_preview
from ling.domains.memory.gist_decisions import blocked_for_rebuild
from ling.domains.memory.gist_store import TOPIC, enqueue, schedule
from ling.domains.memory.purge import has_open_purge
from ling.infra.gist_privacy import PRIVATE, available_batch, not_folded
from ling.infra.memory_privacy import active_message
from ling.infra.models import MemoryEpisode, Message, OutboxEvent, Subject, Window, utcnow
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.ports.config import MemoryPolicy


def visible(subject: str, policy: MemoryPolicy, *, ready: bool = True) -> tuple:
    return (
        Batch.subject_id == subject, available_batch(ready=ready, retention_days=policy.max_retention_days),
        Batch.last_at > utcnow() - timedelta(days=policy.max_retention_days),
    )


def brief(item: Gist, batch: Batch) -> dict:
    return {
        "id": item.id, "title": item.title, "revision": batch.version, "kind": batch.kind,
        "visibility": batch.visibility, "mentioned_at": item.mentioned_at.isoformat(),
        "since": (batch.basis or {}).get("since"), "relation": item.evidence.get("relationship"),
        "muted": item.muted, "edited": item.edited, "source_count": len(references(item)),
    }


async def page(
    db: AsyncSession, subject: str, policy: MemoryPolicy, *, limit: int, offset: int, query: str = "",
    start: datetime | None = None, end: datetime | None = None,
) -> dict:
    if policy.gist_mode != "active":
        return {"items": [], "total": 0, "offset": offset, "limit": limit, "has_more": False, "pending": 0}
    stmt = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        *visible(subject, policy), not_folded(subject, policy.max_retention_days),
    )
    if query:
        stmt = stmt.where(func.lower(func.concat_ws(" ", Gist.title, Gist.gist)).contains(
            query.lower(), autoescape=True,
        ))
    if start:
        stmt = stmt.where(Gist.mentioned_at >= start)
    if end:
        stmt = stmt.where(Gist.mentioned_at < end)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    result = await db.execute(stmt.order_by(Gist.mentioned_at.desc(), Gist.id).limit(limit).offset(offset))
    items = [brief(item, batch) for item, batch in result]
    pending = await db.scalar(select(func.count()).select_from(Batch).where(
        *visible(subject, policy, ready=False), Batch.processed < Batch.version,
    ))
    return {
        "items": items, "total": total, "offset": offset, "limit": limit,
        "has_more": offset + len(items) < total, "pending": pending,
    }


async def graph_page(
    db: AsyncSession, subject: str, policy: MemoryPolicy, *, limit: int, offset: int,
    start: datetime | None, end: datetime | None, part: str | None,
) -> dict:
    state = "purging" if await has_open_purge(db, subject_id=subject) else "ready"
    if part == "themes":
        return {"part": part, "state": state, "themes": [], "total_themes": 0}
    data = await page(db, subject, policy, limit=limit, offset=offset, start=start, end=end)
    events = [{
        "id": f"{item['id']}-r{item['revision']}", "node_type": "event", "summary": item["title"],
        "summary_origin": "gist", "source_visibility": item["visibility"], "source_window_id": None,
        "occurred_start": item["mentioned_at"], "occurred_end": item["mentioned_at"],
        "source_event_ids": [], "source_ids": [], "source_count": item["source_count"], "confidence": None,
    } for item in data["items"]]
    result = {
        "graph_version": "gist-v1", "pending": data["pending"], "generated_at": None, "events": events,
        "gist_mode": policy.gist_mode, "gist_processing": policy.can_consolidate,
        "total_events": data["total"], "limit": limit, "offset": offset, "has_more": data["has_more"],
        "state": state,
    }
    if part == "events":
        return {"part": part, **result}
    return {**result, "themes": [], "total_themes": 0, "unclustered_event_ids": [e["id"] for e in events]}


async def find(
    db: AsyncSession, subject: str, policy: MemoryPolicy, key: str, *, lock: bool = False,
) -> tuple[Gist, Batch] | None:
    if policy.gist_mode != "active":
        return None
    stmt = select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Gist.id == key, *visible(subject, policy),
    )
    if lock:
        await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).first()
    return (row[0], row[1]) if row else None


async def related_events(
    db: AsyncSession, subject: str, policy: MemoryPolicy, item: Gist, batch: Batch,
) -> list[dict]:
    """Open the underlying experiences only on an authorized period detail view."""
    ids = item.evidence.get("events") if batch.kind == "period" else None
    if not ids:
        return []
    parents = (batch.basis or {}).get("parents", {})
    rows = await db.execute(select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Gist.id.in_(ids), Batch.id.in_(parents), Batch.kind.in_(("live", "history")),
        Batch.window_id == batch.window_id, *visible(subject, policy),
    ).order_by(Gist.mentioned_at, Gist.id))
    return [
        brief(event, parent) for event, parent in rows if parents.get(parent.id) == parent.version
    ]


def references(item: Gist) -> list[str]:
    return list(dict.fromkeys(
        [mid for refs in item.evidence["gist"] for mid in refs]
        + item.evidence["title"] + item.evidence["detail"]
    ))


async def prepare_history(db: AsyncSession, subject: str, policy: MemoryPolicy) -> int:
    """Opt-in, one bounded page of retained, attributable utterances. Never trust summaries."""
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    if await has_open_purge(db, subject_id=subject):
        return 0
    rows = (await db.execute(
        select(Message, Window).join(Window, Window.id == Message.window_id).join(
            MemoryEpisode, MemoryEpisode.source_message_id == Message.id,
        ).where(
            Window.subject_id == subject, Window.visibility.in_(PRIVATE), Window.archived.is_(False),
            Window.recovery_owner_subject_id.is_(None), Message.role == "user", active_message(),
            Message.recovery_record_only.is_(False), Message.created_at > utcnow() - timedelta(
                days=policy.max_retention_days,
            ),
            MemoryEpisode.subject_id == subject, MemoryEpisode.window_id == Window.id,
            MemoryEpisode.turn_id == Message.turn_id, MemoryEpisode.archived_at.is_(None),
            MemoryEpisode.source_visibility == Window.visibility,
            ~blocked_for_rebuild(subject),
            ~select(Batch.id).where(
                Batch.subject_id == subject, Message.id == any_(Batch.message_ids),
            ).correlate(Message).exists(),
        ).order_by(Message.created_at.desc(), Message.id).limit(32)
    )).all()
    count = 0
    for message, window in reversed(rows):
        if not await has_forward_preview(db, window, message) and await schedule(
            db, window=window, subject_id=subject, source=message, reply=None, policy=policy, historical=True,
        ):
            count += 1
    return count


async def retry_pending(db: AsyncSession, subject: str, policy: MemoryPolicy) -> int:
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    running = select(OutboxEvent.id).where(
        OutboxEvent.subject_id == subject, OutboxEvent.topic == TOPIC,
        OutboxEvent.state.in_(("pending", "in_flight")),
        OutboxEvent.payload["batch_id"].as_string() == Batch.id,
        OutboxEvent.payload["version"].as_integer() == Batch.version,
    ).correlate(Batch).exists()
    batches = list(await db.scalars(select(Batch).where(
        *visible(subject, policy, ready=False), Batch.version > Batch.processed, ~running,
    ).order_by(Batch.updated_at).limit(32).with_for_update()))
    for batch in batches:
        await enqueue(db, batch)
    return len(batches)
