"""One optional night choice per evening. The display calendar clips its one segment."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda import timeline as t
from ling.infra.models import ActorRoutineRow, DayPlanRow, ScheduleSegmentRow
from ling.infra.security import new_id

DAY = timedelta(days=1)
NIGHT_INSTRUCTION = (
    "结合习惯、精力、今天的进展和明早安排决定今晚何时休息。可在顶层给 night=[带时区的就寝时间,"
    '次日起床时间]（可过午夜才睡）或 night="open" 暂不安排。省略沿用原作息。'
    "仅今晚的预计休息可变，昨夜和约定不动。不要写 sleep 活动。"
)


def interval(choice: dict) -> tuple[datetime, datetime] | None:
    if choice.get("open"):
        return None
    return datetime.fromisoformat(choice["bed"]), datetime.fromisoformat(choice["wake"])


def valid(plan: DayPlanRow | None, zone: str, revision: int) -> dict | None:
    if plan and plan.timezone == zone and plan.routine_revision == revision:
        return plan.night
    return None


@dataclass(frozen=True)
class Windows:
    day: date
    zone: str
    routine: t.RoutineSnapshot
    previous: dict | None
    tonight: dict | None

    @property
    def wake_minute(self) -> int | None:
        if self.previous is None:
            return (
                self.routine.wake_minute
                if self.routine.wake_minute != self.routine.rest_minute
                else None
            )
        bounds = interval(self.previous)
        if not bounds:
            return None
        wake = bounds[1].astimezone(t.resolve_zone(self.zone))
        return wake.hour * 60 + wake.minute

    @property
    def rest_minute(self) -> int:
        if self.tonight is None:
            return (
                self.routine.rest_minute
                if self.routine.wake_minute != self.routine.rest_minute
                else 0
            )
        bounds = interval(self.tonight)
        if bounds:
            bed = bounds[0].astimezone(t.resolve_zone(self.zone))
            if bed.date() == self.day:
                return bed.hour * 60 + bed.minute
        return 0  # No evening cutoff before midnight.

    def anchors(self, change: dict | None = None) -> list[t.Anchor]:
        """Constraints for both sides of today, including a previous day's single segment."""
        start, end = t.plan_day_window(self.day, self.zone)
        result = []
        for anchor in t.sleep_anchors_for_day(self.day, self.zone, self.routine):
            morning = (
                anchor.start_at == start or self.routine.rest_minute < self.routine.wake_minute
            )
            if (self.previous if morning else change or self.tonight) is None:
                result.append(anchor)
        for choice in (self.previous, change or self.tonight):
            bounds = interval(choice) if choice else None
            if bounds and t.overlaps(*bounds, start, end):
                result.append(
                    t.Anchor(
                        "sleep",
                        max(start, bounds[0]),
                        min(end, bounds[1]),
                        "预计休息",
                        source_id="night_projection",
                    )
                )
        return sorted(result, key=lambda item: item.start_at)


async def windows(db: AsyncSession, actor: str, day: date, zone: str) -> Windows:
    """Read both choices together. A new transaction must see changes made during model calls."""
    routine = await t._routine_snapshot(db, actor)
    choices = {
        d: value
        for d, value in (
            await db.execute(
                select(DayPlanRow.plan_day, DayPlanRow.night).where(
                    DayPlanRow.actor_id == actor,
                    DayPlanRow.plan_day.in_([day - DAY, day]),
                    DayPlanRow.timezone == zone,
                    DayPlanRow.routine_revision == routine.revision,
                )
            )
        ).all()
    }
    return Windows(day, zone, routine, choices.get(day - DAY), choices.get(day))


@dataclass(frozen=True)
class Nights(Windows):
    next_revision: int
    editable: bool
    earliest: datetime | None

    def help(self) -> str:
        if not self.editable:
            return ""
        bound = (
            self.earliest.astimezone(t.resolve_zone(self.zone)).isoformat() if self.earliest else ""
        )
        return NIGHT_INSTRUCTION + (f"明日最早占用从 {bound} 开始。" if bound else "")

    def propose(self, raw: object, now: datetime) -> dict | None:
        if raw is None:
            return None
        if not self.editable:
            raise t.OutlineValidationError(["当前夜间时段不可调整"])
        if raw == "open":
            return {"open": True}
        if not isinstance(raw, list) or len(raw) != 2:
            raise t.OutlineValidationError(["night 需要就寝与起床两个时间"])
        bed, wake = (t._parse_iso_minute(x, "night") for x in raw)
        beginning, midnight = t.plan_day_window(self.day, self.zone)
        if (
            bed < beginning
            or bed <= now
            or wake <= bed
            or wake < midnight
            or t.plan_day_for(wake, self.zone) != self.day + DAY
            or (self.earliest and wake > self.earliest)
        ):
            raise t.OutlineValidationError(["夜间时段须从未来开始，在次日已有安排前结束"])
        return {"bed": bed.isoformat(), "wake": wake.isoformat()}


