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
    prepare_by: datetime | None = None

    def help(self) -> str:
        if not self.editable:
            return ""
        bound = (
            self.earliest.astimezone(t.resolve_zone(self.zone)).isoformat() if self.earliest else ""
        )
        instruction = NIGHT_INSTRUCTION + (f"明日最早占用从 {bound} 开始。" if bound else "")
        if self.prepare_by:
            instant = self.prepare_by.astimezone(t.resolve_zone(self.zone)).isoformat()
            instruction += f"日历中最早需要准备的时刻为 {instant}，可结合情况提前收尾。"
        return instruction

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
    earliest = prepare_by = None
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
        starts = [a.start_at for a in commitments if a.end_at > start and a.start_at < end]
        prepare_by = min((
            a.prepare_at for a in commitments
            if a.prepare_at and a.prepare_at > now and a.start_at < end and a.end_at > start
        ), default=None)
        if next_item:
            starts.append(t._aware(next_item))
        earliest = min(starts, default=None)
    return Nights(
        day, zone, routine, view.previous, tonight, int(following or 0), allowed, earliest,
        prepare_by,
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
        t.clear_heading(following)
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


def planned_bounds(plan: DayPlanRow) -> tuple[datetime, datetime] | None:
    """The original proposal, including an unstarted night paused by a new duty."""
    if not plan.night:
        return None
    return interval(plan.night.get("calendar_base", plan.night))


async def reconcile_calendar_night(
    db: AsyncSession, plan: DayPlanRow, *, now: datetime, revision: int, omit: tuple[str, ...] = (),
) -> bool:
    """Protect a new appointment without inferring sleep, attendance or a new bedtime."""
    from ling.domains.agenda.calendar import CALENDAR_SOURCE, valid_preparation

    base = planned_bounds(plan)
    if not base or not plan.night or base[0] <= now:
        return False
    bed, original_wake = base
    original = plan.night.get("calendar_base", plan.night)
    old = await db.scalar(select(ScheduleSegmentRow).where(
        ScheduleSegmentRow.plan_id == plan.id,
        ScheduleSegmentRow.status == "current", ScheduleSegmentRow.anchor_kind == "sleep",
        ScheduleSegmentRow.source == "model", ScheduleSegmentRow.start_at == bed,
    ).with_for_update())
    if old is None and "calendar_base" not in plan.night:
        return False
    fixed = await t.load_commitment_anchors(
        db, actor_id=plan.actor_id, window_start=bed, window_end=original_wake,
    )
    limits = [
        event.start_at for event in fixed if event.source_id not in omit
        and event.end_at > bed and event.start_at < original_wake
    ]
    if "calendar_base" in plan.night:
        # Restoring one notice must preserve any later independent choice
        # that occupies the time released by the edit.
        # Tomorrow's plan may still contain a preparation that this very
        # edit just withdrew. Its children belong to the same block.
        blocks = await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.actor_id == plan.actor_id,
            ScheduleSegmentRow.status == "current", ScheduleSegmentRow.anchor_kind == "",
            ScheduleSegmentRow.parent_id.is_(None), ScheduleSegmentRow.start_at < original_wake,
            ScheduleSegmentRow.end_at > bed,
        ).order_by(ScheduleSegmentRow.start_at))
        for block in blocks:
            refs = [ref for ref in block.source_event_ids if isinstance(ref, str)]
            preparation = block.commitment_level != "confirmed" and any(ref.startswith("recurrence:") for ref in refs)
            if preparation and (any(ref in omit for ref in refs) or not await valid_preparation(
                db, actor_id=plan.actor_id, refs=refs, window_start=block.start_at, window_end=block.end_at,
            )):
                continue
            limits.append(t._aware(block.start_at))
            break
    wake = min(limits, default=original_wake)
    if wake == original_wake:
        choice = original
    elif wake > bed and wake >= plan.window_end_at:
        choice = {"bed": original["bed"], "wake": wake.isoformat(), "calendar_base": original}
    else:
        choice = {"open": True, "calendar_base": original}
    if choice == plan.night:
        return False
    if old:
        old.status = "superseded"
        old.revision_ended = revision
    plan.night = choice
    t.clear_heading(plan)
    if not choice.get("open"):
        sources = [f"night:{plan.plan_day}"]
        if choice != original:
            sources.extend([CALENDAR_SOURCE, "reason:routine_conflict"])
        db.add(ScheduleSegmentRow(
            id=new_id("seg"), actor_id=plan.actor_id, plan_id=plan.id,
            kind="sleep", title="预计休息", layer="block", start_at=bed, end_at=wake,
            anchor_kind="sleep", is_leaf=False, commitment_level="tentative", source="model",
            status="current", revision_created=revision, source_event_ids=sources,
            visibility="actor_private", created_at=now, updated_at=now,
        ))
    await db.flush()
    return True


async def released_sleep(db: AsyncSession, actor: str, now: datetime) -> str | None:
    """A wake alone never releases a plan. Only a committed get-up choice can do so."""
    from ling.infra.models import BodyEpisode

    event = BodyEpisode
    records = await db.scalars(select(event.result).where(
        event.actor_id == actor, event.invalidated_at.is_(None),
        event.until <= now, event.until > now - DAY, event.result["got_up"].isnot(None),
    ).order_by(event.until.desc()))
    for facts in records:
        choice = facts.get("got_up")
        if not choice or not datetime.fromisoformat(choice["at"]) <= now < datetime.fromisoformat(choice["end"]):
            continue
        segment = await db.get(ScheduleSegmentRow, choice["segment"])
        if not segment or segment.actor_id != actor or segment.status != "current" or segment.anchor_kind != "sleep":
            continue
        if segment.start_at <= now < segment.end_at:
            return segment.id
        # An evening slice can continue at local midnight on tomorrow's plan.
        # Never release a separate nap, a new evening or a replacement plan.
        plan = await db.get(DayPlanRow, segment.plan_id)
        if not plan or segment.end_at != plan.window_end_at:
            continue
        return await db.scalar(select(ScheduleSegmentRow.id).join(
            DayPlanRow, DayPlanRow.id == ScheduleSegmentRow.plan_id,
        ).where(
            ScheduleSegmentRow.actor_id == actor, ScheduleSegmentRow.status == "current",
            ScheduleSegmentRow.anchor_kind == "sleep", ScheduleSegmentRow.start_at == segment.end_at,
            ScheduleSegmentRow.end_at > now, DayPlanRow.window_start_at == segment.end_at,
            DayPlanRow.actor_id == actor,
        ).order_by(ScheduleSegmentRow.end_at, ScheduleSegmentRow.id).limit(1))
    return None
