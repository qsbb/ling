"""Read-only schedule provenance shared by activity, work, presence and intent."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.evidence_kinds import schedule_choice, schedule_outcome, schedule_sources
from ling.infra.agenda_source_refs import stale_schedule_observations
from ling.infra.models import ActivityRow, AgendaPlanRow, BodyEpisode, ScheduleSegmentRow, utcnow

CALENDAR_SOURCE = "life_calendar"


def legacy_plans_at(actor: str, now: datetime) -> Select[tuple[AgendaPlanRow]]:
    """旧模拟活动的有效时段。主人的日历约定不意味着角色出席。"""
    return select(AgendaPlanRow).where(
        AgendaPlanRow.actor_id == actor,
        AgendaPlanRow.state.in_(("planned", "active")),
        AgendaPlanRow.calendar_title.is_(None),
        AgendaPlanRow.start_at <= now,
        AgendaPlanRow.end_at > now,
    )


async def legacy_window_end(db: AsyncSession, actor: str, plan_id: str, now: datetime) -> datetime | None:
    query = legacy_plans_at(actor, now).where(AgendaPlanRow.id == plan_id)
    return await db.scalar(query.with_only_columns(AgendaPlanRow.end_at))


def calendar_source_refs(refs: object) -> bool:
    """Identify private data before legacy projection and its hidden counters."""
    if not isinstance(refs, (list, tuple)):
        return False
    return any(
        isinstance(value, str) and (
            value == CALENDAR_SOURCE or value.startswith(("recurrence:", "agenda_plan:lcal_", "calendar_revision:"))
        )
        for value in refs
    )


async def schedule_current(db: AsyncSession, activity: ActivityRow, *, now: datetime) -> bool:
    ids = schedule_sources(activity)
    if not ids:
        return True
    source = None
    if activity.state in {"running", "proposed"}:
        source = next((
            ref for ref in activity.source_event_ids or ()
            if isinstance(ref, str) and ref.startswith("recurrence:")
        ), None)
    return not await stale_schedule_observations(
        db, actor_id=activity.actor_id, now=now, segment_ids=ids, active_occurrence=source,
    )


async def body_rest_ended(db: AsyncSession, activity: ActivityRow, *, now: datetime) -> bool:
    """A witnessed nap can end between ticks, well before the surrounding schedule block."""
    if schedule_choice(activity) != "body" or activity.simulation_observed_at is None:
        return False
    # Match the observation selected by ActivityService.refresh_simulation, not an earlier break.
    end = await db.scalar(select(BodyEpisode.until).where(
        BodyEpisode.actor_id == activity.actor_id, BodyEpisode.activity_id == activity.id,
        BodyEpisode.segment_id == activity.schedule_segment_id,
        BodyEpisode.occurred_at == activity.simulation_observed_at,
        BodyEpisode.invalidated_at.is_(None), BodyEpisode.result["outcome"].astext.in_(("done", "partial")),
    ).order_by(BodyEpisode.id.desc()).limit(1))
    return end is not None and end <= now


async def segment_visibility(session: AsyncSession, *, actor: str, key: str, kind: str) -> str | None:
    """A work or intent must still have a visible, explicitly chosen source."""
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
