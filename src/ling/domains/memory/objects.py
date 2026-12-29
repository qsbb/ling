"""Object browsing and evidence-anchored annotation for the memory library."""

from __future__ import annotations

from typing import cast

from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.entities import EntityService, ObjectKind, RecordType
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.memory.service import active_source
from ling.infra.group_identity import same_route
from ling.infra.models import (
    EntityRow,
    GroupIdentity,
    GroupSource,
    MemoryEntityRow,
    MemoryEpisode,
    MemoryRow,
    Message,
    Subject,
    Window,
)


def _group_routes(subject_id: str):
    """A link with no native sequence belongs together only for an unsplit, trusted source."""
    return select(
        GroupSource.group_id.label("gid"), Window.id.label("wid"),
        GroupSource.from_sequence.label("start"), GroupSource.through_sequence.label("end"),
        GroupSource.excluded.label("excluded"),
        func.count().over(partition_by=Window.id).label("sections"),
    ).select_from(GroupSource).join(
        Window, Window.id == GroupSource.window_id,
    ).join(GroupIdentity, GroupIdentity.id == GroupSource.group_id).where(
        same_route(), Window.subject_id == subject_id, GroupIdentity.ended_at.is_(None),
    ).subquery()


def _projected(query, routes, wid, mid, audience):
    """Join by original evidence only. Never resolve a title, manual label or member by name."""
    return query.outerjoin(Message, and_(
        EntityRow.kind == "group", Message.id == mid, Message.window_id == wid,
    )).outerjoin(routes, and_(
        EntityRow.kind == "group", audience == "group_scope",
        EntityRow.source_key == literal("group:") + wid, wid == routes.c.wid,
        routes.c.excluded.is_(False),
        or_(
            and_(mid.is_(None), routes.c.sections == 1, routes.c.start == 0, routes.c.end.is_(None)),
            and_(Message.sequence >= routes.c.start, or_(routes.c.end.is_(None), Message.sequence <= routes.c.end)),
        ),
    ))


def linked_record_ids(subject_id: str, object_id: str, record_type: RecordType):
    if object_id.startswith(("grp_", "part_ent_")):
        model = MemoryRow if record_type == "memory" else MemoryEpisode
        wid = MemoryRow.source_window_id if record_type == "memory" else MemoryEpisode.window_id
        routes = _group_routes(subject_id)
        # Old physical IDs keep their original meaning, including after a correction.
        joined = (select(MemoryEntityRow.memory_id).select_from(MemoryEntityRow)
                  .join(EntityRow, EntityRow.id == MemoryEntityRow.entity_id)
                  .join(model, model.id == MemoryEntityRow.memory_id).where(
                      EntityRow.subject_id == subject_id, EntityRow.kind == "group",
                      model.subject_id == subject_id, MemoryEntityRow.record_type == record_type,
                  ).correlate(None))
        scoped = _projected(joined, routes, wid, model.source_message_id, model.source_visibility)
        if object_id.startswith("part_"):
            return scoped.where(routes.c.gid.is_(None), EntityRow.id == object_id.removeprefix("part_"))
        return scoped.where(routes.c.gid == object_id)
    query = (
        select(MemoryEntityRow.memory_id)
        .join(EntityRow, EntityRow.id == MemoryEntityRow.entity_id)
        .where(
            EntityRow.subject_id == subject_id, EntityRow.id == object_id,
            MemoryEntityRow.record_type == record_type,
        )
    )
    if record_type == "memory":
        active_speaker_link = select(MemoryRow.id).where(
            MemoryRow.id == MemoryEntityRow.memory_id, MemoryRow.retracted.is_(False),
            MemoryRow.archived_at.is_(None),
        ).correlate(MemoryEntityRow).exists()
        query = query.where(or_(MemoryEntityRow.role != "speaker", active_speaker_link))
    return query


def _usable_records(model: type[MemoryRow] | type[MemoryEpisode], subject_id: str):
    query = select(model).where(
        model.subject_id == subject_id, active_source(model), model.archived_at.is_(None),
    )
    return query.where(MemoryRow.retracted.is_(False)) if model is MemoryRow else query


