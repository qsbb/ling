"""Confirmed calendars. All dates are wall dates in the individual calendar's zone."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from ling.infra.local_time import resolve_local_minute

type SlotKey = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
type Positive = Annotated[int, Field(gt=0, strict=True)]
type Start = Annotated[int, Field(ge=0, lt=1440, strict=True)]
type End = Annotated[int, Field(gt=0, le=1440, strict=True)]
type Preparation = Annotated[int, Field(ge=0, le=1440, strict=True)]
type Title = Annotated[str, Field(min_length=1, max_length=120)]
type Category = Literal["work", "school", "other"]

DAY = timedelta(days=1)
PRIORITY = {"region": 0, "organization": 1, "personal": 2}


class CalendarData(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class Slot(CalendarData):
    id: SlotKey
    title: Title
    start_minute: Start
    end_minute: End
    weekdays: tuple[Annotated[int, Field(ge=0, le=6, strict=True)], ...] = ()
    cycle_days: tuple[Positive, ...] = ()
    parity: Literal["all", "odd", "even"] = "all"
    week_from: Positive | None = None
    week_to: Positive | None = None
    location: str | None = Field(default=None, max_length=120)
    preparation_minutes: Preparation = 0


class ScheduleSpec(CalendarData):
    title: Title
    category: Category
    timezone: str = Field(default="", max_length=64)
    date_start: date
    date_end: date
    source: str = Field(default="", max_length=160)
    week_start: date | None = None
    cycle_start: date | None = None
    cycle_length: Positive | None = None
    slots: tuple[Slot, ...] = Field(min_length=1)

    def check(self) -> None:
        check_dates(self.date_start, self.date_end)
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("请填写有效的时区名称") from exc
        if self.week_start is not None and self.week_start.weekday() != 0:
            raise ValueError("第一教学周请选周一")
        if (self.cycle_start is None) != (self.cycle_length is None):
            raise ValueError("轮班需要同时指定起始日和周期天数")
        if len({slot.id for slot in self.slots}) != len(self.slots):
            raise ValueError("每个时段需要独立的编号")
        for slot in self.slots:
            if slot.start_minute == slot.end_minute:
                raise ValueError("时段起止不能相同，跨夜请填写次日结束时刻")
            if bool(slot.cycle_days) == bool(slot.weekdays):
                raise ValueError("请选择重复星期或轮班周期内的日期")
            if slot.cycle_days and max(slot.cycle_days) > (self.cycle_length or 0):
                raise ValueError("轮班日须在设定的周期内，从第 1 天起算")
            if (slot.parity != "all" or slot.week_from or slot.week_to) and not self.week_start:
                raise ValueError("请先设置第一教学周的周一，再选择单双周或起止周")
            if slot.week_to and slot.week_from and slot.week_from > slot.week_to:
                raise ValueError("结束周不能早于起始周")


class Schedule(ScheduleSpec):
    id: str
    revision: int


class AdjustmentSpec(CalendarData):
    action: Literal["holiday", "leave", "skip", "override", "move", "borrow", "add"]
    date_start: date
    date_end: date
    source: str = Field(min_length=1, max_length=160)
    scope: Literal["region", "organization", "personal"] = "organization"
    slot_id: SlotKey | None = None
    occurrence_id: str | None = Field(default=None, max_length=160)
    target_day: date | None = None
    replace_target: bool = False
    exchange: bool = False
    start_minute: Start | None = None
    end_minute: End | None = None
    title: Title | None = None
    location: str | None = Field(default=None, max_length=120)
    preparation_minutes: Preparation | None = None
    pause_cycle: bool = False
    notice_id: Title | None = None

    def check(self, schedule: Schedule) -> None:
        check_dates(self.date_start, self.date_end)
        if not schedule.date_start <= self.date_start <= self.date_end <= schedule.date_end:
            raise ValueError("调整日期应在这份日历的生效期内")
        if self.slot_id and not any(s.id == self.slot_id for s in schedule.slots):
            raise ValueError("该时段不属于这份日历")
        if self.action not in ("holiday", "leave") and self.date_start != self.date_end:
            raise ValueError("单次调整请选同一天")
        if self.action in ("move", "borrow"):
            if self.target_day is None or self.target_day == self.date_start:
                raise ValueError("请选择与原日期不同的目标日")
            if not schedule.date_start <= self.target_day <= schedule.date_end:
                raise ValueError("目标日应在这份日历的生效期内")
        elif self.target_day is not None or self.replace_target:
            raise ValueError("仅调班或借用课表时可以指定目标日")
        if self.exchange and (self.action != "move" or self.slot_id or self.replace_target):
            raise ValueError("互换整日班表时请保留双方的时段，不能同时替换或指定单节")
        if self.pause_cycle and (self.action != "holiday" or self.slot_id is not None):
            raise ValueError("只有整份日历放假时才可暂停轮转")
        if self.occurrence_id and self.action not in ("skip", "override"):
            raise ValueError("按实例选择仅用于停掉或更改这一班")
        if (self.start_minute is None) != (self.end_minute is None):
            raise ValueError("请同时填写开始和结束时刻")
        timed = self.start_minute is not None
        if timed and self.start_minute == self.end_minute:
            raise ValueError("开始和结束时刻不能相同")
        if self.action == "add" and (not timed or not self.title or self.slot_id):
            raise ValueError("额外安排请单独填写名称和起止时刻")
        if self.action == "override" and not (self.slot_id or self.occurrence_id):
            raise ValueError("请指定这次要更改的时段")
        edited = self.title or self.location is not None or self.preparation_minutes is not None
        if self.action == "override" and not (timed or edited):
            raise ValueError("请填写要调整的时刻、地点、名称或准备时间")
        if self.action not in ("add", "override", "move") and (edited or (timed and self.action != "leave")):
            raise ValueError("此类调整不更改班次内容")
        if self.action == "move" and not self.slot_id and (timed or edited):
            raise ValueError("整日调动保持各节原时刻，修改时请先选具体时段")


class Adjustment(AdjustmentSpec):
    id: str
    schedule_id: str

    @property
    def transfers(self) -> tuple[tuple[date, date], ...]:
        if self.target_day is None:
            return ()
        pair = (self.date_start, self.target_day)
        if self.exchange:
            return (pair, (self.target_day, self.date_start))
        return (pair,)

    def applies(self, day: date, slot_id: str | None = None) -> bool:
        return self.date_start <= day <= self.date_end and (
            self.slot_id is None or self.slot_id == slot_id
        )


def check_dates(first: date, last: date) -> None:
    if not 1970 <= first.year <= last.year <= 9998 or first > last:
        raise ValueError("请选择有效的起止日期")


def dates(first: date, last: date) -> Iterator[date]:
    for offset in range((last - first).days + 1):
        yield first + DAY * offset


def _key(value: str) -> str:
    return sha256(value.encode()).hexdigest()[:20]


@dataclass(frozen=True)
class Occurrence:
    rule_id: str
    occurrence_day: date
    title: str
    start_at: datetime
    end_at: datetime
    overridden: bool
    revision: int
    timezone: str = "UTC"
    schedule_id: str | None = None
    slot_id: str | None = None
    origin_day: date | None = None
    category: Category = "other"
    location: str | None = None
    preparation_minutes: int = 0
    teaching_week: int | None = None
    adjustment_ids: tuple[str, ...] = ()
    adjustment_actions: tuple[str, ...] = ()
    explanation: str | None = None
    key: str = ""

    @property
    def source_id(self) -> str:
        return self.key or f"recurrence:{self.rule_id}:{self.occurrence_day.isoformat()}"

    @property
    def prepare_at(self) -> datetime | None:
        if self.preparation_minutes:
            return self.start_at - timedelta(minutes=self.preparation_minutes)
        return None


def _minutes(day: date, zone: ZoneInfo, start: int, end: int) -> tuple[datetime, datetime]:
    return (
        resolve_local_minute(day, start, zone),
        resolve_local_minute(day + DAY if end < start else day, end, zone),
    )


def _paused(
    changes: Iterable[Adjustment], start: date, day: date, *, teaching: bool = False,
) -> int:
    """Count distinct rotation days, or paused Mondays for a school calendar."""
    pauses = sorted(
        (max(start, c.date_start), min(day, c.date_end + DAY))
        for c in changes if c.pause_cycle and c.date_start < day and c.date_end >= start
    )
    count = 0
    for left, right in pauses:
        left = max(start, left)
        if right <= left:
            continue
        if teaching:
            monday = left + ((7 - left.weekday()) % 7) * DAY
            count += max(0, ((right - monday).days + 6) // 7)
        else:
            count += (right - left).days
        start = right
    return count


@dataclass(frozen=True)
class ScheduleState:
    schedule: Schedule
    adjustments: tuple[Adjustment, ...] = ()
    # Restoring an earlier transfer after its target began must not silently
    # demand the same occurrence again on the future original day.
    elapsed_transfers: frozenset[str] = frozenset()

    def linked_days(self, change: Adjustment) -> set[date]:
        """Also visit the current destination when undoing an instance edit."""
        days = {change.target_day} if change.target_day else set()
        if change.pause_cycle:
            # A class borrowed in advance can depend on the future term's
            # new parity even though its delivery date precedes the break.
            days.update(
                target for edit in self.adjustments
                for source, target in edit.transfers if target < change.date_start <= source
            )
        if change.occurrence_id:
            # check_change accepted this key from a concrete occurrence.
            # Moves keep the original date in the key even after an undo.
            original = date.fromisoformat(change.occurrence_id.split(":", 4)[3])
            days.add(original)
            days.update(
                target for move in self.adjustments if move.action == "move"
                for source, target in move.transfers if source == original
            )
        return days

    def teaching_week(self, day: date) -> int | None:
        start = self.schedule.week_start
        if start is None:
            return None
        monday = day - day.weekday() * DAY
        return (monday - start).days // 7 + 1 - _paused(
            self.adjustments, start, monday, teaching=True,
        )

    def template(self, day: date) -> Iterator[Slot]:
        """The original teaching/rotation day, before closures and personal edits."""
        rule = self.schedule
        if not rule.date_start <= day <= rule.date_end:
            return
        week = self.teaching_week(day)
        cycle = None
        if rule.cycle_start and rule.cycle_length and day >= rule.cycle_start:
            elapsed = (day - rule.cycle_start).days - _paused(self.adjustments, rule.cycle_start, day)
            cycle = elapsed % rule.cycle_length + 1
        for slot in rule.slots:
            if slot.weekdays and day.weekday() not in slot.weekdays:
                continue
            if slot.cycle_days and cycle not in slot.cycle_days:
                continue
            if week is not None and (
                week < (slot.week_from or 1)
                or (slot.week_to and week > slot.week_to)
                or (slot.parity != "all" and (week % 2 == 1) != (slot.parity == "odd"))
            ):
                continue
            yield slot

    def _instance(
        self, day: date, original: date, slot: Slot, change: Adjustment | None = None,
    ) -> Occurrence:
        rule = self.schedule
        zone = ZoneInfo(rule.timezone)
        start, end = _minutes(day, zone, slot.start_minute, slot.end_minute)
        key = f"recurrence:{rule.id}:{_key(slot.id)}:{original}"
        week = self.teaching_week(original)
        if week is not None and week < 1:
            week = None
        explanation = None
        if change is not None and change.action == "borrow":
            key += ":b" + _key(change.id)
            label = f"第 {week} 教学周" if week else ""
            explanation = f"按{label} {original} 的安排"
        elif change is not None and change.action == "move":
            explanation = f"与 {original} 互换安排" if change.exchange else f"从 {original} 调至 {day}"
        elif change is not None:
            key += ":a"
            explanation = change.source
        return Occurrence(
            rule.id, day, slot.title, start, end, bool(change), rule.revision,
            timezone=rule.timezone, schedule_id=rule.id,
            slot_id=None if change and change.action == "add" else slot.id,
            origin_day=original, category=rule.category, location=slot.location or None,
            preparation_minutes=slot.preparation_minutes, teaching_week=week,
            adjustment_ids=(change.id,) if change else (),
            adjustment_actions=(change.action,) if change else (),
            explanation=explanation, key=key,
        )

    def transferred_slots(self, change: Adjustment) -> Iterator[tuple[date, date, Slot]]:
        # The owner may have shortened the schedule, removed a slot or
        # paused a term after accepting the original transfer.
        for source, target in change.transfers:
            if not self.schedule.date_start <= target <= self.schedule.date_end:
                continue
            for slot in self.template(source):
                if not change.slot_id or change.slot_id == slot.id:
                    yield source, target, slot

    def _candidates(self, day: date) -> Iterator[tuple[Occurrence, Adjustment | None, int]]:
        moving: set[str] = set()
        arrivals: list[tuple[Occurrence, Adjustment]] = []
        replaced = -2
        for change in self.adjustments:
            if day != change.date_start and day != change.target_day:
                continue
            for source, target, slot in self.transferred_slots(change):
                if source == day and change.action == "move":
                    moving.add(slot.id)
                if target == day:
                    arrivals.append((self._instance(day, source, slot, change), change))
                    if change.replace_target:
                        replaced = max(replaced, PRIORITY[change.scope])
        for slot in self.template(day):
            if slot.id not in moving:
                yield self._instance(day, day, slot), None, replaced
        for arrival, change in arrivals:
            yield arrival, change, -2
        for change in self.adjustments:
            if change.action == "add" and change.date_start == day:
                assert change.title and change.start_minute is not None and change.end_minute is not None
                extra = Slot(
                    id=change.id, title=change.title, start_minute=change.start_minute,
                    end_minute=change.end_minute, location=change.location,
                    preparation_minutes=change.preparation_minutes or 0,
                )
                yield self._instance(day, day, extra, change), change, -2

    def day(self, day: date) -> Iterator[Occurrence]:
        if not self.schedule.date_start <= day <= self.schedule.date_end:
            return
        for occurrence, creation, replaced in self._candidates(day):
            if occurrence.source_id in self.elapsed_transfers:
                continue
            priority = PRIORITY[creation.scope] if creation else -1
            # A dated cancellation stays on its local day. An edit addressed
            # to the original occurrence follows its move, never a borrowed copy.
            edits = [
                c for c in self.adjustments if c is creation or (
                    c.occurrence_id.partition(":p")[0] == occurrence.source_id
                    if c.occurrence_id else c.applies(day, occurrence.slot_id)
                )
            ]
            # A general holiday withdraws the regular template only. A specific
            # cancellation at the same level also closes a moved or extra shift.
            cancelled = max(
                (PRIORITY[c.scope] for c in edits if (c.action == "skip" and not c.occurrence_id)
                 or (c.action == "holiday" and priority == -1)),
                default=-2,
            )
            piece_edits: list[Adjustment] = []
            for edit in sorted(edits, key=lambda c: PRIORITY[c.scope]):
                if edit.action != "override" and not (edit is creation and edit.action == "move"):
                    continue
                if PRIORITY[edit.scope] < priority:
                    continue
                # The first surviving piece keeps the shift's id. A change
                # made before the leave still belongs to the whole shift.
                if edit.occurrence_id and (
                    edit.occurrence_id != occurrence.source_id
                    or len(list(self._subtract_leave(occurrence, before=edit))) > 1
                ):
                    piece_edits.append(edit)
                    continue
                occurrence = _override(occurrence, edit)
                priority = PRIORITY[edit.scope]
            if occurrence.start_at >= occurrence.end_at:
                continue
            for part in self._subtract_leave(occurrence):
                revised, level = part, priority
                for edit in piece_edits:
                    if edit.occurrence_id == part.source_id and PRIORITY[edit.scope] >= level:
                        revised = _override(revised, edit)
                        level = PRIORITY[edit.scope]
                if max(replaced, cancelled) >= level or any(
                    c.action == "skip" and c.occurrence_id == part.source_id and PRIORITY[c.scope] >= level
                    for c in edits
                ):
                    continue
                if (revised.start_at, revised.end_at) == (part.start_at, part.end_at):
                    yield revised
                elif revised.start_at < revised.end_at:
                    # Changing the time of one piece cannot undo a confirmed leave.
                    yield from self._subtract_leave(revised)

    def _subtract_leave(self, item: Occurrence, *, before: Adjustment | None = None) -> Iterator[Occurrence]:
        """Only an actual leave interval can cut the tail of yesterday's night shift."""
        zone = ZoneInfo(item.timezone)
        pieces = [(item.start_at, item.end_at)]
        changes: list[Adjustment] = []
        for leave in self.adjustments:
            if leave is before:
                break
            if leave.action != "leave" or (leave.slot_id and leave.slot_id != item.slot_id):
                continue
            first = max(leave.date_start, item.occurrence_day - DAY)
            last = min(leave.date_end, item.occurrence_day + DAY)
            for day in dates(first, last):
                left, right = _minutes(day, zone, leave.start_minute or 0, leave.end_minute or 1440)
                if not left < right or item.end_at <= left or item.start_at >= right:
                    continue
                if leave not in changes and leave.id not in item.adjustment_ids:
                    changes.append(leave)
                pieces = [
                    (a, b)
                    for start, end in pieces
                    for a, b in ((start, min(left, end)), (max(start, right), end))
                    if a < b
                ]
        if not changes and pieces == [(item.start_at, item.end_at)]:
            yield item
            return
        for index, (start, end) in enumerate(pieces):
            yield replace(
                item, start_at=start, end_at=end, overridden=True,
                key=item.key if not index else f"{item.key}:p{int(start.timestamp())}",
                adjustment_ids=(*item.adjustment_ids, *(change.id for change in changes)),
                adjustment_actions=tuple(dict.fromkeys((*item.adjustment_actions, "leave"))),
                explanation="、".join(filter(None, (item.explanation, *(c.source for c in changes)))),
                preparation_minutes=item.preparation_minutes if not index else 0,
            )

    def expand(self, window_start: datetime, window_end: datetime) -> Iterator[Occurrence]:
        zone = ZoneInfo(self.schedule.timezone)
        first = max(self.schedule.date_start, window_start.astimezone(zone).date() - DAY)
        last = min(self.schedule.date_end, window_end.astimezone(zone).date())
        for day in dates(first, last):
            for item in self.day(day):
                if item.start_at < window_end and item.end_at > window_start:
                    yield item


def _override(item: Occurrence, change: Adjustment) -> Occurrence:
    start, end = item.start_at, item.end_at
    if change.start_minute is not None and change.end_minute is not None:
        zone = ZoneInfo(item.timezone)
        day = item.start_at.astimezone(zone).date() if change.occurrence_id else item.occurrence_day
        start, end = _minutes(day, zone, change.start_minute, change.end_minute)
    return replace(
        item, title=change.title or item.title, start_at=start, end_at=end, overridden=True,
        location=item.location if change.location is None else (change.location or None),
        preparation_minutes=(
            item.preparation_minutes if change.preparation_minutes is None else change.preparation_minutes
        ),
        adjustment_ids=tuple(dict.fromkeys((*item.adjustment_ids, change.id))),
        adjustment_actions=tuple(dict.fromkeys((*item.adjustment_actions, change.action))),
        explanation=item.explanation if change.action == "move" else change.source,
    )
