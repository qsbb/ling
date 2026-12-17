"""Keep a restored or re-indexed older event behind the owner's latest decision."""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import any_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import MemoryGist, MemoryGistBatch, MemoryGistDecision, Message, utcnow


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    event_id: str = Field(min_length=1, max_length=64)
    batch_id: str = Field(min_length=1, max_length=64)
    subject_id: str = Field(min_length=1, max_length=64)
    window_id: str = Field(min_length=1, max_length=64)
    through: int = Field(ge=1)
    action: Literal["remove", "mute", "correct", "split"]
    sources: list[str] = Field(max_length=256)
    changed_at: AwareDatetime


def blocked_for_rebuild(subject: str):
    return select(MemoryGistDecision.event_id).where(
        MemoryGistDecision.subject_id == subject, MemoryGistDecision.window_id == Message.window_id,
        Message.id == any_(MemoryGistDecision.sources),
    ).correlate(Message).exists()


async def remember_decision(
    db: AsyncSession, event: MemoryGist, batch: MemoryGistBatch, action: str, refs: list[str],
) -> None:
    if action not in {"mute", "remove", "correct", "split"}:
        return
    await _store(db, Decision.model_validate({
        "event_id": event.id, "batch_id": batch.id, "subject_id": batch.subject_id, "window_id": batch.window_id,
        "through": batch.version, "action": action, "changed_at": utcnow(),
        "sources": refs if batch.kind in {"live", "history"} else [],
    }))


async def _store(db: AsyncSession, marker: Decision) -> None:
    row = marker.model_dump()
    await db.execute(insert(MemoryGistDecision).values(**row).on_conflict_do_update(
        index_elements=[MemoryGistDecision.event_id], set_=row, where=MemoryGistDecision.through < marker.through,
    ))


async def restore_decision(db: AsyncSession, marker: Decision) -> None:
    """Never reconstruct post-backup text. Invalidate older versions, leaving siblings alone."""
    from ling.domains.memory.gist_store import invalidate_periods, withdraw_shares

    batch = await db.get(MemoryGistBatch, marker.batch_id, with_for_update=True)
    if batch and (batch.subject_id != marker.subject_id or batch.window_id != marker.window_id):
        raise ValueError("restored_gist_identity_mismatch")
    event = await db.get(MemoryGist, marker.event_id)
    if event and event.batch_id != marker.batch_id:
        raise ValueError("restored_gist_batch_mismatch")
    prior = await db.get(MemoryGistDecision, marker.event_id)
    if prior and prior.through > marker.through:
        return
    await _store(db, marker)
    if batch is None or batch.version > marker.through:
        return
    await invalidate_periods(db, batch)
    if event:
        await withdraw_shares(db, MemoryGist.id == marker.event_id, erase=True)
        if marker.action == "mute":
            event.muted = True
        else:
            await db.delete(event)
    batch.sealed = True
    batch.version = batch.processed = marker.through + 1
    batch.recent = batch.recent_until = None
    await db.flush()
