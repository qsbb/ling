"""Owner calendar projection; no model or side effects on reads."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.calendar_book import CalendarBook, load_book
from ling.domains.agenda.calendar_rules import Occurrence as Occurrence
from ling.domains.schedule_sources import CALENDAR_SOURCE as CALENDAR_SOURCE
from ling.domains.schedule_sources import calendar_source_refs as calendar_source_refs
from ling.infra.models import (
    AgendaPlanRow,
    ScheduleRecurrenceExceptionRow,
    ScheduleRecurrenceRuleRow,
)

PRIVATE_APPOINTMENT = "私人安排"


def _actor_calendar_key(actor_id: str) -> int:
    digest = sha256(f"{CALENDAR_SOURCE}:mutate:{actor_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def lock_writes(session: AsyncSession, actor_id: str) -> None:
    """Serialize confirmed changes before locking their plan or commitment rows."""
    await session.execute(select(func.pg_advisory_xact_lock(_actor_calendar_key(actor_id))))


async def pin_for_plan(session: AsyncSession, actor_id: str) -> bool:
    """Fence the final calendar recheck and insertion of a not-yet-visible day.

    Never wait while holding a day row. An edit may already be waiting for it.
    """
    return bool(await session.scalar(select(
        func.pg_try_advisory_xact_lock_shared(_actor_calendar_key(actor_id)),
    )))


def expand_occurrences(
    rule: ScheduleRecurrenceRuleRow,
    exceptions: dict[date, ScheduleRecurrenceExceptionRow],
    *,
    window_start: datetime,
    window_end: datetime,
) -> list[Occurrence]:
    """Expand in the rule's own wall-clock zone and clip by half-open intersection."""
    from ling.domains.agenda.timeline import _local_minute_instant, resolve_zone

    if rule.state != "active":
        return []
    zone = resolve_zone(rule.timezone)
    current = max(window_start.astimezone(zone).date(), rule.effective_start_day)
    last = min(window_end.astimezone(zone).date(), rule.effective_end_day)
    current += timedelta(days=(rule.weekday - current.weekday()) % 7)
    results: list[Occurrence] = []
    while current <= last:
        exception = exceptions.get(current)
        start_minute = rule.start_local_minute if exception is None else exception.start_minute
        end_minute = rule.end_local_minute if exception is None else exception.end_minute
        if start_minute is not None and end_minute is not None:
            start = _local_minute_instant(current, start_minute, zone)
            end = _local_minute_instant(current, end_minute, zone)
            if start < end and start < window_end and end > window_start:
                results.append(Occurrence(
                    rule.id, current, rule.title, start, end,
                    exception is not None, rule.revision, timezone=rule.timezone,
                    adjustment_actions=("override",) if exception is not None else (),
                ))
        current += timedelta(days=7)
    return results


async def _legacy_occurrences(
    session: AsyncSession, *, actor_id: str, window_start: datetime, window_end: datetime,
) -> list[Occurrence]:
    # All supported IANA offsets are within one UTC day. Windows are small and bounded
    # by the caller (one day or one month).
    first = window_start.astimezone(UTC).date() - timedelta(days=1)
    last = window_end.astimezone(UTC).date() + timedelta(days=1)
    rules = list(await session.scalars(select(ScheduleRecurrenceRuleRow).where(
        ScheduleRecurrenceRuleRow.actor_id == actor_id,
        ScheduleRecurrenceRuleRow.state == "active",
        ScheduleRecurrenceRuleRow.effective_end_day >= first,
        ScheduleRecurrenceRuleRow.effective_start_day <= last,
    )))
    if not rules:
        return []
    exceptions: dict[str, dict[date, ScheduleRecurrenceExceptionRow]] = {}
    for row in await session.scalars(select(ScheduleRecurrenceExceptionRow).where(
        ScheduleRecurrenceExceptionRow.rule_id.in_([rule.id for rule in rules]),
        ScheduleRecurrenceExceptionRow.occurrence_day.between(first, last),
    )):
        exceptions.setdefault(row.rule_id, {})[row.occurrence_day] = row
    return sorted(
        (item for rule in rules for item in expand_occurrences(
            rule, exceptions.get(rule.id, {}), window_start=window_start, window_end=window_end,
        )),
        key=lambda item: (item.start_at, item.end_at, item.source_id),
    )


