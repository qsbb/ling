"""Private performed actions, independently of the schedule text and presentation."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.evidence_kinds import schedule_choice, schedule_outcome
from ling.infra.models import ActivityRow, BodyEpisode, ScheduleSegmentRow


@dataclass(frozen=True)
class BodyAction:
    event_id: str
    activity_id: str
    segment_id: str
    occurred_at: datetime
    kind: str
    outcome: str


async def verified_actions(
    session: AsyncSession, rows: Sequence[ActivityRow], *, actor_id: str, persona_id: str,
    visible: dict[str, ScheduleSegmentRow], now: datetime, window_start: datetime, window_end: datetime,
) -> tuple[BodyAction, ...]:
    """Use only the caller's permitted segments. Stopping cannot undo an earlier action."""
    selected = {
        row.id: row for row in rows
        if row.actor_id == actor_id and row.origin == "simulated" and row.schedule_segment_id in visible
        and schedule_choice(row) == "body" and row.simulation_observed_at
        and (schedule_outcome(row) in {"simulating", "simulated"} or row.state in {"paused", "cancelled", "failed"})
    }
    if not selected:
        return ()
    event = BodyEpisode
    records = await session.execute(
        select(
            event.id, event.activity_id, event.segment_id, event.occurred_at,
            event.proposal["kind"].astext, event.result["outcome"].astext,
        ).where(
            event.activity_id.in_(selected.keys()), event.actor_id == actor_id,
            event.persona_id == persona_id,
            event.invalidated_at.is_(None), event.occurred_at <= now,
            event.occurred_at >= window_start, event.occurred_at < window_end,
        ).order_by(event.occurred_at, event.id)
    )
    actions = []
    for eid, key, segment_id, at, kind, outcome in records:
        row = selected[key]
        segment = visible.get(segment_id)
        if (
            not segment or segment.id != segment_id or segment.actor_id != actor_id or segment.status != "current"
            or row.schedule_segment_id != segment_id or not row.started_at or at < row.started_at
            or (row.ended_at is not None and at > row.ended_at)
            or not row.simulation_observed_at or at > row.simulation_observed_at
            or not segment.start_at <= at < segment.end_at
            or kind in {"sleep", "rest"} or not kind or outcome not in {"done", "partial"}
        ):
            continue
        actions.append(BodyAction(eid, key, segment_id, at, kind, outcome))
    return tuple(actions)