async def list_memory_objects(
    session: AsyncSession, subject_id: str, *, actor_id: str, allow_actor_private: bool,
) -> list[dict]:
    if await has_open_purge(session, subject_id=subject_id):
        return []
    records = _usable_records(MemoryRow, subject_id).with_only_columns(
        MemoryRow.id, MemoryRow.created_at, literal("memory").label("record_type"),
        MemoryRow.source_window_id.label("wid"), MemoryRow.source_message_id, MemoryRow.source_visibility,
    ).union_all(
        _usable_records(MemoryEpisode, subject_id).with_only_columns(
            MemoryEpisode.id, MemoryEpisode.created_at, literal("experience").label("record_type"),
            MemoryEpisode.window_id, MemoryEpisode.source_message_id, MemoryEpisode.source_visibility,
        )
    ).cte("object_records")
    linked_records = func.count()
    speaker_labels = func.array_agg(aggregate_order_by(
        MemoryEntityRow.source_label, records.c.created_at.desc(), records.c.id.desc(),
    )).filter(
        MemoryEntityRow.role == "speaker", MemoryEntityRow.source_label.is_not(None),
    ).label("speaker_labels")
    routes = _group_routes(subject_id)
    links = select(
        EntityRow.id, EntityRow.name, EntityRow.kind, EntityRow.aliases, routes.c.gid,
        speaker_labels, linked_records.label("record_count"), func.max(records.c.created_at).label("last_recorded_at"),
    ).select_from(MemoryEntityRow).join(
        records, and_(records.c.id == MemoryEntityRow.memory_id, records.c.record_type == MemoryEntityRow.record_type),
    ).join(EntityRow, EntityRow.id == MemoryEntityRow.entity_id).where(EntityRow.subject_id == subject_id)
    rows = (await session.execute(_projected(
        links, routes, records.c.wid, records.c.source_message_id, records.c.source_visibility,
    ).group_by(EntityRow.id, routes.c.gid).order_by(
        func.max(records.c.created_at).desc(), EntityRow.id,
    ))).all()
    projected = {row.id for row in rows if row.gid}
    directory: dict[str, dict] = {}
    for row in rows:
        # A record has one original window and its owner has at most one entity
        # with that source key. Counts from separate windows cannot overlap.
        key = row.gid or ("part_" + row.id if row.id in projected else row.id)
        labels = list(dict.fromkeys(row.speaker_labels or []))
        label = labels[0] if labels else row.name
        aliases = labels[1:] if labels else row.aliases or []
        if key not in directory:
            directory[key] = {
                "entity_id": key, "name": label, "kind": row.kind,
                "aliases": aliases, "count": int(row.record_count),
                "last_recorded_at": row.last_recorded_at.isoformat(),
            }
        else:
            item = directory[key]
            item["aliases"] = list(dict.fromkeys([*item["aliases"], label, *aliases]))
            item["count"] += int(row.record_count)
    objects = sorted(directory.values(), key=lambda item: (-item["count"], item["name"], item["entity_id"]))
    self_records = await SelfTimelineService(session, actor_id=actor_id).library_records(
        allow_actor_private=allow_actor_private,
    )
    return [{
        "entity_id": "self", "name": "她自己", "kind": "self", "aliases": [], "count": len(self_records),
    }, *objects]


class ObjectAnnotationError(ValueError):
    pass


async def annotate_memory_object(
    session: AsyncSession, *, subject_id: str, memory_id: str, kind: ObjectKind,
    name: str, object_id: str | None = None,
) -> str:
    """Pin a literal name, optionally confirming it is the same object as another source."""
    await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
    if await has_open_purge(session, subject_id=subject_id):
        raise ObjectAnnotationError("memory_unavailable")
    memory = await session.scalar(_usable_records(MemoryRow, subject_id).where(
        MemoryRow.id == memory_id,
    ).with_for_update())
    record_type: RecordType = "memory"
    if memory is not None:
        record, text, window_id = memory, memory.text, memory.source_window_id
    else:
        episode = await session.scalar(_usable_records(MemoryEpisode, subject_id).where(
            MemoryEpisode.id == memory_id,
        ).with_for_update())
        if episode is None:
            raise ObjectAnnotationError("memory_unavailable")
        record, text, window_id = episode, episode.summary, episode.window_id
        record_type = "experience"
    if not record.source_event_ids or name not in text:
        raise ObjectAnnotationError("literal_required")
    if record.source_message_id is not None:
        source = await session.get(Message, record.source_message_id, with_for_update=True)
        if source is None or source.retracted_at is not None or source.memory_hidden_at is not None:
            raise ObjectAnnotationError("memory_unavailable")
        if name not in source.text:
            raise ObjectAnnotationError("literal_required")

    entities = EntityService(session)
    entity: EntityRow | None
    if object_id is None:
        entity = await entities.evidence_label(
            subject_id=subject_id, memory_id=memory_id, record_type=record_type, name=name, kind=kind,
        )
    else:
        # A shared browse key is never a write target. Bind annotations back to
        # the actual member entity after proving the record belongs to that group.
        identity = EntityRow.id == object_id.removeprefix("part_")
        if object_id.startswith("grp_"):
            if kind != "group" or not window_id or record.source_visibility != "group_scope":
                raise ObjectAnnotationError("object_unavailable")
            from ling.infra.group_identity import current_group

            group = await current_group(session, window_id)
            if group is None or group.id != object_id:
                raise ObjectAnnotationError("object_unavailable")
            identity = EntityRow.source_key == f"group:{window_id}"
        entity = await session.scalar(select(EntityRow).where(
            EntityRow.subject_id == subject_id, identity,
            EntityRow.name == name, EntityRow.kind == kind,
        ))
        if entity is None:
            raise ObjectAnnotationError("object_unavailable")
        visible = False
        for model, linked_type, source_window in (
            (MemoryRow, "memory", MemoryRow.source_window_id),
            (MemoryEpisode, "experience", MemoryEpisode.window_id),
        ):
            related = _usable_records(model, subject_id).where(
                model.id.in_(linked_record_ids(subject_id, object_id, cast(RecordType, linked_type))),
                model.visibility == record.visibility, model.source_visibility == record.source_visibility,
            )
            if record.source_visibility in {"group_scope", "window_private"}:
                related = related.where(source_window == window_id)
            if await session.scalar(related.with_only_columns(model.id).limit(1)) is not None:
                visible = True
                break
        if not visible:
            raise ObjectAnnotationError("object_unavailable")
    await entities.link(memory_id=memory_id, entity_id=entity.id, role="mentioned", record_type=record_type)
    return entity.id