async def snapshot(db: AsyncSession, actor: str, day: date, zone: str, now: datetime) -> Nights:
    view = await windows(db, actor, day, zone)
    routine, tonight = view.routine, view.tonight
    row = await db.get(ActorRoutineRow, actor)
    following = await db.scalar(
        select(DayPlanRow.revision).where(
            DayPlanRow.actor_id == actor,
            DayPlanRow.plan_day == day + DAY,
        )
    )
    allowed = (not row or row.source == "default") and routine.rest_minute > routine.wake_minute
    earliest = None
    old = interval(tonight) if tonight else None
    planned = old[0] if old else t.local_minute_instant(day, routine.rest_minute, zone)
    allowed = allowed and now < planned
    if allowed:
        start, end = t.plan_day_window(day + DAY, zone)
        commitments = await t.load_commitment_anchors(
            db, actor_id=actor, window_start=start, window_end=end
        )
        next_item = await db.scalar(
            select(func.min(ScheduleSegmentRow.start_at)).where(
                ScheduleSegmentRow.actor_id == actor,
                ScheduleSegmentRow.status == "current",
                ScheduleSegmentRow.start_at >= start,
                ScheduleSegmentRow.start_at < end,
                (ScheduleSegmentRow.anchor_kind != "sleep")
                | (
                    (ScheduleSegmentRow.start_at > start) & (ScheduleSegmentRow.start_at != planned)
                ),
            )
        )
        starts = [a.start_at for a in commitments]
        if next_item:
            starts.append(t._aware(next_item))
        earliest = min(starts, default=None)
    return Nights(
        day, zone, routine, view.previous, tonight, int(following or 0), allowed, earliest
    )


async def check_current(
    db: AsyncSession, actor: str, nights: Nights, now: datetime, *, changing: bool
) -> None:
    # Both dates share the same lock at their seam, even when tomorrow has no row yet.
    for day in (nights.day - DAY, nights.day):
        key = func.hashtextextended(f"ling:agenda:night:{actor}:{day}", 0)
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(key))):
            raise t.StaleRevisionError("night_busy")
    current = await snapshot(db, actor, nights.day, nights.zone, now)
    if (
        current.previous != nights.previous
        or current.tonight != nights.tonight
        or current.routine != nights.routine
        or (changing and current != nights)
    ):
        raise t.StaleRevisionError("night_changed")


async def replace_night(
    db: AsyncSession,
    plan: DayPlanRow,
    nights: Nights,
    change: dict,
    now: datetime,
    revision: int,
    *,
    moving: list[str] | None = None,
) -> None:
    """Inside the caller's savepoint. Don't create a plan for tomorrow or move its activities."""
    actor, day = plan.actor_id, plan.plan_day
    following = await db.scalar(
        select(DayPlanRow)
        .where(
            DayPlanRow.actor_id == actor,
            DayPlanRow.plan_day == day + DAY,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (following.revision if following else 0) != nights.next_revision:
        raise t.StaleRevisionError("next_day_changed")
    start, midnight = t.plan_day_window(day, nights.zone)
    old = list(
        await db.scalars(
            select(ScheduleSegmentRow)
            .where(
                ScheduleSegmentRow.actor_id == actor,
                ScheduleSegmentRow.status == "current",
                ScheduleSegmentRow.anchor_kind == "sleep",
                ((ScheduleSegmentRow.plan_id == plan.id) & (ScheduleSegmentRow.start_at > start))
                | (
                    (ScheduleSegmentRow.plan_id == following.id)
                    & (ScheduleSegmentRow.start_at == midnight)
                    if following
                    else False
                ),
            )
            .with_for_update()
        )
    )
    for row in old:
        if t._aware(row.start_at) <= now or row.source == "user":
            raise t.StaleRevisionError("night_started")
        row.status = "superseded"
        row.revision_ended = revision if row.plan_id == plan.id else nights.next_revision + 1
        row.updated_at = now
    if following:
        following.revision += 1
        following.updated_at = now
    plan.night = change
    await db.flush()
    bounds = interval(change)
    if not bounds:
        return
    bed, wake = bounds
    conflict = await db.scalar(
        select(ScheduleSegmentRow.id)
        .where(
            ScheduleSegmentRow.actor_id == actor,
            ScheduleSegmentRow.status == "current",
            ScheduleSegmentRow.start_at < wake,
            ScheduleSegmentRow.end_at > bed,
            ScheduleSegmentRow.id.not_in(moving or []),
        )
        .limit(1)
    )
    if (
        bed <= now
        or conflict
        or await t.load_commitment_anchors(db, actor_id=actor, window_start=bed, window_end=wake)
    ):
        raise t.StaleRevisionError("night_conflict")
    db.add(
        ScheduleSegmentRow(
            id=new_id("seg"),
            actor_id=actor,
            plan_id=plan.id,
            kind="sleep",
            title="预计休息",
            layer="block",
            start_at=bed,
            end_at=wake,
            anchor_kind="sleep",
            is_leaf=False,
            commitment_level="tentative",
            source="model",
            status="current",
            revision_created=revision,
            source_event_ids=[f"night:{day}"],
            visibility="actor_private",
            created_at=now,
            updated_at=now,
        )
    )
    await db.flush()
