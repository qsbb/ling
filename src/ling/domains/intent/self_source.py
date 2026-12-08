"""Resolve self-originated motives against an actual, still-visible source."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import (
    ActivityRow,
    ActorIntentNote,
    IntentRow,
    MemoryRow,
    ScheduleSegmentRow,
    Window,
    utcnow,
)


async def source_visibility(
    session: AsyncSession,
    *,
    actor: str,
    ref: str,
    window_id: str | None,
    subject_id: str | None,
    kind: str,
    _visited: frozenset[str] = frozenset(),
) -> str | None:
    prefix, _, key = ref.partition(":")
    if not key or ref in _visited:
        return None
    if prefix == "note":
        note = await session.get(ActorIntentNote, key)
        if not note or note.actor_id != actor or note.state != "saved":
            return None
        if (note.window_id and note.window_id != window_id) or (
            note.subject_id and note.subject_id != subject_id
        ):
            return None
        original = await session.get(IntentRow, note.intent_id)
        if not original or original.actor_id != actor:
            return None
        if original.source_kind == "message":
            from ling.domains.memory.experience import active_message
            from ling.infra.memory_privacy import open_purge_exists
            from ling.infra.models import Message
            prefix, _, key = (original.source_ref or "").partition(":")
            if prefix not in {"message", "msg"} or not await session.scalar(
                select(Message.id).join(Window, Window.id == Message.window_id).where(
                    Message.id == key, active_message(), Message.recovery_record_only.is_(False),
                    Window.actor_id == actor, Window.id == original.window_id,
                    Window.subject_id == original.subject_id, Window.archived.is_(False),
                    ~open_purge_exists(Window.subject_id),
                )
            ):
                return None
        if original.source_kind == "self" and not await source_visibility(
            session,
            actor=actor,
            ref=original.source_ref or "",
            window_id=original.window_id,
            subject_id=original.subject_id,
            kind="note",
            _visited=_visited | {ref},
        ):
            return None
        # A private note can motivate private work, but its contents are not authorized speech.
        if kind in {"act", "note"}:
            return "actor_private"
        if (
            not window_id
            or note.window_id != window_id
            or not subject_id
            or note.subject_id != subject_id
        ):
            return None
        if note.visibility not in {"window_private", "subject_private", "group_scope", "public"}:
            return None
        window = await session.get(Window, window_id)
        if (
            not window
            or window.archived
            or window.actor_id != actor
            or window.subject_id != subject_id
        ):
            return None
        return note.visibility
    if prefix == "segment":
        segment = await session.get(ScheduleSegmentRow, key)
        began = await session.scalar(
            select(ActivityRow.id).where(
                ActivityRow.actor_id == actor,
                ActivityRow.schedule_segment_id == key,
                ActivityRow.started_at.is_not(None),
            )
        )
        if not segment or segment.actor_id != actor or segment.status in {"cancelled", "superseded"} or not began:
            return None
        return (
            (segment.visibility or "actor_private")
            if kind in {"act", "note"} or segment.visibility == "public"
            else None
        )
    if prefix == "memory" and window_id and subject_id:
        from ling.domains.memory.service import MemoryService, active_source
        from ling.infra.memory_privacy import open_purge_exists
        from ling.kernel.audience import AudienceSnapshot
        from ling.settings.service import published_memory_policy

        window = await session.get(Window, window_id)
        if (
            not window
            or window.archived
            or window.actor_id != actor
            or window.subject_id != subject_id
        ):
            return None
        audience = await AudienceSnapshot.freeze(
            session, window_id=window_id, subject_id=subject_id, window_visibility=window.visibility
        )
        now = utcnow()
        memory = await session.scalar(
            select(MemoryRow).where(
                MemoryRow.id == key,
                MemoryRow.subject_id == subject_id,
                select(Window.id)
                .where(Window.id == MemoryRow.source_window_id, Window.actor_id == actor)
                .exists(),
                MemoryRow.retracted.is_(False),
                MemoryRow.superseded_by.is_(None),
                MemoryRow.archived_at.is_(None),
                or_(MemoryRow.valid_from.is_(None), MemoryRow.valid_from <= now),
                or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now),
                ~open_purge_exists(MemoryRow.subject_id),
                active_source(MemoryRow, scoped_subject_id=subject_id),
                audience.memory_row_predicate(),
            )
        )
        if memory and audience.memory_row_visible(memory):
            service = MemoryService(session, policy=await published_memory_policy(session))
            if memory.created_at + timedelta(days=service.effective_retention_days(memory)) > now:
                return memory.visibility
    return None
