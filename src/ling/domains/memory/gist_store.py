"""Bounded, revisioned private conversation projections. No additional transcript."""

from __future__ import annotations

import hashlib
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.awareness.service import AwarenessService
from ling.domains.memory.gist_proposal import Proposal
from ling.domains.memory.purge import current_generation
from ling.infra.gist_privacy import PRIVATE, available_batch
from ling.infra.models import MemoryGist, Message, OutboxEvent, Window, utcnow
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.security import new_id
from ling.ports.config import MemoryPolicy

TOPIC = "memory.gist.refresh"
MAX_MESSAGES = 16
MAX_SOURCE_LENGTH = 2000
RECENT_TTL = timedelta(hours=12)


async def enqueue(session: AsyncSession, batch: Batch) -> None:
    session.add(OutboxEvent(
        id=new_id("obx"), topic=TOPIC, subject_id=batch.subject_id,
        forget_generation=await current_generation(session, batch.subject_id),
        payload={"batch_id": batch.id, "version": batch.version},
        available_at=utcnow() + timedelta(seconds=30),
    ))


async def schedule(
    session: AsyncSession, *, window: Window, subject_id: str, source: Message,
    reply: Message | None, policy: MemoryPolicy,
) -> Batch | None:
    """Caller holds the subject lock. Replays and removed events keep their coverage."""
    if (
        policy.gist_mode == "off" or window.visibility not in PRIVATE or window.archived
        or window.subject_id != subject_id or window.recovery_owner_subject_id
        or source.window_id != window.id or source.role != "user"
        or source.sender_subject_id not in (None, subject_id) or source.context_sources
        or source.recovery_record_only or not source.text.strip() or len(source.text) > MAX_SOURCE_LENGTH
    ):
        return None
    access = await AwarenessService(session).policy(subject_id)
    expires = source.created_at + timedelta(days=policy.max_retention_days)
    if not access.allows_long_term_memory or expires <= utcnow():
        return None
    await session.flush()
    scope = (Batch.subject_id == subject_id, Batch.window_id == window.id)
    if await session.scalar(select(Batch.id).where(*scope, Batch.message_ids.contains([source.id])).limit(1)):
        return None
    rows = [source]
    if (
        reply and reply.window_id == window.id and reply.turn_id == source.turn_id
        and reply.role == "actor" and not reply.context_sources and not reply.recovery_record_only
        and (window.channel == "web" or reply.delivery_confirmed_at is not None)
        and reply.text.strip() and len(reply.text) <= MAX_SOURCE_LENGTH
    ):
        rows.append(reply)
    batch = await session.scalar(
        select(Batch).where(*scope, available_batch(ready=False))
        .order_by(Batch.last_sequence.desc(), Batch.id.desc()).limit(1).with_for_update()
    )
    if (
        not batch or batch.sealed or len(batch.message_ids) + len(rows) > MAX_MESSAGES
        or abs(source.created_at - batch.last_at) > RECENT_TTL
    ):
        batch = Batch(
            id=new_id("gb"), subject_id=subject_id, window_id=window.id, actor_id=window.actor_id,
            persona_id=window.persona_id, visibility=window.visibility, channel=window.channel,
            account_ref=window.platform_account_ref, identity_ref=window.platform_identity,
            access_revision=access.revision, version=0, message_ids=[], fingerprints={},
            last_at=source.created_at, last_sequence=source.sequence, valid_until=expires,
        )
        session.add(batch)
    batch.message_ids = [*batch.message_ids, *(row.id for row in rows)]
    batch.fingerprints = {
        **batch.fingerprints, **{r.id: hashlib.sha256(r.text.encode()).hexdigest() for r in rows},
    }
    batch.version += 1
    batch.last_at = max(batch.last_at, source.created_at)
    batch.last_sequence = max(batch.last_sequence, source.sequence)
    batch.valid_until = min(batch.valid_until, expires)
    await enqueue(session, batch)
    return batch


async def materials(
    session: AsyncSession, batch: Batch,
) -> tuple[dict[str, Message], dict[str, MemoryGist]]:
    messages = (await session.scalars(select(Message).where(
        Message.id.in_(batch.message_ids),
    ).order_by(Message.sequence, Message.created_at, Message.id))).all()
    events = (await session.scalars(select(MemoryGist).where(
        MemoryGist.batch_id == batch.id,
    ).order_by(MemoryGist.id))).all()
    return (
        {chr(97 + i): msg for i, msg in enumerate(messages)},
        {f"e{i}": event for i, event in enumerate(events)},
    )


async def apply_proposal(
    session: AsyncSession, batch: Batch, proposal: Proposal,
    messages: dict[str, Message], previous: dict[str, MemoryGist],
) -> None:
    """The proposal replaces the projection for the entire, still-live input slice."""
    keep: set[str] = set()
    for part in proposal.events:
        item = previous[part.previous] if part.previous else MemoryGist(id=new_id("gist"), batch_id=batch.id)
        keep.add(item.id)
        item.title = part.title.text
        item.gist = "".join(clause.text for clause in part.gist)
        item.detail = part.detail.text if part.detail else None
        item.evidence = {
            "title": [messages[k].id for k in part.title.refs],
            "gist": [[messages[k].id for k in clause.refs] for clause in part.gist],
            "detail": [messages[k].id for k in part.detail.refs] if part.detail else [],
        }
        item.mentioned_at = max(messages[k].created_at for clause in part.gist for k in clause.refs)
        session.add(item)
    for old in previous.values():
        if old.id not in keep:
            await session.delete(old)
    batch.recent = None
    batch.recent_until = None
    if proposal.recent:
        batch.recent = {
            "topic": proposal.recent.topic.text,
            "questions": [q.text for q in proposal.recent.open_questions],
            "refs": list(dict.fromkeys(
                messages[k].id for p in [proposal.recent.topic, *proposal.recent.open_questions] for k in p.refs
            )),
        }
        batch.recent_until = min(batch.last_at + RECENT_TTL, batch.valid_until)
    batch.processed = batch.version
