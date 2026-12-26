"""Owner-only month reads and confirmed calendar mutations."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ling.api.deps import CurrentAuth, DbSession, SettingsDep
from ling.api.errors import LingError
from ling.api.routes.life_timeline import resolve_timezones, viewer_is_owner
from ling.contracts.v1 import ErrorCode
from ling.domains.agenda.calendar import (
    CALENDAR_SOURCE,
    PRIVATE_APPOINTMENT,
    flag_existing_days,
    load_occurrences,
    strict_zone,
)
from ling.domains.agenda.calendar_book import CalendarBook, load_book
from ling.domains.agenda.calendar_commands import (
    Proposal,
    RevisionConflict,
    ScheduleCommand,
    UnknownCalendar,
    digest,
    propose,
)
from ling.domains.agenda.calendar_reconcile import reconcile_schedule_change
from ling.domains.agenda.calendar_rules import DAY, Adjustment, Occurrence, Schedule
from ling.domains.agenda.intents import IntentError, IntentService
from ling.domains.agenda.timeline import _local_minute_instant, display_day_for, plan_day_window
from ling.infra.models import (
    AgendaPlanRow,
    DayPlanRow,
    ScheduleIntentionRow,
    ScheduleRecurrenceExceptionRow,
    ScheduleRecurrenceRuleRow,
)
from ling.settings.user_preferences import owner_subject_id

router = APIRouter(prefix="/life/calendar", tags=["life"])


class CalendarEntry(BaseModel):
    id: str
    kind: Literal["intent", "appointment", "weekly"]
    title: str
    state: str
    revision: int
    timezone: str
    date_start: date
    date_end: date
    display_dates: list[date] = Field(default_factory=list)
    start_at: datetime | None = None
    end_at: datetime | None = None
    start_minute: int | None = None
    end_minute: int | None = None
    weekday: int | None = None
    occurrence_day: date | None = None
    overridden: bool = False
    conflict: bool = False
    duration_minutes: int | None = None
    selected_day: date | None = None
    schedule_id: str | None = None
    slot_id: str | None = None
    origin_day: date | None = None
    adjustment_ids: list[str] = Field(default_factory=list)
    location: str | None = None
    preparation_minutes: int = 0
    teaching_week: int | None = None
    explanation: str | None = None


class CalendarOut(BaseModel):
    month: date
    display_today: date
    actor_today: date
    display_timezone: str
    actor_timezone: str
    entries: list[CalendarEntry]
    rules: list[CalendarEntry]
    plan_states: dict[date, str]
    skipped: dict[str, list[date]]
    schedules: list[Schedule]
    adjustments: list[Adjustment]
    day_notes: dict[date, list[str]]


class PreviewDay(BaseModel):
    day: date
    before: list[CalendarEntry]
    after: list[CalendarEntry]


class SchedulePreview(BaseModel):
    preview_token: str
    days: list[PreviewDay]
    truncated: bool
    timezone: str
    replayed: bool


class ScheduleReceipt(BaseModel):
    id: str
    revision: int
    adjustment_id: str | None
    replayed: bool


class CalendarWrite(BaseModel):
    kind: Literal["intent", "appointment", "weekly"]
    title: str = Field(min_length=1, max_length=120)
    date_start: date
    date_end: date
    request_key: UUID
    start_minute: int | None = Field(default=None, ge=0, le=1439)
    end_minute: int | None = Field(default=None, ge=1, le=1440)
    weekday: int | None = Field(default=None, ge=0, le=6)
    revision: int | None = Field(default=None, ge=0)
    duration_minutes: int | None = Field(default=None, ge=5, le=1440)


class ExceptionWrite(BaseModel):
    action: Literal["skip", "override", "restore"]
    revision: int = Field(ge=1)
    start_minute: int | None = Field(default=None, ge=0, le=1439)
    end_minute: int | None = Field(default=None, ge=1, le=1440)


async def _authorize(auth: CurrentAuth, session: DbSession) -> None:
    if not viewer_is_owner(
        role=auth.user.role, subject_id=auth.user.subject_id,
        owner_subject=await owner_subject_id(session),
    ):
        raise LingError(ErrorCode.forbidden, "日历仅对角色所有者开放", status_code=403)


def _invalid(reason: str) -> LingError:
    return LingError(ErrorCode.invalid_request, reason, status_code=422)


def _not_found() -> LingError:
    return LingError(ErrorCode.not_found, "安排不存在", status_code=404)


def _conflict() -> LingError:
    return LingError(ErrorCode.conflict, "安排已有新版本，请刷新后重试", status_code=409)


def _check_revision(actual: int, requested: int | None) -> None:
    if requested != actual:
        raise _conflict()


async def _lock_writes(session: DbSession, actor: str) -> None:
    # Row locks cannot serialize two identical creates when the row does not
    # yet exist. Use an actor-local transaction lock, like the intention service.
    number = int.from_bytes(sha256(f"{CALENDAR_SOURCE}:mutate:{actor}".encode()).digest()[:8], "big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(number)))


def _days(first: date, last: date) -> list[date]:
    return [first + timedelta(days=i) for i in range(max(0, (last - first).days + 1))]


def _next_month(d: date) -> date:
    if d.month == 12:
        return date(d.year + 1, 1, 1)
    return date(d.year, d.month + 1, 1)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _appointment(row: AgendaPlanRow) -> CalendarEntry:
    zone = strict_zone(row.timezone)
    start, end = _utc(row.start_at).astimezone(zone), _utc(row.end_at).astimezone(zone)
    return CalendarEntry(
        id=row.id, kind="appointment", title=row.calendar_title or row.title, state=row.state,
        revision=row.revision, timezone=row.timezone, date_start=start.date(),
        date_end=(end - timedelta(microseconds=1)).date(), start_at=start, end_at=end,
        start_minute=start.hour * 60 + start.minute,
        end_minute=(end.hour * 60 + end.minute) or 1440,
    )


def _rule(row: ScheduleRecurrenceRuleRow) -> CalendarEntry:
    return CalendarEntry(
        id=row.id, kind="weekly", title=row.title, state=row.state, revision=row.revision,
        timezone=row.timezone, date_start=row.effective_start_day, date_end=row.effective_end_day,
        weekday=row.weekday, start_minute=row.start_local_minute, end_minute=row.end_local_minute,
    )


def _occurrence(item: Occurrence) -> CalendarEntry:
    zone = strict_zone(item.timezone)
    local_start, local_end = item.start_at.astimezone(zone), item.end_at.astimezone(zone)
    return CalendarEntry(
        id=item.source_id if item.schedule_id else item.rule_id, kind="weekly",
        title=item.title, state="active", revision=item.revision, timezone=item.timezone,
        date_start=item.occurrence_day, date_end=(local_end - timedelta(microseconds=1)).date(),
        occurrence_day=item.occurrence_day, start_at=item.start_at, end_at=item.end_at,
        start_minute=local_start.hour * 60 + local_start.minute,
        end_minute=(local_end.hour * 60 + local_end.minute) or 1440,
        overridden=item.overridden, schedule_id=item.schedule_id, slot_id=item.slot_id,
        origin_day=item.origin_day, adjustment_ids=list(item.adjustment_ids),
        location=item.location, preparation_minutes=item.preparation_minutes,
        teaching_week=item.teaching_week, explanation=item.explanation,
    )


async def _read_month(
    session: DbSession, actor: str, first: date, timezone: str, book: CalendarBook,
) -> tuple[list[CalendarEntry], list[CalendarEntry], dict[date, str], dict[str, list[date]]]:
    until = _next_month(first)
    display_days = _days(first, until - timedelta(days=1))
    windows = {d: plan_day_window(d, timezone) for d in display_days}
    window_start, window_end = windows[first][0], windows[display_days[-1]][1]
    entries: list[CalendarEntry] = []

    def put(entry: CalendarEntry) -> None:
        if entry.start_at is not None and entry.end_at is not None:
            entry.display_dates = [
                d for d, (start, end) in windows.items()
                if entry.start_at < end and entry.end_at > start
            ]
        else:
            # An untimed monthly window stays all-day; never assign a fake instant.
            entry.display_dates = _days(max(first, entry.date_start), min(display_days[-1], entry.date_end))
        if entry.display_dates:
            entries.append(entry)

    intents = await IntentService(session, actor_id=actor).list_active(
        start_day=first, end_day=display_days[-1],
    )
    for item in intents:
        put(CalendarEntry(
            id=item.intention_id, kind="intent", title=item.title, state=item.state,
            revision=item.revision, timezone=item.target_timezone,
            date_start=item.target_start_day, date_end=item.target_end_day,
            duration_minutes=item.calendar_duration_minutes, selected_day=item.calendar_selected_day,
        ))
    for row in await session.scalars(select(AgendaPlanRow).where(
        AgendaPlanRow.actor_id == actor, AgendaPlanRow.commitment_level == "confirmed",
        AgendaPlanRow.state.in_(("planned", "active")),
        AgendaPlanRow.start_at < window_end, AgendaPlanRow.end_at > window_start,
    )):
        put(_appointment(row))
    rules = [_rule(row) for row in await session.scalars(select(ScheduleRecurrenceRuleRow).where(
        ScheduleRecurrenceRuleRow.actor_id == actor, ScheduleRecurrenceRuleRow.state != "cancelled",
        ScheduleRecurrenceRuleRow.effective_start_day <= display_days[-1] + timedelta(days=1),
        ScheduleRecurrenceRuleRow.effective_end_day >= first - timedelta(days=1),
    ).order_by(ScheduleRecurrenceRuleRow.weekday, ScheduleRecurrenceRuleRow.start_local_minute,
               ScheduleRecurrenceRuleRow.id))]
    skipped: dict[str, list[date]] = {}
    if rules:
        for exception in await session.scalars(select(ScheduleRecurrenceExceptionRow).where(
            ScheduleRecurrenceExceptionRow.rule_id.in_([rule.id for rule in rules]),
            ScheduleRecurrenceExceptionRow.occurrence_day.between(first, display_days[-1]),
            ScheduleRecurrenceExceptionRow.start_minute.is_(None),
        ).order_by(ScheduleRecurrenceExceptionRow.occurrence_day)):
            skipped.setdefault(exception.rule_id, []).append(exception.occurrence_day)
    for occurrence in await load_occurrences(
        session, actor_id=actor, window_start=window_start, window_end=window_end, book=book,
    ):
        put(_occurrence(occurrence))
    timed = [
        (item.start_at, item.end_at, item)
        for item in entries if item.start_at is not None and item.end_at is not None
    ]
    timed.sort(key=lambda value: (value[0], value[1], value[2].id))
    furthest: tuple[datetime, CalendarEntry] | None = None
    for start_at, end_at, entry in timed:
        if furthest and start_at < furthest[0]:
            entry.conflict = furthest[1].conflict = True
        if furthest is None or end_at > furthest[0]:
            furthest = (end_at, entry)
    states: dict[date, str] = {}
    for plan in await session.scalars(select(DayPlanRow).where(
        DayPlanRow.actor_id == actor,
        DayPlanRow.window_start_at < window_end, DayPlanRow.window_end_at > window_start,
    )):
        day = display_day_for(_utc(plan.window_start_at), timezone)
        states[day] = "pending" if plan.calendar_refresh_required else plan.state
    entries.sort(key=lambda item: (item.display_dates[0], item.start_at or window_start, item.kind, item.id))
    return entries, rules, states, skipped


@router.get("")
async def month(auth: CurrentAuth, session: DbSession, settings: SettingsDep,
                month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$")) -> CalendarOut:
    await _authorize(auth, session)
    zones = await resolve_timezones(session, subject_id=auth.user.subject_id, env=settings.user_timezone)
    now = datetime.now(UTC)
    today = display_day_for(now, zones.display_timezone)
    try:
        first = today.replace(day=1) if month is None else date.fromisoformat(f"{month}-01")
        if not 1970 <= first.year <= 9998:
            raise ValueError
    except ValueError as exc:
        raise _invalid("请输入有效的月份 YYYY-MM") from exc
    book = await load_book(session, settings.actor_id)
    entries, rules, states, skipped = await _read_month(
        session, settings.actor_id, first, zones.display_timezone, book,
    )
    left = plan_day_window(first, zones.display_timezone)[0]
    right = plan_day_window(_next_month(first) - DAY, zones.display_timezone)[1]
    schedules: list[Schedule] = []
    adjustments: list[Adjustment] = []
    notes: dict[date, list[str]] = {}
    visible_rules = {e.schedule_id for e in entries if e.schedule_id}
    visible_changes = {key for e in entries for key in e.adjustment_ids}
    for key in book.versions:
        state = book.current(key)
        if not state:
            continue
        rule = state.schedule
        start = display_day_for(left, rule.timezone)
        end = display_day_for(right - timedelta(microseconds=1), rule.timezone)
        if key not in visible_rules and (rule.date_start > end or rule.date_end < start):
            continue
        schedules.append(rule)
        adjustments.extend(
            c for c in state.adjustments
            if (c.date_start <= end and c.date_end >= start)
            or (c.target_day is not None and start <= c.target_day <= end) or c.id in visible_changes
        )
    for note in book.notes(left, right, zones.display_timezone):
        notes.setdefault(note.day, []).append(note.explanation)
    return CalendarOut(
        month=first, display_today=today, actor_today=display_day_for(now, zones.actor_timezone),
        display_timezone=zones.display_timezone, actor_timezone=zones.actor_timezone,
        entries=entries, rules=rules, plan_states=states, skipped=skipped,
        schedules=schedules, adjustments=adjustments, day_notes=notes,
    )


def _clock_range(start: int | None, end: int | None) -> tuple[int, int]:
    if start is None or end is None or end <= start:
        raise _invalid("必须给出有效的开始与结束时刻；跨午夜请拆成两段")
    return start, end


def _derived_id(actor: str, kind: str, key: UUID) -> str:
    return "lcal_" + sha256(f"{actor}:{kind}:{key}".encode()).hexdigest()[:40]


async def _flag(
    session: DbSession, *, actor: str, first: date, last: date, now: datetime,
    sources: tuple[str, ...] = (), refresh_hard: bool = False, weekday: int | None = None,
    preserve_changed: bool = True,
) -> None:
    await flag_existing_days(
        session, actor_id=actor, first=first,
        last=last, now=now, changed_sources=sources, refresh_hard=refresh_hard, weekday=weekday, preserve_changed=preserve_changed,
    )


@router.post("")
@router.put("/{entry_id}")
async def write(
    body: CalendarWrite, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
    entry_id: str | None = None,
) -> dict[str, str]:
    await _authorize(auth, session)
    actor = settings.actor_id
    await _lock_writes(session, actor)
    now = datetime.now(UTC)
    zones = await resolve_timezones(session, subject_id=auth.user.subject_id, env=settings.user_timezone)
    title = " ".join(body.title.split())
    if not title or body.date_end < body.date_start or not 1970 <= body.date_start.year <= body.date_end.year <= 9998:
        raise _invalid("标题或日期范围无效")
    timezone = zones.actor_timezone
    if entry_id is None and body.date_start < display_day_for(now, timezone):
        raise _invalid("新安排不能从过去开始")
    if body.kind == "intent":
        service = IntentService(session, actor_id=actor)
        source = f"{CALENDAR_SOURCE}:{body.request_key}"
        existing = await session.scalar(select(ScheduleIntentionRow).where(
            ScheduleIntentionRow.actor_id == actor, ScheduleIntentionRow.source_ref == source,
            ScheduleIntentionRow.source_kind == "user",
            ScheduleIntentionRow.target_start_day == body.date_start,
            ScheduleIntentionRow.target_end_day == body.date_end,
        ))
        if existing:
            if existing.title != title or existing.calendar_duration_minutes != body.duration_minutes:
                raise _conflict()
            return {"id": existing.id}
        try:
            if entry_id is not None:
                old = await session.scalar(select(ScheduleIntentionRow).where(
                    ScheduleIntentionRow.actor_id == actor, ScheduleIntentionRow.id == entry_id,
                ).with_for_update())
                if old is None:
                    raise _not_found()
                _check_revision(old.revision, body.revision)
                timezone = old.target_timezone
                await service.revoke(old.id, evidence_ref=source, now=now)
                await _flag(
                    session, actor=actor, first=old.target_start_day, last=old.target_end_day,
                    now=now, sources=(f"intention:{old.id}",),
                )
            result = await service.create(
                kind="other", title=title, target_start_day=body.date_start,
                target_end_day=body.date_end, source_kind="user", source_ref=source,
                state="planned", target_timezone=timezone, now=now,
            )
        except IntentError as exc:
            raise _invalid(str(exc)) from exc
        stored = await session.get(ScheduleIntentionRow, result.intention_id)
        assert stored is not None
        stored.calendar_duration_minutes = body.duration_minutes
        await _flag(session, actor=actor, first=body.date_start, last=body.date_end, now=now)
        return {"id": result.intention_id}
    start, end = _clock_range(body.start_minute, body.end_minute)
    identifier = entry_id or _derived_id(actor, body.kind, body.request_key)
    old_sources: tuple[str, ...] = ()
    if body.kind == "appointment":
        row = await session.get(AgendaPlanRow, identifier, with_for_update=True)
        if row is not None:
            if row.actor_id != actor or row.calendar_title is None or row.state != "planned":
                raise _not_found()
            if entry_id is None:
                prior = _appointment(row)
                if (prior.title, prior.date_start, prior.date_end, prior.start_minute, prior.end_minute) != (
                    title, body.date_start, body.date_end, start, end,
                ):
                    raise _conflict()
                return {"id": row.id}
            _check_revision(row.revision, body.revision)
            if _utc(row.start_at) <= now:
                raise _invalid("已经开始的安排不能改期")
            timezone = row.timezone
            old_sources = (f"agenda_plan:{row.id}",)
            previous_appointment = _appointment(row)
            await _flag(
                session, actor=actor, first=previous_appointment.date_start, last=previous_appointment.date_end,
                now=now, sources=old_sources, refresh_hard=True, preserve_changed=False,
            )
        elif entry_id is not None:
            raise _not_found()
        if body.date_start != body.date_end:
            raise _invalid("时间约定首版只支持同一天")
        try:
            zone = strict_zone(timezone)
        except ZoneInfoNotFoundError as exc:
            raise _invalid("角色时区无法识别") from exc
        start_at = _local_minute_instant(body.date_start, start, zone)
        end_at = _local_minute_instant(body.date_end, end, zone)
        if end_at <= start_at or start_at <= now:
            raise _invalid("时段不存在或已经开始")
        if row is None:
            row = AgendaPlanRow(
                id=identifier, actor_id=actor, kind="other", title=PRIVATE_APPOINTMENT,
                commitment_level="confirmed", source_event_ids=[CALENDAR_SOURCE], revision=0,
            )
            session.add(row)
        else:
            row.revision += 1
        row.calendar_title, row.timezone, row.start_at, row.end_at = title, timezone, start_at, end_at
    else:
        if body.weekday is None:
            raise _invalid("请选择每周重复的星期")
        rule = await session.get(ScheduleRecurrenceRuleRow, identifier, with_for_update=True)
        if rule is not None:
            if rule.actor_id != actor or rule.state == "cancelled":
                raise _not_found()
            if entry_id is None:
                if (rule.title, rule.effective_start_day, rule.effective_end_day, rule.start_local_minute,
                    rule.end_local_minute, rule.weekday) != (
                    title, body.date_start, body.date_end, start, end, body.weekday,
                ):
                    raise _conflict()
                return {"id": rule.id}
            _check_revision(rule.revision, body.revision)
            old_sources = tuple(
                f"recurrence:{rule.id}:{d}" for d in _days(
                    max(rule.effective_start_day, display_day_for(now, rule.timezone)),
                    min(rule.effective_end_day, display_day_for(now, rule.timezone) + timedelta(days=90)),
                ) if d.weekday() == rule.weekday
            )
            await _flag(session, actor=actor, first=rule.effective_start_day,
                        last=rule.effective_end_day, now=now, sources=old_sources, refresh_hard=True, weekday=rule.weekday, preserve_changed=False)
            rule.revision += 1
            timezone = rule.timezone
        elif entry_id is not None:
            raise _not_found()
        else:
            rule = ScheduleRecurrenceRuleRow(
                id=identifier, actor_id=actor, subject_id=auth.user.subject_id,
                confirmation_source_ref=f"{CALENDAR_SOURCE}:{body.request_key}", state="active",
                revision=1, visibility="actor_private",
            )
            session.add(rule)
        rule.title, rule.weekday, rule.timezone = title, body.weekday, timezone
        rule.start_local_minute, rule.end_local_minute = start, end
        rule.effective_start_day, rule.effective_end_day = body.date_start, body.date_end
    await session.flush()
    await _flag(
        session, actor=actor, first=body.date_start, last=body.date_end, now=now,
        refresh_hard=True, weekday=body.weekday if body.kind == "weekly" else None,
    )
    return {"id": identifier}


@router.put("/weekly/{entry_id}/{day}")
async def exception(entry_id: str, day: date, body: ExceptionWrite, auth: CurrentAuth,
                    session: DbSession, settings: SettingsDep) -> dict[str, str]:
    await _authorize(auth, session)
    await _lock_writes(session, settings.actor_id)
    rule = await session.get(ScheduleRecurrenceRuleRow, entry_id, with_for_update=True)
    if rule is None or rule.actor_id != settings.actor_id or rule.state == "cancelled":
        raise _not_found()
    _check_revision(rule.revision, body.revision)
    now = datetime.now(UTC)
    if not rule.effective_start_day <= day <= rule.effective_end_day or day.weekday() != rule.weekday:
        raise _invalid("这一天不是原规则的发生日期")
    original = _local_minute_instant(day, rule.start_local_minute, strict_zone(rule.timezone))
    if original <= now:
        raise _invalid("不能修改已经发生的单次安排")
    row = await session.get(ScheduleRecurrenceExceptionRow, (entry_id, day), with_for_update=True)
    if body.action == "restore":
        if row is None:
            return {"id": entry_id}
        await session.delete(row)
    else:
        start, end = _clock_range(body.start_minute, body.end_minute) if body.action == "override" else (None, None)
        if start is not None and _local_minute_instant(day, start, strict_zone(rule.timezone)) <= now:
            raise _invalid("不能把单次安排改进过去")
        if row is None:
            row = ScheduleRecurrenceExceptionRow(rule_id=entry_id, occurrence_day=day)
            session.add(row)
        row.start_minute, row.end_minute = start, end
    rule.revision += 1
    await session.flush()
    await _flag(session, actor=rule.actor_id, first=day, last=day, now=now,
                sources=(f"recurrence:{rule.id}:{day}",), refresh_hard=True)
    return {"id": entry_id}


@router.delete("/{kind}/{entry_id}")
async def remove(kind: Literal["intent", "appointment", "weekly"], entry_id: str,
                 revision: int, auth: CurrentAuth, session: DbSession, settings: SettingsDep) -> dict[str, str]:
    await _authorize(auth, session)
    actor, now = settings.actor_id, datetime.now(UTC)
    await _lock_writes(session, actor)
    sources: tuple[str, ...]
    recurrence_weekday: int | None = None
    if kind == "intent":
        item = await session.scalar(select(ScheduleIntentionRow).where(
            ScheduleIntentionRow.id == entry_id, ScheduleIntentionRow.actor_id == actor,
        ).with_for_update())
        if item is None:
            raise _not_found()
        _check_revision(item.revision, revision)
        try:
            await IntentService(session, actor_id=actor).revoke(
                entry_id, evidence_ref=f"{CALENDAR_SOURCE}:cancel:{entry_id}", now=now,
            )
        except IntentError as exc:
            raise _invalid(str(exc)) from exc
        start, end = item.target_start_day, item.target_end_day
        sources = (f"intention:{item.id}",)
    elif kind == "appointment":
        row = await session.get(AgendaPlanRow, entry_id, with_for_update=True)
        if row is None or row.actor_id != actor or row.calendar_title is None or row.state != "planned":
            raise _not_found()
        _check_revision(row.revision, revision)
        if _utc(row.start_at) <= now:
            raise _invalid("已开始的时间约定不能取消")
        view = _appointment(row)
        start, end, sources = view.date_start, view.date_end, (f"agenda_plan:{row.id}",)
        row.state, row.revision = "cancelled", row.revision + 1
    else:
        rule = await session.get(ScheduleRecurrenceRuleRow, entry_id, with_for_update=True)
        if rule is None or rule.actor_id != actor or rule.state == "cancelled":
            raise _not_found()
        _check_revision(rule.revision, revision)
        start, end = rule.effective_start_day, rule.effective_end_day
        recurrence_weekday = rule.weekday
        today = display_day_for(now, rule.timezone)
        sources = tuple(
            f"recurrence:{rule.id}:{d}" for d in _days(max(start, today), min(end, today + timedelta(days=90)))
            if d.weekday() == rule.weekday
        )
        rule.state, rule.revision = "cancelled", rule.revision + 1
    await session.flush()
    await _flag(session, actor=actor, first=start, last=end, now=now, sources=sources,
                refresh_hard=kind != "intent", weekday=recurrence_weekday)
    return {"id": entry_id}


async def _proposal(
    body: ScheduleCommand, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> Proposal:
    await _authorize(auth, session)
    await _lock_writes(session, settings.actor_id)
    zones = await resolve_timezones(session, subject_id=auth.user.subject_id, env=settings.user_timezone)
    book = await load_book(session, settings.actor_id)
    try:
        return await propose(
            session, actor_id=settings.actor_id, subject_id=auth.user.subject_id,
            now=datetime.now(UTC), actor_timezone=zones.actor_timezone, book=book, command=body,
        )
    except UnknownCalendar as exc:
        raise LingError(ErrorCode.not_found, str(exc), status_code=404) from exc
    except RevisionConflict as exc:
        raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    except ValueError as exc:
        raise _invalid(str(exc)) from exc


async def _preview(session: DbSession, proposal: Proposal) -> SchedulePreview:
    record = proposal.record
    requested, truncated = proposal.preview_dates()
    by_day = {d: PreviewDay(day=d, before=[], after=[]) for d in requested}
    for first in sorted({d.replace(day=1) for d in requested}):
        for before, book in ((True, proposal.before), (False, proposal.after)):
            items, _, _, _ = await _read_month(
                session, record.actor_id, first, proposal.timezone, book,
            )
            for item in items:
                if item.kind == "intent":
                    continue
                for d in item.display_dates:
                    if d in by_day:
                        (by_day[d].before if before else by_day[d].after).append(item)
    def contents(entries: list[CalendarEntry]) -> list[dict]:
        # A revision belongs to the whole calendar. An unrelated weekday
        # does not need to look altered just because its sibling changed.
        return [entry.model_dump(exclude={"revision"}) for entry in entries]

    days = [
        day for day in by_day.values() if contents(day.before) != contents(day.after)
        or (proposal.adjustment and day.day in (
            proposal.adjustment.date_start, proposal.adjustment.target_day,
        ))
    ]
    # A cut through an ongoing shift is effective at confirmation. The wall
    # clock can advance between the two requests, but not past another boundary.
    snapshot = [day.model_dump(mode="json") for day in days]
    for preview, raw in zip(days, snapshot, strict=True):
        for side in ("before", "after"):
            for item, obj in zip(getattr(preview, side), raw[side], strict=True):
                for clock in ("start", "end"):
                    if getattr(item, clock + "_at") == record.effective_at:
                        obj[clock + "_at"] = obj[clock + "_minute"] = "now"
    token = digest([record.actor_id, record.request_hash, proposal.timezone, snapshot])
    return SchedulePreview(
        preview_token=token, days=days, truncated=truncated, timezone=proposal.timezone,
        replayed=proposal.replay,
    )


@router.post("/schedules/preview")
async def preview_schedule(
    body: ScheduleCommand, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> SchedulePreview:
    return await _preview(session, await _proposal(body, auth, session, settings))


@router.post("/schedules/apply")
async def apply_schedule(
    body: ScheduleCommand, auth: CurrentAuth, session: DbSession, settings: SettingsDep,
) -> ScheduleReceipt:
    proposal = await _proposal(body, auth, session, settings)
    record = proposal.record
    if not proposal.replay:
        if not body.preview_token:
            raise _invalid("请先预览日历变动")
        current = await _preview(session, proposal)
        if body.preview_token != current.preview_token:
            raise LingError(ErrorCode.conflict, "预览内容已变化，请重新核对后确认", status_code=409)
        session.add(record)
        await session.flush()
        await reconcile_schedule_change(session, proposal)
    elif record.action == "replay":
        session.add(record)
        await session.flush()
    return ScheduleReceipt(
        id=record.schedule_id, revision=record.revision, adjustment_id=record.adjustment_id,
        replayed=proposal.replay,
    )
