"""Read an actor's confirmed templates and changes without materializing future days."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.calendar_rules import (
    DAY,
    Adjustment,
    Occurrence,
    Schedule,
    ScheduleState,
    dates,
)
from ling.infra.local_time import resolve_local_minute
from ling.infra.models import ScheduleCalendarChangeRow


@dataclass(frozen=True)
class CalendarNote:
    day: date
    category: str
    explanation: str
    schedule_id: str
    adjustment_id: str


@dataclass(frozen=True)
class Version:
    since: datetime
    state: ScheduleState | None


def _next_version(previous: ScheduleState | None, row: ScheduleCalendarChangeRow) -> Version:
    if row.action == "cancel":
        return Version(row.effective_at, None)
    if row.action == "save":
        spec = Schedule(id=row.schedule_id, revision=row.revision, **row.payload)
        changes = previous.adjustments if previous else ()
    else:
        assert previous is not None
        spec = previous.schedule.model_copy(update={"revision": row.revision})
        changes = previous.adjustments
        if row.action == "restore":
            changes = tuple(c for c in changes if c.id != row.adjustment_id)
        else:
            assert row.action == "adjust" and row.adjustment_id is not None
            adjustment = Adjustment(id=row.adjustment_id, schedule_id=row.schedule_id, **row.payload)
            changes = (*changes, adjustment)
    return Version(row.effective_at, ScheduleState(spec, changes))


def _periods(
    versions: tuple[Version, ...], window_start: datetime, window_end: datetime,
) -> Iterator[tuple[ScheduleState, datetime, datetime]]:
    for index, version in enumerate(versions):
        if version.since >= window_end:
            break
        if version.state is None:
            continue
        until = versions[index + 1].since if index + 1 < len(versions) else window_end
        if until > max(window_start, version.since):
            yield version.state, version.since, until


@dataclass(frozen=True)
class CalendarBook:
    versions: dict[str, tuple[Version, ...]]

    def current(self, identifier: str) -> ScheduleState | None:
        history = self.versions.get(identifier)
        return history[-1].state if history else None

    def changed(self, row: ScheduleCalendarChangeRow) -> CalendarBook:
        current = self.current(row.schedule_id)
        history = self.versions.get(row.schedule_id, ())
        version = _next_version(current, row)
        return CalendarBook({**self.versions, row.schedule_id: (*history, version)})

    def expand(self, window_start: datetime, window_end: datetime) -> Iterator[Occurrence]:
        # One shift is at most one local day. Read a complete crossing shift,
        # including a DST fold and edits that occurred just outside this view.
        start, end = window_start - 2 * DAY, window_end + 2 * DAY
        for versions in self.versions.values():
            parts: dict[str, list[Occurrence]] = {}
            for state, since, until in _periods(versions, start, end):
                for item in state.expand(max(since, start), min(until, end)):
                    left, right = max(item.start_at, since), min(item.end_at, until)
                    if left >= right:
                        continue
                    spans = parts.setdefault(item.source_id, [])
                    if spans and spans[-1].end_at == left:
                        # Changing a different slot during the night must not
                        # restart this one, or erase its original start time.
                        left = spans.pop().start_at
                    elif spans:
                        item = replace(item, key=f"{item.key}:p{int(left.timestamp())}")
                    spans.append(replace(item, start_at=left, end_at=right))
            for spans in parts.values():
                for value in spans:
                    if value.start_at < window_end and value.end_at > window_start:
                        yield value

    def notes(
        self, window_start: datetime, window_end: datetime, timezone: str,
    ) -> Iterator[CalendarNote]:
        shown_zone = ZoneInfo(timezone)
        for versions in self.versions.values():
            seen: set[tuple[date, str]] = set()
            for state, since, until in _periods(versions, window_start, window_end):
                spec = state.schedule
                zone = ZoneInfo(spec.timezone)
                first = max(spec.date_start, max(window_start, since).astimezone(zone).date())
                last = min(spec.date_end, min(window_end, until).astimezone(zone).date())
                for day in dates(first, last):
                    start = max(since, window_start, resolve_local_minute(day, 0, zone))
                    end = min(until, window_end, resolve_local_minute(day, 1440, zone))
                    if start >= end:
                        continue
                    for change in state.adjustments:
                        label = _explanation(change, state, day)
                        if not label:
                            continue
                        # A date in the calendar's own zone can cover two
                        # different viewer dates. Never copy the date label.
                        for shown in dates(start.astimezone(shown_zone).date(), end.astimezone(shown_zone).date()):
                            if resolve_local_minute(shown, 0, shown_zone) >= end or (shown, change.id) in seen:
                                continue
                            seen.add((shown, change.id))
                            yield CalendarNote(
                                shown, spec.category, f"{spec.title} · {label}", spec.id, change.id,
                            )


def _explanation(change: Adjustment, state: ScheduleState, day: date) -> str | None:
    if day == change.target_day:
        if change.action == "move":
            return f"由 {change.date_start} 调至今天，{change.source}"
        week = state.teaching_week(change.date_start)
        week_label = f"第 {week} 教学周" if week else ""
        return f"按{week_label} {change.date_start} 的安排，{change.source}"
    if not change.date_start <= day <= change.date_end or change.action == "borrow":
        return None
    if change.action == "move":
        return f"调至 {change.target_day}，{change.source}"
    label = {"holiday": "放假", "leave": "请假", "skip": "暂停", "override": "调整", "add": "新增"}
    return f"{label[change.action]} · {change.source}"


def calendar_book(changes: Iterable[ScheduleCalendarChangeRow]) -> CalendarBook:
    history: dict[str, list[Version]] = {}
    for row in changes:
        versions = history.setdefault(row.schedule_id, [])
        state = versions[-1].state if versions else None
        version = _next_version(state, row)
        # Several changes in one transaction can share an effective instant.
        if versions and version.since == versions[-1].since:
            versions.pop()
        versions.append(version)
    return CalendarBook({key: tuple(versions) for key, versions in history.items()})


async def load_book(session: AsyncSession, actor_id: str) -> CalendarBook:
    row = ScheduleCalendarChangeRow
    changes = await session.scalars(
        select(row).where(row.actor_id == actor_id, row.action != "replay")
        .order_by(row.schedule_id, row.revision)
    )
    return calendar_book(changes)


def check_change(state: ScheduleState, change: Adjustment, now: datetime) -> None:
    rule = state.schedule
    change.check(rule)
    zone = ZoneInfo(rule.timezone)
    today = now.astimezone(zone).date()
    if (change.action != "borrow" and change.date_end < today) or (
        change.target_day and change.target_day < today
    ):
        raise ValueError("不能调整已经过去的日期")
    original = change.date_start
    if change.action in ("move", "borrow"):
        assert change.target_day is not None
        slots = [
            s for s in state.template(original) if not change.slot_id or change.slot_id == s.id
        ]
        if not slots:
            raise ValueError("原日期没有对应班次或课程，请检查教学周和轮换日期")
        if change.action == "move":
            if any(
                c.action == "move" and c.date_start == original
                and any(not c.slot_id or c.slot_id == s.id for s in slots)
                for c in state.adjustments
            ):
                raise ValueError("这次安排已调往别日，请先恢复原调动")
            if any(resolve_local_minute(original, s.start_minute, zone) <= now for s in slots):
                raise ValueError("原安排已开始，请单独选择还没开始的时段")
        if any(
            resolve_local_minute(
                change.target_day,
                s.start_minute if change.start_minute is None else change.start_minute,
                zone,
            ) <= now
            for s in slots
        ):
            raise ValueError("目标时段已经开始")
    if change.action in ("skip", "override") and (change.slot_id or change.occurrence_id):
        matched = [
            item for item in state.day(original)
            if change.applies(original, item.slot_id)
            and (not change.occurrence_id or (
                change.occurrence_id.partition(":p")[0] == item.source_id.partition(":p")[0]
            ))
        ]
        if not matched:
            raise ValueError("当天没有对应的有效时段，请核对日历变动")
        if change.action == "override" and len(matched) != 1:
            raise ValueError("当天有多次同类安排，请选中具体的一次")
        if all(item.end_at <= now for item in matched) or (
            change.action == "override" and matched[0].start_at <= now
        ):
            raise ValueError("该安排已开始或已结束，不能改期")
    if change.start_minute is not None and change.action in ("override", "add", "move"):
        instant = resolve_local_minute(change.target_day or original, change.start_minute, zone)
        if instant <= now.astimezone(UTC):
            raise ValueError("不能把安排改到已经过去的时刻")
