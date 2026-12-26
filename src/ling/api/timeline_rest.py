"""Verified body observations for already visible schedule segments."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import TimelineBodyAction, TimelineRestPeriod
from ling.domains.activity_phrasing import observed_body_action
from ling.domains.evidence_kinds import schedule_choice, schedule_outcome
from ling.domains.persona.service import active_persona_id
from ling.domains.presence.clock import interval
from ling.infra.agenda_source_refs import stale_schedule_observations
from ling.infra.models import (
    ActivityRow,
    BodyEpisode,
    DayPlanRow,
    PresenceState,
    ScheduleSegmentRow,
)
from ling.kernel.schedule_visibility import excluded_commitments

RestPeriods = dict[str, list[TimelineRestPeriod]]


async def load_body_actions(
    session: AsyncSession, rows: Sequence[ActivityRow], *, actor_id: str,
    visible: dict[str, ScheduleSegmentRow], now: datetime, window_start: datetime, window_end: datetime,
) -> dict[str, list[TimelineBodyAction]]:
    """Read only the kind, result and time. A plan title cannot establish an intake."""
    selected = {
        row.id: row for row in rows
        if row.actor_id == actor_id and row.origin == "simulated" and row.schedule_segment_id in visible
        and schedule_choice(row) == "body" and row.simulation_observed_at
        # A stopped activity does not prove completion or undo an earlier recorded action.
        and (schedule_outcome(row) in {"simulating", "simulated"} or row.state in {"paused", "cancelled", "failed"})
    }
    if not selected:
        return {}
    event = BodyEpisode
    records = await session.execute(
        select(
            event.activity_id, event.segment_id, event.occurred_at,
            event.proposal["kind"].astext, event.result["outcome"].astext,
        ).where(
            event.activity_id.in_(selected.keys()), event.actor_id == actor_id,
            event.persona_id == await active_persona_id(session),
            event.invalidated_at.is_(None), event.occurred_at <= now,
            event.occurred_at >= window_start, event.occurred_at < window_end,
        ).order_by(event.occurred_at, event.id)
    )
    actions: dict[str, list[TimelineBodyAction]] = {}
    for key, segment_id, at, kind, outcome in records:
        row = selected[key]
        if (
            row.schedule_segment_id != segment_id or not row.started_at or at < row.started_at
            or (row.ended_at is not None and at > row.ended_at)
            or not row.simulation_observed_at or at > row.simulation_observed_at
            or not visible[segment_id].start_at <= at < visible[segment_id].end_at
            or kind in {"sleep", "rest"}
        ):
            continue
        if description := observed_body_action(kind, outcome):
            actions.setdefault(key, []).append(TimelineBodyAction(description=description, occurred_at=at))
    return actions


async def load_rest_periods(
    session: AsyncSession, segments: Sequence[ScheduleSegmentRow], *,
    actor_id: str, subject_id: str, now: datetime,
    linked_activities: dict[str, str | None] | None = None,
) -> RestPeriods:
    """Owner only. Never associate a rest using the planned time or a similar title."""
    visible = {
        row.id: row for row in segments
        if row.actor_id == actor_id and row.status == "current" and row.start_at <= now
    }
    if not visible:
        return {}
    # sleep_span() may keep one body episode across the two halves of a night.
    # Include its actual start only after the second half has begun.
    seams = {row.start_at: row for row in visible.values() if row.anchor_kind == "sleep"}
    segment = ScheduleSegmentRow
    event = BodyEpisode
    continuation = and_(
        segment.anchor_kind == "sleep", segment.end_at == DayPlanRow.window_end_at,
        segment.end_at.in_(seams.keys()), event.until > segment.end_at,
    )
    query = (
        select(event, segment, continuation.label("crosses_midnight"))
        .join(segment, segment.id == event.segment_id)
        .join(DayPlanRow, DayPlanRow.id == segment.plan_id)
        .outerjoin(ActivityRow, ActivityRow.id == event.activity_id)
        .where(
            event.actor_id == actor_id,
            event.persona_id == await active_persona_id(session),
            event.invalidated_at.is_(None),
            event.occurred_at <= now, event.until > event.occurred_at,
            event.until > min(row.start_at for row in visible.values()),
            segment.actor_id == actor_id, segment.status == "current",
            DayPlanRow.actor_id == actor_id,
            segment.start_at <= event.occurred_at, segment.end_at > event.occurred_at,
            or_(segment.id.in_(visible.keys()), continuation),
            or_(
                and_(event.activity_id.is_(None), segment.anchor_kind == "sleep"),
                and_(
                    ActivityRow.actor_id == actor_id,
                    ActivityRow.schedule_segment_id == segment.id,
                    ActivityRow.origin == "simulated",
                    ActivityRow.started_at <= event.occurred_at,
                ),
            ),
        )
        .order_by(event.occurred_at, event.id)
    )
    records = (await session.execute(query)).all()
    other = [row for _, row, _ in records if row.id not in visible]
    hidden: set[str] = set()
    if other:
        hidden = await excluded_commitments(session, other, actor_id=actor_id, subject_id=subject_id)
        hidden.update(await stale_schedule_observations(session, actor_id=actor_id, rows=other, now=now))
    body = None
    result: RestPeriods = {}
    for episode, source, crosses_midnight in records:
        if source.id in hidden or episode.until is None or episode.result.get("outcome") != "done":
            continue
        kind = episode.proposal.get("kind")
        if kind not in ("sleep", "rest"):
            continue
        ended = episode.until <= now
        if not ended:
            if body is None:
                body = await session.scalar(select(PresenceState.body).where(PresenceState.actor_id == actor_id)) or {}
            if body.get("episode") != episode.id or interval(body, now) != kind:
                continue
        period = TimelineRestPeriod(
            kind=kind, started_at=episode.occurred_at,
            activity_id=episode.activity_id if (
                linked_activities and episode.activity_id and linked_activities.get(episode.activity_id) == source.id
            ) else None,
            ended_at=episode.until if ended else None,
            valid_until=None if ended else episode.until,
            interrupted=ended and episode.result.get("interrupted") is True,
        )
        if source.id in visible:
            result.setdefault(source.id, []).append(period)
        following = seams.get(source.end_at)
        if crosses_midnight and following and following.plan_id != source.plan_id:
            result.setdefault(following.id, []).append(period)
    return result
