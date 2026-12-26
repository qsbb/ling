"""Prepare owner-confirmed calendar edits. The caller serializes writes per actor."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.calendar_book import CalendarBook, check_change
from ling.domains.agenda.calendar_rules import (
    DAY,
    Adjustment,
    AdjustmentSpec,
    CalendarData,
    ScheduleSpec,
    dates,
)
from ling.infra.models import ScheduleCalendarChangeRow as Change


class RevisionConflict(ValueError):
    pass


class UnknownCalendar(ValueError):
    pass


class ScheduleCommand(CalendarData):
    request_key: UUID
    action: Literal["save", "cancel", "adjust", "restore"]
    schedule_id: str | None = Field(default=None, min_length=1, max_length=64)
    revision: int | None = Field(default=None, ge=1)
    schedule: ScheduleSpec | None = None
    adjustment: AdjustmentSpec | None = None
    adjustment_id: str | None = Field(default=None, min_length=1, max_length=64)
    preview_token: str | None = Field(default=None, max_length=64)

    def check(self) -> None:
        if self.action != "save" and not self.schedule_id:
            raise ValueError("请选择要调整的日历")
        if bool(self.schedule_id) != bool(self.revision):
            raise ValueError("修改日历时需要同时提供标识和版本")
        if (
            bool(self.schedule) != (self.action == "save")
            or bool(self.adjustment) != (self.action == "adjust")
            or bool(self.adjustment_id) != (self.action == "restore")
        ):
            raise ValueError("请核对日历操作与提交的内容")


def digest(payload: object) -> str:
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Proposal:
    record: Change
    before: CalendarBook
    after: CalendarBook
    timezone: str
    adjustment: Adjustment | None = None
    replay: bool = False

    def affected(self) -> list[tuple[date, date]]:
        if self.replay:
            return []
        key = self.record.schedule_id
        previous, current = self.before.current(key), self.after.current(key)
        if self.adjustment:
            c = self.adjustment
            assert previous
            # A paused rotation/term can move the first class after the break.
            last = previous.schedule.date_end if c.pause_cycle else c.date_end
            periods = [(c.date_start, last)]
            periods.extend((d, d) for d in previous.linked_days(c) if not c.date_start <= d <= last)
            return periods
        return [
            (state.schedule.date_start, state.schedule.date_end)
            for state in (previous, current) if state is not None
        ]

    def preview_dates(self) -> tuple[list[date], bool]:
        """Preview one month of dates per range, always including both transfer dates."""
        selected: set[date] = set()
        truncated = False
        today = self.record.effective_at.astimezone(ZoneInfo(self.timezone)).date()
        for first, last in self.affected():
            if not self.adjustment:
                first = max(first, today)
            if last < first:
                continue
            limit = min(last, first + 30 * DAY)
            # A night tail can change either adjacent day. Unchanged days
            # are filtered out after comparing their actual timed entries.
            selected.update(dates(first - DAY, limit + DAY))
            selected.update((last, last + DAY))
            truncated |= last > limit
        if self.adjustment:
            selected.add(self.adjustment.date_end)
        return sorted(selected), truncated


async def propose(
    session: AsyncSession, *, actor_id: str, subject_id: str, now: datetime,
    actor_timezone: str, book: CalendarBook, command: ScheduleCommand,
) -> Proposal:
    command.check()
    key = str(command.request_key)
    hash_value = digest(command.model_dump(mode="json", exclude={"preview_token"}))
    prior = await session.get(Change, (actor_id, key))
    if prior:
        if prior.request_hash != hash_value:
            raise RevisionConflict("同一请求编号已用于其他修改，请重新预览")
        return Proposal(prior, book, book, actor_timezone, replay=True)
    identifier = command.schedule_id or "sch_" + digest([actor_id, key])[:32]
    current = book.current(identifier)
    if command.schedule_id and not current:
        raise UnknownCalendar("日历不存在或已经取消")
    zone = current.schedule.timezone if current else actor_timezone
    revision = current.schedule.revision if current else 0
    change = command.adjustment
    notice_id = change.notice_id if change else None
    if change and notice_id:
        # A new delivery of a known notice has a different request key. It
        # acknowledges the original revision even if it has since been undone.
        notice = await session.scalar(select(Change).where(
            Change.actor_id == actor_id, Change.schedule_id == identifier,
            Change.notice_id == notice_id,
        ))
        if notice:
            if notice.payload != change.model_dump(mode="json"):
                raise RevisionConflict("该通知编号已对应不同的日期或安排，请核对来源")
            receipt = Change(
                actor_id=actor_id, subject_id=subject_id, request_key=key, request_hash=hash_value,
                action="replay", schedule_id=identifier, revision=notice.revision,
                adjustment_id=notice.adjustment_id, effective_at=now, payload={},
            )
            return Proposal(receipt, book, book, zone, replay=True)
    if revision != (command.revision or 0):
        raise RevisionConflict("日历已更新，请刷新后重新预览")
    adjustment = None
    payload: dict = {}
    if command.schedule is not None:
        submitted = command.schedule
        zone = submitted.timezone or zone
        schedule = submitted.model_copy(update={"timezone": zone})
        schedule.check()
        if schedule.date_end < now.astimezone(ZoneInfo(zone)).date():
            raise ValueError("已结束的日历不能回填到过去")
        if current and current.schedule.timezone != zone:
            raise ValueError("这份日历已有固定时区，更换时区请新建日历")
        payload = schedule.model_dump(mode="json")
    elif change is not None:
        assert current
        payload = change.model_dump(mode="json")
        adjustment = Adjustment(
            id="adj_" + digest([identifier, key])[:32], schedule_id=identifier, **payload,
        )
        check_change(current, adjustment, now)
    elif command.adjustment_id is not None:
        assert current
        adjustment = next((c for c in current.adjustments if c.id == command.adjustment_id), None)
        if not adjustment:
            raise UnknownCalendar("这次调整不存在或已经恢复")
        last = max({adjustment.date_end, *current.linked_days(adjustment)})
        if last + DAY < now.astimezone(ZoneInfo(zone)).date():
            raise ValueError("这次调整已结束，保留原记录")
    row = Change(
        actor_id=actor_id, subject_id=subject_id, request_key=key, request_hash=hash_value,
        action=command.action, schedule_id=identifier, revision=revision + 1,
        adjustment_id=adjustment.id if adjustment else None, notice_id=notice_id,
        effective_at=now, payload=payload,
    )
    return Proposal(row, book, book.changed(row), zone, adjustment)
