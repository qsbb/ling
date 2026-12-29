"""Bounded, revisioned private conversation projections. No additional transcript."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable
from datetime import timedelta

from sqlalchemy import ColumnElement, case, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.gist_proposal import Proposal
from ling.domains.memory.purge import current_generation
from ling.infra.gist_privacy import PRIVATE, available_batch
from ling.infra.models import MemoryGist, Message, OutboxEvent, SessionPolicyRow, Window, utcnow
from ling.infra.models import MemoryGistBatch as Batch
from ling.infra.security import new_id
from ling.ports.config import MemoryPolicy

TOPIC = "memory.gist.refresh"
MAX_MESSAGES = 16
MAX_SOURCE_LENGTH = 2000  # 导入摘要的每段长度
# 沿用原有批次总容量。长对话按完整轮次分批，单轮可独占一批。
_BATCH_CHARS = MAX_MESSAGES * MAX_SOURCE_LENGTH
RECENT_TTL = timedelta(hours=12)


async def enqueue(session: AsyncSession, batch: Batch) -> None:
    session.add(OutboxEvent(
        id=new_id("obx"), topic=TOPIC, subject_id=batch.subject_id,
        forget_generation=await current_generation(session, batch.subject_id),
        payload={"batch_id": batch.id, "version": batch.version},
        available_at=utcnow() + timedelta(seconds=30),
    ))


async def withdraw_shares(
    session: AsyncSession, *criteria: ColumnElement[bool], erase: bool = False,
) -> None:
    """Invalidate drafts before deleting or changing the event that licensed them."""
    from ling.infra.models import ProactiveOpportunity as Share

    events = select(MemoryGist.id).join(Batch).where(*criteria)
    pending = Share.state.in_(("candidate", "bound_candidate", "drafting"))
    query = update(Share).where(Share.related_memory_id.in_(events))
    if not erase:
        query = query.where(pending)
    await session.execute(query.values(
        state=case((pending, "rejected"), else_=Share.state),
        rejected_reason=case((pending, "共同经历已不可用"), else_=Share.rejected_reason),
        draft_text=None,
    ).execution_options(synchronize_session=False))


async def invalidate_periods(session: AsyncSession, batch: Batch) -> None:
    if batch.visibility not in PRIVATE or batch.version == 0:
        return
    await withdraw_shares(session, Batch.id == batch.id)
    if batch.kind not in {"history", "live", "archive"}:
        return
    old = (
        Batch.window_id == batch.window_id, Batch.kind == "period",
        Batch.basis["parents"].has_key(batch.id),
    )
    await withdraw_shares(session, *old, erase=True)
    await session.execute(delete(Batch).where(*old).execution_options(synchronize_session=False))


async def queue_period(session: AsyncSession, batch: Batch) -> None:
    if batch.kind not in {"history", "live"} or batch.visibility not in PRIVATE:
        return
    await session.flush()
    other = await session.scalar(select(Batch.id).join(MemoryGist).where(
        Batch.subject_id == batch.subject_id, Batch.window_id == batch.window_id,
        Batch.id != batch.id, Batch.kind.in_(("live", "history")),
        Batch.processed == Batch.version, MemoryGist.muted.is_(False),
    ).limit(1))
    if other:
        session.add(OutboxEvent(
            id=new_id("obx"), topic=TOPIC, subject_id=batch.subject_id,
            forget_generation=await current_generation(session, batch.subject_id),
            payload={"period": batch.id, "version": batch.version},
            available_at=utcnow() + timedelta(seconds=60),
        ))


async def schedule(
    session: AsyncSession, *, window: Window, subject_id: str, source: Message,
    reply: Message | None, policy: MemoryPolicy, historical: bool = False,
    group_sources: frozenset[str] | None = None,
) -> Batch | None:
    """Caller holds the subject lock. Replays and removed events keep their coverage."""
    batch = await _append(
        session, window=window, subject_id=subject_id, source=source, reply=reply,
        policy=policy, historical=historical, group_sources=group_sources,
    )
    if batch is not None:
        await enqueue(session, batch)
    return batch


async def schedule_history_page(
    session: AsyncSession, *, rows: Iterable[tuple[Message, Window]], subject_id: str, policy: MemoryPolicy,
) -> int:
    """The locked page commits atomically. Only its last revision per batch can run."""
    changed: dict[str, Batch] = {}
    count = 0
    for source, window in rows:
        batch = await _append(
            session, window=window, subject_id=subject_id, source=source, reply=None,
            policy=policy, historical=True, group_sources=None,
        )
        if batch is not None:
            changed[batch.id] = batch
            count += 1
    for batch in changed.values():
        await enqueue(session, batch)
    return count


async def _append(
    session: AsyncSession, *, window: Window, subject_id: str, source: Message,
    reply: Message | None, policy: MemoryPolicy, historical: bool, group_sources: frozenset[str] | None,
) -> Batch | None:
    group = window.visibility == "group_scope"
    if group:
        if (
            policy.shared_events != "enabled" or not group_sources or source.id not in group_sources
            or source.sender_subject_id != subject_id or historical
        ):
            return None
        reply = None
    elif window.visibility not in PRIVATE or window.subject_id != subject_id or group_sources is not None:
        return None
    if (
        not policy.can_consolidate or window.archived or window.recovery_owner_subject_id
        or source.window_id != window.id or source.role != "user" or source.origin != "user_statement"
        or source.sender_subject_id not in (None, subject_id) or source.context_sources
        or source.recovery_record_only or not source.text.strip()
    ):
        return None
    access = await session.get(SessionPolicyRow, subject_id, populate_existing=True)
    expires = source.created_at + timedelta(days=policy.max_retention_days)
    if (access and access.mode == "sealed") or expires <= utcnow():
        return None
    await session.flush()
    scope = (Batch.subject_id == subject_id, Batch.window_id == window.id)
    if await session.scalar(select(Batch.id).where(*scope, Batch.message_ids.contains([source.id])).limit(1)):
        return None
    from ling.domains.memory.recall import platform_proof
    from ling.infra.models import MemoryGistDecision

    if await session.scalar(select(MemoryGistDecision.event_id).where(
        MemoryGistDecision.subject_id == subject_id, MemoryGistDecision.window_id == window.id,
        MemoryGistDecision.action != "ungroup", MemoryGistDecision.sources.contains([source.id]),
    ).limit(1)):
        return None
    proof = await platform_proof(session, window, subject_id)
    if proof is None:
        return None
    rows = [source]
    if (
        reply and reply.window_id == window.id and reply.turn_id == source.turn_id
        and reply.role == "actor" and not reply.context_sources and not reply.recovery_record_only
        # A confirmed prefix is useful in chat, but can grow after a late
        # receipt. Pinning its digest would retire the entire user batch.
        and reply.pending_group_delivery is None
        and ((window.channel == "web" and reply.output_modality == "text") or reply.delivery_confirmed_at is not None)
        and reply.text.strip()
    ):
        rows.append(reply)
    kind = "history" if historical else "live"
    batch = await session.scalar(
        select(Batch).where(*scope, Batch.kind == kind, available_batch(
            ready=False, group_sources=group_sources, retention_days=policy.max_retention_days,
        ))
        .order_by(Batch.last_sequence.desc(), Batch.id.desc()).limit(1).with_for_update()
    )
    if batch and not batch.sealed:
        existing = await session.scalar(select(func.sum(func.length(Message.text))).where(
            Message.id.in_(batch.message_ids), Message.window_id == window.id,
        ))
        if (existing or 0) + sum(len(r.text) for r in rows) > _BATCH_CHARS:
            batch = None
    if (
        not batch or batch.sealed or (batch.basis or {}).get("binding", {}) != proof
        or len(batch.message_ids) + len(rows) > MAX_MESSAGES
        or abs(source.created_at - batch.last_at) > RECENT_TTL
    ):
        batch = Batch(
            id=new_id("gb"), kind=kind, basis={"binding": proof} if proof else None, subject_id=subject_id, window_id=window.id, actor_id=window.actor_id,
            persona_id=window.persona_id, visibility=window.visibility, channel=window.channel,
            account_ref=window.platform_account_ref, identity_ref=window.platform_identity,
            access_revision=access.revision if access else 0, version=0, message_ids=[], fingerprints={},
            last_at=source.created_at, last_sequence=source.sequence, valid_until=expires,
        )
        session.add(batch)
    await invalidate_periods(session, batch)
    batch.message_ids = [*batch.message_ids, *(row.id for row in rows)]
    batch.fingerprints = {
        **batch.fingerprints, **{r.id: hashlib.sha256(r.text.encode()).hexdigest() for r in rows},
    }
    batch.version += 1
    batch.last_at = max(batch.last_at, source.created_at)
    batch.last_sequence = max(batch.last_sequence, source.sequence)
    batch.valid_until = min(batch.valid_until, expires)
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
    """Apply a delta. Only an explicit revision changes an earlier event."""
    from ling.domains.memory.gist_links import cues
    from ling.domains.memory.gist_time import locate_time_window

    for discard in proposal.discard:
        item = previous[discard.previous]
        note = messages[discard.source]
        referenced = {mid for clause in item.evidence["gist"] for mid in clause}
        referenced.update(item.evidence["title"])
        referenced.update(item.evidence["detail"])
        if (
            batch.visibility not in PRIVATE or batch.sealed or item.edited or item.muted or item.batch_id != batch.id
            or note.role != "user"
            or not referenced or not any(m.id in referenced for m in messages.values())
            or any(m.sequence >= note.sequence for m in messages.values() if m.id in referenced)
        ):
            raise ValueError("cannot discard this interpretation")
        # This is an unconfirmed inference in the open batch, never an
        # instruction to erase messages, facts, or an owner's decisions.
        await session.delete(item)
    known = {item.gist for item in previous.values()}
    for part in proposal.events:
        narrative = "".join(clause.text for clause in part.gist)
        if not part.previous and narrative in known:
            continue
        item = previous[part.previous] if part.previous else MemoryGist(id=new_id("gist"), batch_id=batch.id)
        item.title = part.title.text
        item.gist = narrative
        item.cues = cues(item.title, narrative)
        item.detail = part.detail.text if part.detail else None
        item.evidence = {
            "title": [messages[k].id for k in part.title.refs],
            "gist": [[messages[k].id for k in clause.refs] for clause in part.gist],
            "detail": [messages[k].id for k in part.detail.refs] if part.detail else [],
        }
        if part.time_window and batch.visibility in PRIVATE:
            item.evidence["time_window"] = locate_time_window(part.time_window, messages)
        item.mentioned_at = max(messages[k].created_at for clause in part.gist for k in clause.refs)
        session.add(item)
    if "recent" in proposal.model_fields_set or proposal.discard:
        batch.recent = None
        batch.recent_until = None
    if proposal.recent and batch.kind == "live" and batch.visibility in PRIVATE:
        visible, alias = proposal.recent.masked({k: message.text for k, message in messages.items()})
        if alias is not None and messages[alias].role != "user":
            raise ValueError("invalid comparison source")
        batch.recent = {
            "topic": visible[0],
            **({"choice": messages[alias].id} if alias is not None else {}),
            "questions": visible[1:],
            "refs": list(dict.fromkeys(
                messages[k].id for p in [proposal.recent.topic, *proposal.recent.open_questions] for k in p.refs
            )),
        }
        batch.recent_until = min(batch.last_at + RECENT_TTL, batch.valid_until)
    batch.processed = batch.version
    if proposal.events:
        await queue_period(session, batch)


_PROJECTIONS = ("gist:", "gist_recent:", "gist_original:", "gist_plan:")


def uses_projection(sources: Collection[str]) -> bool:
    return any(ref.startswith(_PROJECTIONS) for ref in sources)


async def projections_current(
    session: AsyncSession, *, sources: Collection[str], subject_id: str, window_id: str,
    group_sources: frozenset[str] | None = None,
) -> bool:
    """Re-check selected revisions before committing a reply or authorizing delivery."""
    from ling.settings.service import published_memory_policy

    policy = await published_memory_policy(session)
    if not policy.records_on_request or policy.max_injected_memories <= 0:
        return False
    if group_sources is not None and (not group_sources or policy.shared_events != "enabled"):
        return False
    grants: dict[str, str] | None = None
    from ling.domains.private_continuity import limits

    private = await limits(session, subject_id, window_id) if group_sources is None else None
    if private:
        grants = private.grants
    for ref in sources:
        if not ref.startswith(_PROJECTIONS):
            continue
        kind, _, value = ref.partition(":")
        batch_id, _, tail = value.partition(":")
        if kind == "gist_plan":
            from ling.domains.memory.gist_plans import current_plan

            if group_sources is not None or ref != await current_plan(
                session, subject=subject_id, window=window_id, key=batch_id,
                retention_days=policy.max_retention_days,
            ):
                return False
            continue
        if kind == "gist_original":
            from ling.domains.memory.experience import original_projection

            current = await original_projection(
                session, subject_id=subject_id, window_id=window_id, message_id=batch_id,
                group_sources=group_sources, retention_days=policy.max_retention_days,
            )
            if not current or current != ref:
                return False
            continue
        if policy.gist_mode != "active":
            return False
        version, _, grant = tail.partition(":")
        batch = await session.scalar(select(Batch).where(
            Batch.id == batch_id,
            *([private.gist_predicate()] if private else []),
            available_batch(group_sources=group_sources, retention_days=policy.max_retention_days),
        ).execution_options(populate_existing=True))
        if not batch or str(batch.version) != version:
            return False
        if group_sources is None and batch.subject_id != subject_id:
            return False
        if group_sources is not None and batch.window_id != window_id:
            from ling.domains.group_origins import approved_origins

            origins = await approved_origins(session, window_id, group_sources)
            if (grant or batch.visibility != "group_scope" or not batch.message_ids
                    or not set(batch.message_ids).issubset(origins.get(batch.window_id, frozenset()))):
                return False
        elif batch.window_id != window_id:
            if (kind != "gist" or not grant or group_sources is not None
                    or batch.visibility != "subject_private" or batch.kind == "confirmed"):
                return False
            if grants is None:
                from ling.domains.memory.recall import cross_window_grants

                grants = await cross_window_grants(session, subject_id=subject_id, window_id=window_id)
            if grants.get(batch.window_id) != grant:
                return False
        elif grant:
            return False
        if kind == "gist_recent" and (not batch.recent_until or batch.recent_until <= utcnow()):
            return False
    return True

async def expire_projections(session: AsyncSession, *, policy: MemoryPolicy) -> None:
    """Discard expired text in maintenance even when consolidation has since been disabled."""
    now = utcnow()
    await session.execute(update(Batch).where(Batch.recent_until <= now).values(
        recent=None, recent_until=None,
    ))
    expired = (Batch.valid_until <= now) | (Batch.last_at <= now - timedelta(days=policy.max_retention_days))
    await withdraw_shares(session, expired, erase=True)
    await session.execute(delete(Batch).where(expired))
