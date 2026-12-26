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
            from ling.infra.memory_privacy import active_message, open_purge_exists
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
        from ling.domains.agenda.calendar import calendar_source_refs
        from ling.domains.evidence_kinds import schedule_choice, schedule_outcome, schedule_sources
        from ling.infra.agenda_source_refs import stale_schedule_observations

        segment = await session.get(ScheduleSegmentRow, key, populate_existing=True)
        source = await session.scalar(
            select(ActivityRow).where(
                ActivityRow.actor_id == actor,
                ActivityRow.schedule_segment_id == key,
            ).order_by(ActivityRow.created_at, ActivityRow.id).limit(1).execution_options(populate_existing=True)
        )
        if (not segment or segment.actor_id != actor or segment.status != "current" or not source
                or calendar_source_refs(segment.source_event_ids)):
            return None
        if await stale_schedule_observations(
            session, actor_id=actor, now=utcnow(), rows=[segment], segment_ids=schedule_sources(source),
        ):
            return None
        if schedule_outcome(source) == "delegated":
            if schedule_choice(source) in {"act", "work", "desktop"} and kind in {"act", "note"}:
                return "actor_private"
            return None
        if schedule_outcome(source) in {"skipped", "elapsed", "pending"}:
            return None
        if not source.started_at:
            return None
        return (
            (segment.visibility or "actor_private")
            if kind in {"act", "note"} or segment.visibility == "public"
            else None
        )
    if prefix == "memory" and window_id and subject_id:
        from ling.domains.audience import AudienceSnapshot
        from ling.domains.memory_sources import active_source, effective_retention_days
        from ling.infra.memory_privacy import open_purge_exists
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
            policy = await published_memory_policy(session)
            days = effective_retention_days(memory, max_retention_days=policy.max_retention_days)
            if memory.created_at + timedelta(days=days) > now:
                return memory.visibility
    return None
