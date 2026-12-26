"""Rest observations for already visible schedule segments, shared by both life views."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.v1 import TimelineRestPeriod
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


async def load_rest_periods(
    session: AsyncSession, segments: Sequence[ScheduleSegmentRow], *,
    actor_id: str, subject_id: str, now: datetime,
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
