"""Withdraw an explicitly reviewed group's evidence without rewriting any delivery history."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import String, and_, any_, case, cast, delete, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.attention.participation import clear_group_intentions
from ling.domains.conversation.source_forget import clear_context
from ling.domains.memory.forget_source import clear_retrieval_logs
from ling.domains.memory.gist_store import withdraw_shares
from ling.domains.memory.graph import clear_memory_graph
from ling.domains.memory.group_jargon import GROUP_JARGON_TOPIC, erase_learned_words
from ling.domains.memory.purge import PURGEABLE_TOPICS
from ling.infra.group_identity import Route, forget_through, interval, routes
from ling.infra.group_routing import assignment
from ling.infra.models import (
    CommitmentRow,
    EntityRow,
    GroupIdentity,
    GroupSource,
    HandoffCapsuleRow,
    IntentRow,
    MediaEvidenceRow,
    MemoryEmbeddingRow,
    MemoryEntityRow,
    MemoryEpisode,
    MemoryGistBatch,
    MemoryImportAlias,
    MemoryImportForgetMarker,
    MemoryRow,
    MemorySourceForgetMarker,
    Message,
    OutboxEvent,
    ProactiveOpportunity,
    RelationshipEvent,
    RelationshipPreference,
    SharedArrangement,
    SharedArrangementEvidence,
    Window,
    utcnow,
)


def _ids(keys: list[str]):
    # A single PostgreSQL array per set also covers large imports.
    return literal(keys, type_=ARRAY(String))


@dataclass(frozen=True)
class Scope:
    owner: str
    windows: set[str]
    whole: set[str]
    sections: set[str]

    def messages(self):
        return select(Message.id).join(GroupSource, interval()).where(
            GroupSource.id.in_(self.sections), GroupSource.excluded.is_(False),
        ).correlate(None)

    def assertions(self):
        return select(MemoryRow).where(
            MemoryRow.source_window_id.in_(self.windows), MemoryRow.source_visibility == "group_scope",
            or_(MemoryRow.source_window_id.in_(self.whole), MemoryRow.source_message_id.in_(self.messages())),
        )

    def episodes(self):
        return select(MemoryEpisode).where(
            MemoryEpisode.window_id.in_(self.windows), MemoryEpisode.source_visibility == "group_scope",
            or_(MemoryEpisode.window_id.in_(self.whole), MemoryEpisode.source_message_id.in_(self.messages())),
        )


def scope_for(entries: list[Route], owner: str) -> Scope:
    available = [r for r in entries if not r.source.excluded and r.window.subject_id == owner]
    windows = {r.window.id for r in available}
    whole = set()
    for wid in windows:
        slices = sorted((r.source for r in available if r.window.id == wid), key=lambda s: s.from_sequence)
        if slices[0].from_sequence == 0 and slices[-1].through_sequence is None and all(
            prev.through_sequence == curr.from_sequence - 1 for prev, curr in zip(slices, slices[1:], strict=False)
        ):
            whole.add(wid)
    return Scope(owner, windows, whole, {r.source.id for r in available})


async def review(session: AsyncSession, group: GroupIdentity, entries: list[Route], scope: Scope) -> dict:
    """Only authorized intervals contribute to the preview and optimistic revision."""
    counts = (await session.execute(
        select(Message.window_id, func.count(), func.max(Message.sequence)).where(
            Message.id.in_(scope.messages()), Message.memory_hidden_at.is_(None),
        ).group_by(Message.window_id).order_by(Message.window_id)
    )).all()
    memories, modified = (await session.execute(scope.assertions().with_only_columns(
        func.count(MemoryRow.id), func.max(MemoryRow.updated_at),
    ))).one()
    episodes, changed = (await session.execute(scope.episodes().with_only_columns(
        func.count(MemoryEpisode.id), func.max(MemoryEpisode.updated_at),
    ))).one()
    view = {
        "group_id": group.id, "revision": group.revision,
        "receivers": sorted({r.source.receiver for r in entries if r.source.id in scope.sections}),
        "partial": bool(scope.windows - scope.whole),
        "messages": sum(n for _, n, _ in counts), "memories": memories, "episodes": episodes,
    }
    version = [scope.owner, view, sorted(scope.sections), [list(row) for row in counts], str(modified), str(changed)]
    view["token"] = hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest()
    return view


async def _withdraw_library(session: AsyncSession, scope: Scope, now: datetime) -> None:
    claims = scope.assertions().with_only_columns(MemoryRow.id, MemoryRow.subject_id, MemoryRow.import_key)
    rows = (await session.execute(claims.order_by(MemoryRow.id).with_for_update())).all()
    episodes = (await session.execute(scope.episodes().with_only_columns(
        MemoryEpisode.id, MemoryEpisode.subject_id,
    ).order_by(MemoryEpisode.id).with_for_update())).all()
    assertion_ids = [row.id for row in rows]
    episode_ids = [row.id for row in episodes]
    roots = [row.import_key for row in rows if row.import_key]
    if roots:
        aliases = list(await session.scalars(delete(MemoryImportAlias).where(
            MemoryImportAlias.source_key == any_(_ids(roots)),
        ).returning(MemoryImportAlias.alias_key)))
        await session.execute(insert(MemoryImportForgetMarker).from_select(
            ["source_key", "subject_id", "forgotten_at"],
            select(func.unnest(_ids(roots + aliases)), literal(scope.owner), literal(now)),
        ).on_conflict_do_nothing())
    owners = {row.subject_id for row in rows} | {row.subject_id for row in episodes}
    msg_ids = select(func.coalesce(func.array_agg(Message.id), _ids([]))).where(
        Message.id.in_(scope.messages()),
    ).scalar_subquery()
    affected = or_(
        MemoryGistBatch.window_id.in_(scope.whole), MemoryGistBatch.message_ids.overlap(msg_ids),
        MemoryGistBatch.import_ids.overlap(_ids(assertion_ids)),
    )
    await withdraw_shares(session, affected, erase=True)
    owners.update(await session.scalars(delete(MemoryGistBatch).where(affected).returning(MemoryGistBatch.subject_id)))
    if assertion_ids or episode_ids:
        affected_ids = list(await session.scalars(delete(MemoryEntityRow).where(or_(
            and_(MemoryEntityRow.record_type == "memory", MemoryEntityRow.memory_id == any_(_ids(assertion_ids))),
            and_(MemoryEntityRow.record_type == "experience", MemoryEntityRow.memory_id == any_(_ids(episode_ids))),
        )).returning(MemoryEntityRow.entity_id)))
        if affected_ids:
            await session.execute(delete(EntityRow).where(
                EntityRow.id == any_(_ids(sorted(set(affected_ids)))),
                ~select(MemoryEntityRow.entity_id).where(MemoryEntityRow.entity_id == EntityRow.id).exists(),
            ))
        await session.execute(delete(MemoryEmbeddingRow).where(
            MemoryEmbeddingRow.memory_id == any_(_ids(assertion_ids + episode_ids)),
        ))
        await session.execute(delete(MemoryRow).where(MemoryRow.id == any_(_ids(assertion_ids))))
        await session.execute(delete(MemoryEpisode).where(MemoryEpisode.id == any_(_ids(episode_ids))))
    for subject in sorted(owners):
        await clear_memory_graph(session, subject_id=subject)


async def erase(
    session: AsyncSession, group: GroupIdentity, scope: Scope, *, at: datetime | None = None,
    restored_generation: int | None = None,
) -> dict:
    """Run inside the group lock. Refuse stale writes using the same cutoff on ingest and import."""
    now = at or utcnow()
    # A restore must be able to distinguish the old window slices from an
    # unrelated group that was added or corrected after the backup.
    sections = {key: wid for key, wid in await session.execute(
        select(GroupSource.id, GroupSource.window_id).where(GroupSource.id.in_(scope.sections))
    )}
    generation = forget_through(group, scope.owner, now)
    marker = group.settings["forgotten"][scope.owner]
    marker["sections"] = sections
    if restored_generation is not None:
        if generation > restored_generation:
            raise ValueError("stale_group_forget_generation")
        marker["generation"] = generation = restored_generation
    await session.flush()
    await assignment(session, group, await routes(session, group.id), change=True, at=now)
    mids = scope.messages()
    windows = select(Window.id).where(Window.id.in_(scope.windows))
    await session.execute(insert(MemorySourceForgetMarker).from_select(
        ["message_id", "subject_id", "window_id", "turn_id", "forgotten_at"],
        select(Message.id, func.coalesce(Message.sender_subject_id, scope.owner), Message.window_id,
               func.coalesce(Message.turn_id, Message.id), literal(now)).where(Message.id.in_(mids)),
    ).on_conflict_do_nothing())
    await session.execute(update(Message).where(
        Message.id.in_(mids), Message.memory_hidden_at.is_(None),
    ).values(memory_hidden_at=now).execution_options(synchronize_session=False))
    await _withdraw_library(session, scope, now)
    await clear_context(session, windows)
    await clear_retrieval_logs(session, windows)
    await session.execute(delete(HandoffCapsuleRow).where(HandoffCapsuleRow.source_window_id.in_(windows)))
    await session.execute(delete(SharedArrangement).where(or_(
        SharedArrangement.window_id.in_(scope.whole),
        SharedArrangement.id.in_(select(SharedArrangementEvidence.arrangement_id).where(
            SharedArrangementEvidence.message_id.in_(mids),
        )),
    )))
    await session.execute(delete(RelationshipPreference).where(
        RelationshipPreference.actor_id == group.actor_id, RelationshipPreference.scope.in_(windows),
        or_(RelationshipPreference.scope.in_(scope.whole), RelationshipPreference.source_message_id.in_(mids)),
    ))
    refs = select(func.array_agg(func.concat("message:", Message.id))).where(Message.id.in_(mids)).scalar_subquery()
    await session.execute(update(RelationshipEvent).where(
        RelationshipEvent.actor_id == group.actor_id,
        or_(
            RelationshipEvent.source_event_ids[3].as_string().in_(["window:" + wid for wid in scope.whole]),
            RelationshipEvent.turn_id.in_(select(Message.turn_id).where(Message.id.in_(mids))),
            cast(RelationshipEvent.source_event_ids, JSONB).has_any(refs),
        ),
    ).values(note=None).execution_options(synchronize_session=False))
    await erase_learned_words(session, message_ids=mids)
    await session.execute(update(MediaEvidenceRow).where(
        MediaEvidenceRow.window_id.in_(scope.whole),
    ).values(description=None, description_origin=None))
    await clear_group_intentions(session, scope.windows)
    await session.execute(update(IntentRow).where(IntentRow.window_id.in_(scope.whole)).values(
        goal="来源已遗忘", rationale=None, state=case((IntentRow.state == "open", "dropped"), else_=IntentRow.state),
    ))
    pending = ProactiveOpportunity.state.in_(("candidate", "bound_candidate", "drafting"))
    await session.execute(update(ProactiveOpportunity).where(
        ProactiveOpportunity.target_window_id.in_(scope.whole),
    ).values(
        reason="来源已遗忘", draft_text=None,
        rejected_reason=case((pending, "来源已遗忘"), else_=ProactiveOpportunity.rejected_reason),
        state=case((pending, "rejected"), else_=ProactiveOpportunity.state),
    ))
    await session.execute(update(CommitmentRow).where(CommitmentRow.window_id.in_(scope.whole)).values(
        text="来源已遗忘", state=case((CommitmentRow.state == "active", "cancelled"), else_=CommitmentRow.state),
    ))
    await session.execute(update(OutboxEvent).where(
        OutboxEvent.topic.in_(PURGEABLE_TOPICS | {GROUP_JARGON_TOPIC}),
        or_(OutboxEvent.payload["window_id"].as_string().in_(scope.whole),
            OutboxEvent.payload["message_id"].as_string().in_(mids),
            OutboxEvent.payload["turn_id"].as_string().in_(select(Message.turn_id).where(Message.id.in_(mids)))),
    ).values(
        payload={"purged": True}, last_error="group_forgotten",
        state=case((OutboxEvent.state.in_(("pending", "in_flight")), "cancelled"), else_=OutboxEvent.state),
    ).execution_options(synchronize_session=False))
    return {"group_id": group.id, "revision": group.revision, "generation": generation, "forgotten_at": now}
