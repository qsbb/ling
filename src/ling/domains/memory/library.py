"""Read the records behind the personal memory library."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from unicodedata import normalize

from sqlalchemy import and_, func, literal, literal_column, or_, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.goals.service import commitment_memory_state, commitment_source_available
from ling.domains.knowledge.service import (
    PROCEDURE_SOURCE_SLOT,
    current_knowledge,
    knowledge_visible_to,
)
from ling.domains.media.service import material_library_scope
from ling.domains.memory.objects import linked_record_ids
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.memory.service import ACTOR_IMPRESSION_SLOT, active_source
from ling.infra.models import (
    ActivityRow,
    CommitmentRow,
    CoreMemoryRow,
    EntityRow,
    KnowledgeItem,
    MediaEvidenceRow,
    MemoryEntityRow,
    MemoryEpisode,
    MemoryRow,
    OutboxEvent,
    SelfExperienceRow,
    utcnow,
)

LibraryKind = Literal["episode", "assertion", "procedure", "knowledge", "impression", "plan", "material"]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def memory_record(row: MemoryRow) -> dict[str, Any]:
    impression = row.slot == ACTOR_IMPRESSION_SLOT
    return {
        "memory_id": row.id,
        "kind": "impression" if impression else row.kind,
        "text": row.text,
        "origin": row.origin,
        "visibility": row.visibility,
        "confidence": row.confidence,
        "retracted": row.retracted,
        "retract_reason": row.retract_reason,
        "supersedes": row.supersedes,
        "superseded_by": row.superseded_by,
        "source_event_ids": row.source_event_ids or [],
        "valid_until": _iso(row.valid_until),
        "created_at": _iso(row.created_at),
        "archived_at": _iso(row.archived_at),
        **({
            "source_message_id": row.value if impression else row.source_message_id,
            "source_window_id": row.source_window_id,
            "source_account": row.source_account,
            "source_role": (
                "actor_impression" if impression else
                "user_correction" if row.supersedes and not row.turn_id else "self_report"
            ),
            **({"observed_at": _iso(row.valid_from)} if impression else {"valid_from": _iso(row.valid_from)}),
        } if row.source_message_id is not None else {}),
        **({"import_source": row.import_source} if row.import_source is not None else {}),
        **({"pinned": True} if row.slot == "pinned_message" else {}),
    }


def _episode_record(row: MemoryEpisode) -> dict[str, Any]:
    return {
        "memory_id": row.id,
        "kind": "episode",
        "text": row.summary,
        "origin": row.origin,
        "visibility": row.visibility,
        "source_visibility": row.source_visibility,
        "confidence": None,
        "retracted": False,
        "retract_reason": None,
        "supersedes": None,
        "superseded_by": None,
        "source_event_ids": row.source_event_ids or [],
        "valid_until": None,
        "created_at": _iso(row.created_at),
        "archived_at": _iso(row.archived_at),
        "can_edit": False,
        "record_type": "experience",
        **({
            "source_message_id": row.source_message_id,
            "source_window_id": row.window_id,
            "source_role": "conversation",
            "observed_at": _iso(row.occurred_at),
        } if row.source_message_id is not None else {}),
    }


def _self_experience_record(row: SelfExperienceRow, activity: ActivityRow) -> dict[str, Any]:
    return {
        "memory_id": row.id,
        "kind": "episode",
        "text": row.summary,
        "origin": "user_statement" if activity.origin == "user_stated" else activity.origin,
        "visibility": (
            "public" if row.visibility == activity.visibility == "public" else "actor_private"
        ),
        "confidence": None,
        "retracted": False,
        "retract_reason": None,
        "supersedes": None,
        "superseded_by": None,
        "source_event_ids": row.source_event_ids or [],
        "valid_until": None,
        "created_at": _iso(row.created_at),
        "archived_at": None,
        "can_edit": False,
        "record_type": "self_experience",
        "occurred_at": _iso(row.occurred_at),
    }


def _commitment_record(row: CommitmentRow, now: datetime) -> dict[str, Any]:
    from ling.domains.goals.service import commitment_source_ref

    source = commitment_source_ref(row.source_event_ids)
    return {
        "memory_id": row.id,
        "kind": "plan",
        "text": row.text,
        "origin": "external_observation",
        "visibility": "window_private",
        "confidence": None,
        "retracted": False,
        "retract_reason": None,
        "supersedes": None,
        "superseded_by": None,
        "source_event_ids": [*row.source_event_ids, f"commitment:{row.id}"],
        "source_role": "actor_commitment",
        "source_message_id": source.removeprefix("message:") if source else None,
        "source_window_id": row.window_id,
        "created_at": _iso(row.created_at),
        "due_at": _iso(row.due_at),
        "plan_state": commitment_memory_state(row, now),
        "valid_until": None,
        "archived_at": None,
        "can_edit": False,
        "record_type": "commitment",
    }


def _material_record(row: MediaEvidenceRow) -> dict[str, Any]:
    return {
        "memory_id": row.id,
        "kind": "material",
        "text": row.description,
        "origin": "model_inference" if row.description_origin == "model_inference" else "external_observation",
        "visibility": "window_private",
        "confidence": None,
        "retracted": False,
        "retract_reason": None,
        "supersedes": None,
        "superseded_by": None,
        "source_event_ids": [f"media:{row.id}", *([row.source_event_id] if row.source_event_id else [])],
        "source_window_id": row.window_id,
        "source_role": "media_description",
        "observed_at": _iso(row.created_at),
        "created_at": _iso(row.created_at),
        "valid_until": _iso(row.expires_at),
        "archived_at": None,
        "can_edit": False,
        "record_type": "material",
        "media_kind": row.kind,
    }


def _knowledge_record(row: KnowledgeItem) -> dict[str, Any]:
    return {
        "memory_id": row.id,
        "kind": "knowledge",
        "text": row.claim,
        "origin": row.source_kind,
        "visibility": "public" if row.owner_subject_id is None else "subject_private",
        "confidence": row.confidence,
        "retracted": False,
        "retract_reason": None,
        "supersedes": None,
        "superseded_by": None,
        "source_event_ids": [f"knowledge:{row.id}"],
        "created_at": _iso(row.created_at),
        "observed_at": _iso(row.observed_at),
        "valid_until": _iso(row.valid_until),
        "archived_at": None,
        "can_edit": False,
        "record_type": "knowledge",
        "source_url": row.source_url,
    }


async def read_library(
    session: AsyncSession, subject_id: str, *,
    actor_id: str, allow_actor_private: bool,
    limit: int, include: str | None, source: str | None = None, offset: int = 0,
    query: str = "", object_id: str | None = None, memory_id: str | None = None,
    conversation_scope: Literal["private", "group"] | None = None,
    kind: LibraryKind | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "memories": [], "limit": limit, "include": include, "total": 0, "has_more": False,
        "extraction": None,
    }
    if source is not None:
        result.update(source=source)
    if source is not None or query or object_id or conversation_scope or kind or memory_id is not None:
        result.update(offset=offset)
    if await has_open_purge(session, subject_id=subject_id):
        result["extraction"] = {"state": "purging", "at": None}
        return result

    include_other_types = source is None and memory_id is None
    if object_id == "self":
        if not include_other_types or conversation_scope is not None or kind not in {None, "episode"}:
            return result
        records = await SelfTimelineService(session, actor_id=actor_id).library_records(
            allow_actor_private=allow_actor_private,
        )
        self_terms = normalize("NFKC", query).casefold().split()
        self_matches = [
            (row, activity) for row, activity in records
            if all(term in normalize("NFKC", row.summary).casefold() for term in self_terms)
        ]
        return {
            **result,
            "total": len(self_matches),
            "has_more": len(self_matches) > offset + limit,
            "memories": [
                _self_experience_record(row, activity)
                for row, activity in self_matches[offset:offset + limit]
            ],
        }

    # Check imported owner/account pairs once per statement in this subject's
    # scope, including the matches used for the exact count.
    memory_query = select(MemoryRow).where(
        MemoryRow.subject_id == subject_id,
        active_source(MemoryRow, scoped_subject_id=subject_id),
    )
    episode_query = select(MemoryEpisode).where(MemoryEpisode.subject_id == subject_id, active_source(MemoryEpisode))
    if source is not None:
        memory_query = memory_query.where(
            MemoryRow.import_key.is_not(None) if source == "astrbot" else MemoryRow.import_source["source"].as_string() == source,
        )
    if include not in {"retracted", "all"}:
        memory_query = memory_query.where(MemoryRow.retracted.is_(False))
    if include not in {"archived", "all"}:
        memory_query = memory_query.where(MemoryRow.archived_at.is_(None))
        episode_query = episode_query.where(MemoryEpisode.archived_at.is_(None))
    if conversation_scope is not None:
        group = "group_scope"
        memory_group = or_(MemoryRow.source_visibility == group, MemoryRow.visibility == group)
        episode_group = or_(MemoryEpisode.source_visibility == group, MemoryEpisode.visibility == group)
        memory_query = memory_query.where(memory_group if conversation_scope == "group" else ~memory_group)
        episode_query = episode_query.where(episode_group if conversation_scope == "group" else ~episode_group)
    if object_id:
        memory_query = memory_query.where(
            MemoryRow.id.in_(linked_record_ids(subject_id, object_id, "memory")),
        )
        episode_query = episode_query.where(
            MemoryEpisode.id.in_(linked_record_ids(subject_id, object_id, "experience")),
        )

    terms = tuple(dict.fromkeys(normalize("NFKC", query).split()))
    if terms:
        memory_text = func.normalize(MemoryRow.text, literal_column("NFKC"))
        episode_text = func.normalize(MemoryEpisode.summary, literal_column("NFKC"))
        memory_query = memory_query.where(
            *(memory_text.icontains(term, autoescape=True) for term in terms),
        )
        episode_query = episode_query.where(
            *(episode_text.icontains(term, autoescape=True) for term in terms),
        )

    now = utcnow()
    # The exact link targets a MemoryRow. As on the graph, a source may
    # have expired since the link was shown. Ordinary browsing keeps history.
    if memory_id is not None:
        memory_query = memory_query.where(
            MemoryRow.id == memory_id,
            or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now),
        )
    queries = []
    if kind in {None, "episode", "assertion", "procedure", "impression"}:
        if kind == "impression":
            memory_query = memory_query.where(MemoryRow.slot == ACTOR_IMPRESSION_SLOT)
        elif kind:
            memory_query = memory_query.where(
                MemoryRow.kind == kind, MemoryRow.slot.is_distinct_from(ACTOR_IMPRESSION_SLOT),
            )
        queries.append(memory_query.with_only_columns(
            MemoryRow.id, MemoryRow.created_at, literal("memory").label("record_type"),
        ))
    if include_other_types and kind in {None, "episode"}:
        queries.append(episode_query.with_only_columns(
            MemoryEpisode.id, MemoryEpisode.created_at, literal("experience").label("record_type"),
        ))
    if include_other_types and not object_id and conversation_scope is None and kind in {None, "knowledge"}:
        topic = func.normalize(KnowledgeItem.topic, literal_column("NFKC"))
        claim = func.normalize(KnowledgeItem.claim, literal_column("NFKC"))
        queries.append(select(
            KnowledgeItem.id, KnowledgeItem.created_at, literal("knowledge").label("record_type"),
        ).where(
            knowledge_visible_to(subject_id), current_knowledge(now),
            *(or_(topic.icontains(term, autoescape=True), claim.icontains(term, autoescape=True)) for term in terms),
        ))
    if include_other_types and not object_id and conversation_scope != "group" and kind in {None, "plan"}:
        commitment_text = func.normalize(CommitmentRow.text, literal_column("NFKC"))
        queries.append(select(
            CommitmentRow.id, CommitmentRow.created_at, literal("commitment").label("record_type"),
        ).where(
            CommitmentRow.actor_id == actor_id, CommitmentRow.subject_id == subject_id, commitment_source_available(),
            *(commitment_text.icontains(term, autoescape=True) for term in terms),
        ))
    if include_other_types and not object_id and conversation_scope != "group" and kind in {None, "material"}:
        description = func.normalize(MediaEvidenceRow.description, literal_column("NFKC"))
        queries.append(select(
            MediaEvidenceRow.id, MediaEvidenceRow.created_at, literal("material").label("record_type"),
        ).where(
            material_library_scope(actor_id=actor_id, subject_id=subject_id, now=now),
            *(description.icontains(term, autoescape=True) for term in terms),
        ))
    if not queries:
        return result
    matches = union_all(*queries).cte("library_matches")
    page_keys = select(matches).order_by(
        matches.c.created_at.desc(), matches.c.id.desc(), matches.c.record_type.desc(),
    ).offset(offset).limit(limit).subquery()
    counts = select(func.count().label("total")).select_from(matches).subquery()

    # Page and count use one snapshot. Only the selected keys load full records.
    rows = (await session.execute(
        select(MemoryRow, MemoryEpisode, KnowledgeItem, CommitmentRow, MediaEvidenceRow, counts.c.total)
        .select_from(counts)
        .outerjoin(page_keys, true())
        .outerjoin(MemoryRow, and_(page_keys.c.record_type == "memory", MemoryRow.id == page_keys.c.id))
        .outerjoin(MemoryEpisode, and_(
            page_keys.c.record_type == "experience", MemoryEpisode.id == page_keys.c.id,
        ))
        .outerjoin(KnowledgeItem, or_(
            and_(page_keys.c.record_type == "knowledge", KnowledgeItem.id == page_keys.c.id),
            and_(MemoryRow.slot == PROCEDURE_SOURCE_SLOT, KnowledgeItem.id == MemoryRow.value),
        ))
        .outerjoin(CommitmentRow, and_(page_keys.c.record_type == "commitment", CommitmentRow.id == page_keys.c.id))
        .outerjoin(MediaEvidenceRow, and_(page_keys.c.record_type == "material", MediaEvidenceRow.id == page_keys.c.id))
        .order_by(page_keys.c.created_at.desc(), page_keys.c.id.desc(), page_keys.c.record_type.desc())
    )).all()
    total = rows[0][-1]
    record_ids = [memory.id for memory, *_ in rows if memory is not None]
    pins = set(await session.scalars(select(CoreMemoryRow.source_memory_id).where(
        CoreMemoryRow.subject_id == subject_id, CoreMemoryRow.active.is_(True),
        CoreMemoryRow.source_memory_id.in_(record_ids),
    ))) if record_ids else set()
    speakers: dict[str, list[dict[str, str]]] = {}
    live_ids = [memory.id for memory, *_ in rows
                if memory is not None and not memory.retracted and memory.archived_at is None]
    if live_ids:
        speaker_rows = await session.execute(select(
            MemoryEntityRow.memory_id, MemoryEntityRow.entity_id,
            MemoryEntityRow.source_reference, MemoryEntityRow.source_label,
        ).join(EntityRow, EntityRow.id == MemoryEntityRow.entity_id).where(
            EntityRow.subject_id == subject_id, MemoryEntityRow.memory_id.in_(live_ids),
            MemoryEntityRow.record_type == "memory", MemoryEntityRow.role == "speaker",
            MemoryEntityRow.source_reference.is_not(None), MemoryEntityRow.source_label.is_not(None),
        ).order_by(MemoryEntityRow.source_label, MemoryEntityRow.entity_id))
        for link in speaker_rows:
            speakers.setdefault(link.memory_id, []).append({
                "entity_id": link.entity_id, "name": link.source_label, "source_event_id": link.source_reference,
            })
    page = []
    for memory, episode, knowledge, commitment, material, _ in rows:
        if memory is not None:
            page.append({
                **memory_record(memory), "can_edit": True, "record_type": "memory",
                "source_visibility": memory.source_visibility,
                **({"pinned": True} if memory.id in pins else {}),
                **({"source_url": knowledge.source_url} if knowledge is not None else {}),
                **({"can_correct": False} if memory.slot in {PROCEDURE_SOURCE_SLOT, ACTOR_IMPRESSION_SLOT} else {}),
                **({"archive_speakers": speakers[memory.id]} if memory.id in speakers else {}),
            })
        elif episode is not None:
            page.append(_episode_record(episode))
        elif knowledge is not None:
            page.append(_knowledge_record(knowledge))
        elif commitment is not None:
            page.append(_commitment_record(commitment, now))
        elif material is not None:
            page.append(_material_record(material))

    latest = (await session.execute(
        select(OutboxEvent.state, OutboxEvent.attempts, OutboxEvent.created_at, OutboxEvent.processed_at)
        .where(OutboxEvent.topic == "memory.extract", or_(
            OutboxEvent.subject_id == subject_id,
            and_(OutboxEvent.subject_id.is_(None), OutboxEvent.payload["subject_id"].as_string() == subject_id),
        ))
        .order_by(OutboxEvent.created_at.desc(), OutboxEvent.id.desc()).limit(1)
    )).one_or_none()
    extraction = None
    if latest is not None:
        state, attempts, created_at, processed_at = latest
        extraction = {
            "state": "retrying" if state == "pending" and attempts else state,
            "at": _iso(processed_at or created_at),
        }
    return {
        **result, "memories": page, "total": total,
        "has_more": total > offset + limit, "extraction": extraction,
    }