async def load_occurrences(
    session: AsyncSession, *, actor_id: str, window_start: datetime, window_end: datetime,
    book: CalendarBook | None = None,
) -> list[Occurrence]:
    """A single, full-duration source for the monthly, daily and action views."""
    if book is None:
        book = await load_book(session, actor_id)
    items = await _legacy_occurrences(
        session, actor_id=actor_id, window_start=window_start, window_end=window_end,
    )
    items.extend(book.expand(window_start, window_end))
    return sorted(items, key=lambda item: (item.start_at, item.end_at, item.source_id))


async def load_occurrence(
    session: AsyncSession, *, actor_id: str, source_id: str,
    window_start: datetime, window_end: datetime,
) -> Occurrence | None:
    """Revalidate the source rather than interpreting a stale day-plan segment."""
    if not source_id.startswith("recurrence:") or window_start >= window_end:
        return None
    items = await load_occurrences(
        session, actor_id=actor_id, window_start=window_start, window_end=window_end,
    )
    matches = [item for item in items if item.source_id == source_id]
    return matches[0] if len(matches) == 1 else None


def preparation_refs(item: Occurrence) -> list[str]:
    """Bind a draft to this particular event, not every revision of its term."""
    values = [
        item.source_id, item.start_at.isoformat(), item.end_at.isoformat(),
        item.title, item.category, item.location, item.timezone, item.preparation_minutes,
        item.teaching_week, item.adjustment_ids,
    ]
    revision = sha256(json.dumps(values).encode()).hexdigest()
    return [item.source_id, f"calendar_revision:{revision}"]


async def valid_preparation(
    session: AsyncSession, *, actor_id: str, refs: Sequence[object],
    window_start: datetime, window_end: datetime,
) -> bool:
    """Only a matching, still upcoming event may authorize its preparation."""
    ids = {
        ref for ref in refs if isinstance(ref, str) and ref.startswith("recurrence:")
    }
    revisions = {
        ref for ref in refs if isinstance(ref, str) and ref.startswith("calendar_revision:")
    }
    if len(ids) != 1 or len(revisions) != 1 or window_start >= window_end:
        return False
    item = await load_occurrence(
        session, actor_id=actor_id, source_id=next(iter(ids)),
        window_start=window_start, window_end=window_end + timedelta(days=1, microseconds=1),
    )
    return bool(
        item and item.start_at >= window_end and preparation_refs(item)[1] in revisions
    )


async def personal_conflicts(
    session: AsyncSession, *, actor_id: str, subject_id: str | None,
    intervals: Iterable[tuple[datetime, datetime]],
) -> set[tuple[datetime, datetime]]:
    """Only report which already visible intervals overlap this viewer's reservations."""
    from ling.domains.agenda.timeline import load_personal_commitment_anchors

    if not subject_id:
        return set()
    times = sorted(set(intervals))
    if not times:
        return set()
    # An overnight occurrence may extend outside either end of the requested
    # month. Check its entire span to give both projections the same flag.
    reservations = iter(await load_personal_commitment_anchors(
        session, actor_id=actor_id, subject_id=subject_id,
        window_start=times[0][0], window_end=max(end for _, end in times),
    ))
    reserved = next(reservations, None)
    conflicts = set()
    for start, end in times:
        while reserved and reserved.end_at <= start:
            reserved = next(reservations, None)
        if reserved is None:
            break
        if reserved.start_at < end:
            conflicts.add((start, end))
    return conflicts


