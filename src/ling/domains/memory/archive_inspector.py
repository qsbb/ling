"""Trace one saved summary to its experiences and allow a one-record backfill."""

from __future__ import annotations

import hashlib
import json

from sqlalchemy import cast, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory import archive_gists as archives
from ling.domains.memory import gist_library
from ling.domains.memory.gist_store import MAX_SOURCE_LENGTH, TOPIC
from ling.domains.memory.purge import current_generation, has_open_purge
from ling.infra.gist_privacy import available_batch, not_folded
from ling.infra.models import MemoryGist as Gist
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.models import MemoryRow, OutboxEvent, Subject, utcnow
from ling.ports.config import MemoryPolicy


async def _entries(db: AsyncSession, subject: str, policy: MemoryPolicy, key: str) -> list[dict]:
    # A period may have used several stories to decide which ones to combine.
    # Include only the resulting items that actually cite this record.
    if policy.gist_mode != "active":
        return []
    zone = await gist_library.display_zone(db, subject)
    rows = await db.execute(select(Gist, Batch).join(Batch, Batch.id == Gist.batch_id).where(
        Batch.import_ids.contains([key]), *gist_library.visible(subject, policy),
        not_folded(subject, policy.max_retention_days),
    ).order_by(Gist.mentioned_at.desc(), Gist.id))
    return [
        gist_library.brief(gist, parent, zone) for gist, parent in rows
        if key in gist_library.references(gist)
    ]


def _scope(row: MemoryRow, dest: archives.Destination, model_ref: str | None) -> str:
    return hashlib.sha256(json.dumps([
        row.subject_id, row.id, archives.source_revision(row), dest.stamp, model_ref,
    ]).encode()).hexdigest()


async def inspect(
    db: AsyncSession, subject: str, policy: MemoryPolicy, key: str, window_id: str | None,
    model: dict[str, str] | None,
) -> dict | None:
    row = await db.scalar(archives.candidates(subject, policy, utcnow()).where(MemoryRow.id == key))
    if not row or await has_open_purge(db, subject_id=subject):
        return None
    result: dict = {"gist_mode": policy.gist_mode, "items": [], "windows": [], "window_id": None}
    if policy.gist_mode not in {"active", "shadow"}:
        return {**result, "state": "disabled"}
    source = row.import_source or {}
    options = await archives.destinations(
        db, subject, actor=source.get("target_actor"), persona=source.get("target_persona"),
    )
    previous = await db.scalar(select(Batch).where(
        Batch.kind == "archive", Batch.subject_id == subject, Batch.import_ids.contains([key]),
        available_batch(ready=False, retention_days=policy.max_retention_days),
    ))
    pinned = previous.window_id if previous else source.get("target_window")
    if pinned:
        options = [d for d in options if d.window.id == pinned]
    dest = archives.choose(options, window_id)
    if window_id and not dest:
        return None
    if not options:
        return {**result, "state": "unavailable"}
    result["windows"] = [d.public() for d in options]
    result["window_id"] = dest.window.id if dest else None
    if previous and previous.processed == previous.version:
        return {**result, "state": "processed", "items": await _entries(db, subject, policy, key)}
    if not policy.can_consolidate:
        return {**result, "state": "paused"}
    if not dest:
        return {**result, "state": "choose"}
    ref = model["model_ref"] if model else None
    if await db.scalar(select(MemoryRow.id).where(
        MemoryRow.id == key, archives.is_covered(subject, dest, ref),
    )):
        if previous:
            return {**result, "state": "pending", "cursor": (previous.basis or {}).get("cursor", 0),
                    "characters": len(row.text)}
        return {**result, "state": "unavailable"}
    if await db.scalar(select(OutboxEvent.id).where(
        OutboxEvent.topic == TOPIC, OutboxEvent.subject_id == subject,
        OutboxEvent.forget_generation == await current_generation(db, subject),
        OutboxEvent.state.in_(("pending", "in_flight")),
        OutboxEvent.payload["stamp"].as_string() == dest.stamp,
        cast(OutboxEvent.payload["imports"], JSONB).contains([key]),
    ).limit(1)):
        return {**result, "state": "queued"}
    long = len(row.text) > archives.MAX_SUMMARY
    digest = _scope(row, dest, ref if long else None)
    return {
        **result, "state": "needs_model" if long else "ready", "characters": len(row.text),
        "scope_ref": digest, "model": model if long else None, "section_length": MAX_SOURCE_LENGTH,
    }


async def project_one(
    db: AsyncSession, subject: str, policy: MemoryPolicy, key: str, window_id: str,
    scope_ref: str, model: dict[str, str] | None,
) -> dict | None:
    await db.scalar(select(Subject.id).where(Subject.id == subject).with_for_update())
    state = await inspect(db, subject, policy, key, window_id, model)
    expected = "needs_model" if model else "ready"
    if not state or state["state"] != expected or state.get("scope_ref") != scope_ref:
        return None
    dest = archives.choose(await archives.destinations(db, subject), window_id)
    if not dest:
        return None
    row = await db.scalar(archives.candidates(subject, policy, utcnow(), dest).where(
        MemoryRow.id == key,
    ).with_for_update().execution_options(populate_existing=True))
    if not row or _scope(row, dest, model["model_ref"] if model else None) != scope_ref:
        return None
    added, queued, _ = await archives.project(
        db, subject, dest, policy, through=utcnow(), ids=[key], limit=1,
        model_ref=model["model_ref"] if model else None, approved=[archives.source_revision(row)] if model else None,
    )
    if not (added or queued):
        return None
    result = await inspect(db, subject, policy, key, window_id, model)
    if result and queued:
        result["state"] = "queued"
    return result
