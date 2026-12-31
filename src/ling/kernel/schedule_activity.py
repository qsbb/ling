"""One decision per original schedule occurrence, with revocable inputs."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.activity.service import ActivityService, ActivityView
from ling.domains.agenda.calendar import calendar_source_refs, pin_for_plan
from ling.domains.agenda.planning_projection import uses_private_wish
from ling.domains.agenda.timeline import (
    BoundarySegment,
    BoundaryView,
    boundary_view,
    calendar_occurrence,
)
from ling.domains.delivery_keys import digest
from ling.domains.evidence_kinds import schedule_choice, schedule_outcome, schedule_sources
from ling.domains.presence.service import SCENE_REFRESH_REASON_SEGMENT, PresenceService
from ling.infra.agenda_source_refs import stale_schedule_observations
from ling.infra.models import ActivityRow, DayPlanRow, SceneCommitRow, ScheduleSegmentRow
from ling.settings.service import published_life_policy


async def serialize(db: AsyncSession, actor: str) -> None:
    """Serialize short boundary/decision writes. Never hold this lock over inference."""
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("schedule:" + actor, 0))))


@dataclass(frozen=True)
class Slot:
    occurrence: BoundarySegment
    steps: tuple[BoundarySegment, ...]

    @property
    def private_calendar(self) -> bool:
        return bool(self.occurrence.recurrence_id) or any(
            calendar_source_refs(item.source_refs) for item in (self.occurrence, *self.steps)
        )

    @property
    def from_wish(self) -> bool:
        return any(uses_private_wish(item.source_refs) for item in (self.occurrence, *self.steps))

    def retry_basis(self, epoch: int | None) -> str:
        # The queue needs to identify this occurrence, not keep its private title or agenda.
        return digest([epoch, [
            (block.segment_id, block.plan_id, block.start_at.isoformat(), block.end_at.isoformat(),
             block.title, block.detail, block.kind, block.place_id, block.visibility, block.source_refs)
            for block in (self.occurrence, *self.steps)
        ]])

    def still_matches(self, view: BoundaryView) -> bool:
        # A new child can add information later without undoing the original decision.
        path = ((view.occurrence,) + view.steps) if view.occurrence else ()
        previous = (self.occurrence,) + self.steps
        return len(path) >= len(previous) and all(
            replace(item, is_leaf=old.is_leaf) == old
            for item, old in zip(path, previous, strict=False)
        )

    def details(self) -> dict:
        data: dict = {}
        if self.occurrence.detail:
            data["计划细节（尚未执行）"] = self.occurrence.detail
        if self.steps:
            data["眼前的步骤（仍是计划）"] = [
                {"安排": item.title, **({"细节": item.detail} if item.detail else {})} for item in self.steps
            ]
        return data

    async def resolve(self, db: AsyncSession, actor: str, activity_id: str, choice: str, now: datetime) -> bool:
        if not self.occurrence.start_at <= now < self.occurrence.end_at:
            return False
        return await ActivityService(db, actor_id=actor).resolve_schedule_choice(
            activity_id, segment_id=self.occurrence.segment_id, choice=choice, now=now,
            step_ids=tuple(item.segment_id for item in self.steps),
            simulation_action="固定安排" if self.private_calendar else self.occurrence.title,
        )


async def slot(
    db: AsyncSession, actor: str, activity_id: str, now: datetime, *,
    expected: Slot | None = None, lock: bool = False,
) -> Slot | None:
    if lock:
        await serialize(db, actor)
        if expected and expected.private_calendar and not await pin_for_plan(db, actor):
            return None
        if expected is not None:
            await db.get(DayPlanRow, expected.occurrence.plan_id, with_for_update=True, populate_existing=True)
    view = await boundary_view(db, actor_id=actor, now=now)
    if not view.occurrence or (expected and not expected.still_matches(view)):
        return None
    activity = await db.get(ActivityRow, activity_id, populate_existing=True)
    if (
        not activity or activity.actor_id != actor or activity.schedule_segment_id != view.occurrence.segment_id
        or activity.state not in {"proposed", "running"} or activity.origin != "simulated"
        or (view.occurrence.recurrence_id and view.occurrence.recurrence_id not in activity.source_event_ids)
        or schedule_choice(activity) is not None
    ):
        return None
    return Slot(view.occurrence, view.steps)


async def sources_valid(db: AsyncSession, actor: str, item: ActivityView, now: datetime) -> bool:
    return not await stale_schedule_observations(
        db, actor_id=actor, now=now, segment_ids=schedule_sources(item),
    )


async def clock_end(db: AsyncSession, actor: str, item: ActivityView) -> tuple[bool, datetime | None]:
    """Recheck an overnight slice against its continuing source before settlement."""
    if not item.schedule_segment_id or not any(
        isinstance(ref, str) and ref.startswith("recurrence:") for ref in item.source_event_ids
    ):
        return True, None
    row = await db.get(ScheduleSegmentRow, item.schedule_segment_id, populate_existing=True)
    if not row or row.actor_id != actor:
        return False, None
    live = await calendar_occurrence(db, actor_id=actor, row=row, now=item.started_at or row.start_at)
    if not live or live.recurrence_id not in item.source_event_ids:
        # Do not promote an observation made under a withdrawn rule into a result.
        return False, None
    return True, live.end_at


_SCENES = {
    "rest": "rest", "social": "chat", "errand": "errand", "walk": "errand",
    "commute": "errand", "exercise": "errand", "free": "unknown",
}


async def scene(
    db: AsyncSession, actor: str, activity_id: str, occurrence: BoundarySegment, now: datetime,
) -> str | None:
    row = await db.get(ActivityRow, activity_id, with_for_update=True, populate_existing=True)
    if not row or row.actor_id != actor or schedule_outcome(row) != "simulating":
        return None  # An actual foreground receipt can have interrupted this activity.
    if schedule_choice(row) == "body":
        # 一口水可以记进经历，但不能据此持续占用整个时段。休息和睡眠另按身体时钟处理。
        return None
    policy = await published_life_policy(db)
    presence = PresenceService(db, actor_id=actor, policy=policy)
    current = await presence.scene(now=now)
    target = _SCENES.get(occurrence.kind, "focus")
    ttl = min(timedelta(minutes=policy.scene_ttl_minutes), occurrence.end_at - now)
    if ttl <= timedelta(0):
        return None
    source = f"schedule_segment:{occurrence.segment_id}"
    committed = await db.get(SceneCommitRow, actor) if occurrence.recurrence_id else None
    if (
        current.state != target or current.activity_id != activity_id or source not in current.source_event_ids
        or (committed and committed.valid_until and committed.valid_until > occurrence.end_at)
    ):
        await presence.commit_scene(
            state=target, origin="simulated", activity_id=activity_id,
            place_id=occurrence.place_id, source_event_ids=[source],
            now=now, ttl=ttl,
        )
        return f"scene:{target}"
    if await presence.refresh_scene_ttl(
        reason=SCENE_REFRESH_REASON_SEGMENT, activity_running=True, now=now, ttl=ttl,
    ):
        return "scene:ttl"
    return None
