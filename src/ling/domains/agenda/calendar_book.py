"""Read an actor's confirmed templates and changes without materializing future days."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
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
    action: str


@dataclass(frozen=True)
class Version:
    since: datetime
    state: ScheduleState | None


def _next_version(history: Sequence[Version], row: ScheduleCalendarChangeRow) -> Version:
    if row.action == "cancel":
        return Version(row.effective_at, None)
    previous = history[-1].state if history else None
    elapsed = previous.elapsed_transfers if previous else frozenset()
    if row.action == "save":
        spec = Schedule(id=row.schedule_id, revision=row.revision, **row.payload)
        changes = previous.adjustments if previous else ()
    else:
        assert previous is not None
        spec = previous.schedule.model_copy(update={"revision": row.revision})
        changes = previous.adjustments
        if row.action == "restore":
            removed = next(c for c in changes if c.id == row.adjustment_id)
            if removed.action == "move":
                # A later pause can hide the transfer in the current template.
                # Only count the part that overlapped a version in force on
                # the target day, never an earlier plan cancelled before start.
                zone = ZoneInfo(spec.timezone)
                for original, target in removed.transfers:
                    if target >= original:
                        continue
                    start = resolve_local_minute(target, 0, zone)
                    end = min(row.effective_at, resolve_local_minute(target + DAY, 1440, zone))
                    elapsed |= frozenset(
                        item.source_id.partition(":p")[0]
                        for state, since, until in _periods(history, start, end)
                        for item in state.day(target)
                        if item.origin_day == original and removed.id in item.adjustment_ids
                        and max(item.start_at, since) < min(item.end_at, until)
                    )
            changes = tuple(c for c in changes if c.id != row.adjustment_id)
        else:
            assert row.action == "adjust" and row.adjustment_id is not None
            adjustment = Adjustment(id=row.adjustment_id, schedule_id=row.schedule_id, **row.payload)
            changes = (*changes, adjustment)
    return Version(row.effective_at, ScheduleState(spec, changes, elapsed))


def _periods(
    versions: Sequence[Version], window_start: datetime, window_end: datetime,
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
        history = self.versions.get(row.schedule_id, ())
        version = _next_version(history, row)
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
                        preceding = spans.pop()
                        left = preceding.start_at
                        item = replace(item, key=preceding.key)
                    elif spans:
                        # A restored shift after a real gap has a new part.
                        # Its source must survive the delay between preview
                        # and confirmation as well as later unrelated edits.
                        item = replace(item, key=f"{item.key}:pr{state.schedule.revision}")
                    spans.append(replace(item, start_at=left, end_at=right))
            for spans in parts.values():
                for value in spans:
                    if value.start_at < window_end and value.end_at > window_start:
                        yield value

    def notes(
        self, window_start: datetime, window_end: datetime, timezone: str,
    ) -> Iterator[CalendarNote]:
        # The day's explanation reflects the latest applicable notice. In
        # particular a same-day undo must not leave a stale "holiday" note.
        zone = ZoneInfo(timezone)
        for shown in dates(window_start.astimezone(zone).date(), window_end.astimezone(zone).date()):
            left = max(window_start, resolve_local_minute(shown, 0, zone))
            right = min(window_end, resolve_local_minute(shown, 1440, zone))
            if left >= right:
                continue
            for versions in self.versions.values():
                current = next((v for v in reversed(versions) if v.since < right), None)
                if not current or not current.state:
                    continue
                state = current.state
                spec = state.schedule
                local = ZoneInfo(spec.timezone)
                first = max(spec.date_start, max(left, current.since).astimezone(local).date())
                last = min(spec.date_end, right.astimezone(local).date())
                for change in state.adjustments:
                    for day in dates(first, last):
                        if resolve_local_minute(day, 0, local) >= right:
                            break
                        label = _explanation(change, state, day)
                        if label:
                            yield CalendarNote(
                                shown, spec.category, f"{spec.title} · {label}", spec.id, change.id, change.action,
                            )
                            break


def _explanation(change: Adjustment, state: ScheduleState, day: date) -> str | None:
    if change.target_day and (
        day not in (change.date_start, change.target_day) or not any(state.transferred_slots(change))
    ):
        return None
    if change.exchange and day in (change.date_start, change.target_day):
        other = change.date_start if day == change.target_day else change.target_day
        return f"与 {other} 互换安排，{change.source}"
    if day == change.target_day:
        if change.action == "move":
            return f"由 {change.date_start} 调至 {change.target_day}，{change.source}"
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
        version = _next_version(versions, row)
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
    # An instance selected after midnight can still belong to yesterday.
    # Its actual interval is checked against now in the matching branch below.
    if (change.action != "borrow" and not change.occurrence_id and change.date_end < today) or (
        change.target_day and change.target_day < today
    ):
        raise ValueError("不能调整已经过去的日期")
    original = change.date_start
    adjusted_day = change.target_day or original
    for source_day, target in change.transfers:
        slots = [
            s for s in state.template(source_day) if not change.slot_id or change.slot_id == s.id
        ]
        if not slots:
            raise ValueError("所选日期没有对应班次或课程，请检查教学周和轮换日期")
        if change.action == "move":
            if any(
                origin == source_day and moving in slots
                for c in state.adjustments if c.action == "move"
                for origin, _, moving in state.transferred_slots(c)
            ):
                raise ValueError("这次安排已调往别日，请先恢复原调动")
            active = {
                item.slot_id: item for item in reversed(list(state.day(source_day)))
                if item.origin_day == source_day and item.slot_id
            }
            if any(
                (active[s.id].start_at if s.id in active else resolve_local_minute(source_day, s.start_minute, zone))
                <= now for s in slots
            ):
                raise ValueError("原安排已开始，请单独选择还没开始的时段")
        if any(
            resolve_local_minute(
                target, s.start_minute if change.start_minute is None else change.start_minute, zone,
            ) <= now
            for s in slots
        ):
            raise ValueError("目标时段已经开始")
    if change.action in ("skip", "override") and (change.slot_id or change.occurrence_id):
        matched = [
            item for item in state.day(original)
            if change.applies(original, item.slot_id)
            and (not change.occurrence_id or change.occurrence_id == item.source_id)
        ]
        if not matched:
            if change.action == "skip" and not change.occurrence_id:
                # A date-specific cancellation can arrive before a transfer.
                return
            raise ValueError("当天没有对应的有效时段，请核对日历变动")
        if change.action == "override" and len({item.source_id.partition(":p")[0] for item in matched}) != 1:
            raise ValueError("当天有多次同类安排，请选中具体的一次")
        if change.occurrence_id:
            adjusted_day = matched[0].start_at.astimezone(zone).date()
        if all(item.end_at <= now for item in matched) or (
            change.action == "override" and matched[0].start_at <= now
        ):
            raise ValueError("该安排已开始或已结束，不能改期")
    if change.start_minute is not None and change.action in ("override", "add", "move"):
        instant = resolve_local_minute(adjusted_day, change.start_minute, zone)
        if instant <= now:
            raise ValueError("不能把安排改到已经过去的时刻")
        assert change.end_minute is not None
        end_day = adjusted_day + DAY if change.end_minute < change.start_minute else adjusted_day
        if resolve_local_minute(end_day, change.end_minute, zone) <= instant:
            raise ValueError("该时段在当地时间不存在，请检查夏令时切换")
