"""A comparison authorizes exactly two owner-selected revisions, with no transcript."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_decisions import available_for_grouping
from ling.domains.memory.gist_store import TOPIC
from ling.domains.memory.purge import current_generation
from ling.infra.gist_privacy import available_batch, not_folded
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import OutboxEvent, Subject
from ling.infra.security import new_id


def _readable(subject: str, days: int):
    return select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Gist.muted.is_(False), Batch.subject_id == subject,
        Batch.kind.in_(("live", "history", "archive")), Batch.visibility == "subject_private",
        available_for_grouping(), available_batch(retention_days=days), not_folded(subject, days),
    )


async def candidates(
    db: AsyncSession, subject: str, days: int, key: str, revision: int, query: str, limit: int,
) -> list[dict] | None:
    from ling.domains.memory.gist_library import brief, display_zone

    base = _readable(subject, days)
    anchor = await db.scalar(base.with_only_columns(Batch, maintain_column_froms=True).where(
        Gist.id == key, Batch.version == revision, Batch.kind == "archive",
    ))
    if not anchor:
        return None
    stmt = base.where(
        Batch.window_id == anchor.window_id, Batch.id != anchor.id,
        or_(Batch.kind != "archive",
            Batch.basis["archive_scope"].as_string() == (anchor.basis or {}).get("archive_scope", anchor.id)),
    )
    if query:
        stmt = stmt.where(func.lower(func.concat_ws(" ", Gist.title, Gist.gist)).contains(query.lower(), autoescape=True))
    zone = await display_zone(db, subject)
    rows = await db.execute(stmt.order_by(Gist.mentioned_at.desc(), Gist.id).limit(limit))
    return [{**brief(event, batch, zone), "gist": event.gist} for event, batch in rows]


async def selected(
    db: AsyncSession, subject: str, days: int, pair: dict[str, int],
) -> dict[str, tuple[Gist, Batch]]:
    if len(pair) != 2:
        return {}
    stmt = _readable(subject, days).where(Gist.id.in_(pair)).order_by(
        Gist.mentioned_at, Gist.id,
    ).execution_options(populate_existing=True)
    rows = list((await db.execute(stmt)).tuples())
    if (
        len(rows) != 2 or len({b.id for _, b in rows}) != 2
        or len({b.window_id for _, b in rows}) != 1
        or len({(b.basis or {}).get("archive_scope", b.id) for _, b in rows if b.kind == "archive"}) != 1
        or any(pair[e.id] != b.version for e, b in rows)
    ):
        return {}
    return {f"e{i}": (e, b) for i, (e, b) in enumerate(rows)}


async def submit(
    db: AsyncSession, subject: str, days: int, pair: dict[str, int], model_ref: str,
) -> dict | None:
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    rows = await selected(db, subject, days, pair)
    if not rows:
        return None
    stamp = hashlib.sha256(json.dumps(sorted(pair.items())).encode()).hexdigest()
    prior = await db.scalar(select(Batch.id).where(
        Batch.subject_id == subject, Batch.kind == "period", Batch.basis["archive_review"].as_string() == stamp,
        available_batch(retention_days=days),
    ).limit(1))
    if prior:
        return {"state": "reviewed"}
    generation = await current_generation(db, subject)
    job = await db.scalar(select(OutboxEvent.id).where(
        OutboxEvent.subject_id == subject, OutboxEvent.topic == TOPIC,
        OutboxEvent.forget_generation == generation, OutboxEvent.state.in_(("pending", "in_flight")),
        OutboxEvent.payload["archive_review"].as_string() == stamp,
        OutboxEvent.payload["model_ref"].as_string() == model_ref,
    ).limit(1))
    if not job:
        root = next(b for _, b in rows.values() if b.kind == "archive")
        db.add(OutboxEvent(
            id=new_id("obx"), topic=TOPIC, subject_id=subject, forget_generation=generation,
            payload={"period": root.id, "version": root.version,
                     "archive_review": stamp, "pair": pair, "model_ref": model_ref},
        ))
    return {"state": "pending"}