async def calendar_context(
    session: AsyncSession, *, actor_id: str, window_start: datetime, window_end: datetime,
    timezone: str = "UTC", subject_id: str | None = None,
) -> dict[str, object]:
    """Private first-person planning context. No proof of attendance, location or activity."""
    book = await load_book(session, actor_id)
    items = [
        item for item in await load_occurrences(
            session, actor_id=actor_id, window_start=window_start,
            window_end=window_end + timedelta(days=1), book=book,
        ) if item.start_at < window_end or (item.prepare_at and item.prepare_at < window_end)
    ]
    notes = [
        {
            "day": note.day.isoformat(), "category": note.category,
            "action": note.action, "explanation": note.explanation,
        }
        for note in book.notes(window_start, window_end, timezone)
    ]
    if not items and not notes:
        return {}
    appointments = list((await session.execute(select(
        AgendaPlanRow.start_at, AgendaPlanRow.end_at,
    ).where(
        AgendaPlanRow.actor_id == actor_id, AgendaPlanRow.commitment_level == "confirmed",
        AgendaPlanRow.state.in_(("planned", "active")),
        AgendaPlanRow.start_at < max((i.end_at for i in items), default=window_end),
        AgendaPlanRow.end_at > window_start,
    ))).all())
    conflicts = await personal_conflicts(
        session, actor_id=actor_id, subject_id=subject_id,
        intervals=((item.start_at, item.end_at) for item in items),
    )
    events = []
    for item in items:
        zone = strict_zone(item.timezone)
        payload: dict[str, object] = {
            "source_id": item.source_id,
            "revision_ref": preparation_refs(item)[1],
            "category": item.category,
            "title": item.title,
            "start_at": item.start_at.astimezone(zone).isoformat(),
            "end_at": item.end_at.astimezone(zone).isoformat(),
        }
        if item.location:
            payload["location"] = item.location
        if item.prepare_at:
            payload["prepare_at"] = item.prepare_at.astimezone(zone).isoformat()
        if item.teaching_week:
            payload["teaching_week"] = item.teaching_week
        if item.origin_day and item.origin_day != item.occurrence_day:
            payload["origin_day"] = item.origin_day.isoformat()
        if item.adjustment_actions:
            payload["actions"] = list(item.adjustment_actions)
        if item.explanation:
            payload["explanation"] = item.explanation
        if (item.start_at, item.end_at) in conflicts or any(
            item is not other and item.start_at < other.end_at and item.end_at > other.start_at
            for other in items
        ) or any(left < item.end_at and right > item.start_at for left, right in appointments):
            payload["conflict"] = True
        events.append(payload)
    view: dict[str, object] = {"events": events, "notes": notes}
    view["snapshot"] = sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()
    return view


def strict_zone(name: str) -> ZoneInfo:
    """Reject an invalid submitted zone instead of silently moving a confirmed event."""
    return ZoneInfo(name)


async def flag_existing_days(
    session: AsyncSession,
    *,
    actor_id: str,
    first: date,
    last: date,
    now: datetime,
    changed_sources: tuple[str, ...] = (),
    refresh_hard: bool = False,
    weekday: int | None = None,
    preserve_changed: bool = True,
) -> None:
    """Fence stale generators and reconcile new hard anchors only in touched plans.

    Preserve untouched flexible sections, and leave missing plans to the existing planner.
    A soft change only marks the day as eligible for a fresh decision; it does not add a slot.
    """
    from ling.domains.agenda import nights
    from ling.domains.agenda.calendar_reconcile import reconcile_plan
    from ling.domains.agenda.outline_jobs import enqueue_manual_outline
    from ling.domains.agenda.timeline import plan_day_for
    from ling.infra.models import DayPlanRow, ScheduleSegmentRow

    plans = list(await session.scalars(select(DayPlanRow).where(
        DayPlanRow.actor_id == actor_id,
        DayPlanRow.plan_day.between(first - timedelta(days=int(refresh_hard)), last),
        DayPlanRow.window_end_at > now,
    ).order_by(DayPlanRow.plan_day).with_for_update().execution_options(populate_existing=True)))
    for plan in plans:
        if plan.plan_day < first or (weekday is not None and plan.plan_day.weekday() != weekday):
            if refresh_hard and plan.night and await nights.reconcile_calendar_night(
                session, plan, now=now, revision=plan.revision + 1,
                omit=() if preserve_changed else changed_sources,
            ):
                plan.revision += 1
                plan.updated_at = now
            continue
        if refresh_hard:
            await reconcile_plan(
                session, plan, now=now, changed_sources=set(changed_sources),
                omit=() if preserve_changed else changed_sources,
            )
            continue
        revision = plan.revision + 1
        segments = list(await session.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.plan_id == plan.id,
            ScheduleSegmentRow.status == "current",
        )))
        retired: set[str] = set()
        ordered = sorted(segments, key=lambda segment: ("block", "hour", "minute").index(segment.layer))
        for segment in ordered:
            if segment.start_at < now:
                continue
            references = set(segment.source_event_ids or ())
            if segment.parent_id in retired or references.intersection(changed_sources):
                segment.status = "superseded"
                segment.revision_ended = revision
                retired.add(segment.id)
        plan.revision = revision
        was_dirty = plan.calendar_refresh_required
        plan.calendar_refresh_required = True
        plan.outline = None
        # A calendar edit is a new chance to decide, not a commitment to
        # schedule the item. Reuse the same worker and model budget as the
        # rest of the agenda, and never pre-generate distant plans.
        today = plan_day_for(now, plan.timezone)
        if not was_dirty and today <= plan.plan_day <= today + timedelta(days=1):
            await enqueue_manual_outline(
                session, actor_id=actor_id, plan_day=plan.plan_day, force=False,
                request_id=f"{CALENDAR_SOURCE}:{plan.revision}", now=now,
            )
    await session.flush()
