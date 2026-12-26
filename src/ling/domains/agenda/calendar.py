"""Owner calendar projection; no model or side effects on reads."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.calendar_book import CalendarBook, load_book
from ling.domains.agenda.calendar_rules import Occurrence as Occurrence
from ling.infra.models import (
    AgendaPlanRow,
    ScheduleRecurrenceExceptionRow,
    ScheduleRecurrenceRuleRow,
)

CALENDAR_SOURCE = "life_calendar"
PRIVATE_APPOINTMENT = "私人安排"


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


async def calendar_context(
    session: AsyncSession, *, actor_id: str, window_start: datetime, window_end: datetime,
    timezone: str = "UTC",
) -> dict[str, object]:
    """Private first-person planning context. No proof of attendance, location or activity."""
    book = await load_book(session, actor_id)
    items = await load_occurrences(
        session, actor_id=actor_id, window_start=window_start, window_end=window_end, book=book,
    )
    notes = [
        {"day": note.day.isoformat(), "category": note.category, "explanation": note.explanation}
        for note in book.notes(window_start, window_end, timezone)
    ]
    if not items and not notes:
        return {}
    appointments = list((await session.execute(select(
        AgendaPlanRow.start_at, AgendaPlanRow.end_at,
    ).where(
        AgendaPlanRow.actor_id == actor_id, AgendaPlanRow.commitment_level == "confirmed",
        AgendaPlanRow.state.in_(("planned", "active")),
        AgendaPlanRow.start_at < window_end, AgendaPlanRow.end_at > window_start,
    ))).all())
    events = []
    for item in items:
        zone = strict_zone(item.timezone)
        payload: dict[str, object] = {
            "source_id": item.source_id,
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
        if item.explanation:
            payload["explanation"] = item.explanation
        if any(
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


def calendar_source_refs(refs: object) -> bool:
    """Identify private data before legacy projection and its hidden counters."""
    if not isinstance(refs, (list, tuple)):
        return False
    return any(
        isinstance(value, str) and (
            value == CALENDAR_SOURCE or value.startswith(("recurrence:", "agenda_plan:lcal_"))
        )
        for value in refs
    )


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
    from ling.domains.agenda.outline_jobs import enqueue_manual_outline
    from ling.domains.agenda.timeline import load_commitment_anchors, plan_day_for
    from ling.infra.models import DayPlanRow, ScheduleSegmentRow
    from ling.infra.security import new_id

    plans = list(await session.scalars(select(DayPlanRow).where(
        DayPlanRow.actor_id == actor_id,
        DayPlanRow.plan_day.between(first, last),
        DayPlanRow.window_end_at > now,
    ).order_by(DayPlanRow.plan_day).with_for_update()))
    for plan in plans:
        revision = plan.revision + 1
        segments = list(await session.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.plan_id == plan.id,
            ScheduleSegmentRow.status == "current",
        )))
        if weekday is not None and plan.plan_day.weekday() != weekday:
            continue
        hard = [
            (max(anchor.start_at, plan.window_start_at), min(anchor.end_at, plan.window_end_at), anchor)
            for anchor in await load_commitment_anchors(
                session, actor_id=actor_id, window_start=plan.window_start_at, window_end=plan.window_end_at,
            ) if calendar_source_refs([anchor.source_id])
        ] if refresh_hard else []
        retired: set[str] = set()
        kept_calendar = {
            ref for segment in segments
            for ref in (segment.source_event_ids or [])
            if segment.anchor_kind and ref not in changed_sources
        }
        ordered = sorted(segments, key=lambda segment: ("block", "hour", "minute").index(segment.layer))
        for segment in ordered:
            if segment.start_at < now:
                continue
            references = set(segment.source_event_ids or ())
            editable = not segment.anchor_kind and segment.commitment_level != "confirmed"
            collision = editable and any(
                start < segment.end_at and end > segment.start_at for start, end, _ in hard
            )
            if segment.parent_id in retired or references.intersection(changed_sources) or collision:
                segment.status = "superseded"
                segment.revision_ended = revision
                retired.add(segment.id)
        created_starts: set[datetime] = set()
        for start, end, anchor in hard:
            if (start < now or start >= end or anchor.source_id in kept_calendar
                    or start in created_starts
                    or (not preserve_changed and anchor.source_id in changed_sources)):
                continue
            # Real hard collisions remain explicit in the month projection. Keep
            # already-started blocks and unrelated hard sources intact.
            session.add(ScheduleSegmentRow(
                id=new_id("seg"), plan_id=plan.id, actor_id=actor_id,
                kind="other", title=PRIVATE_APPOINTMENT, start_at=start, end_at=end,
                anchor_kind="commitment", commitment_level="confirmed", layer="block",
                source="rule", visibility="actor_private",
                source_event_ids=[anchor.source_id], revision_created=revision,
            ))
            created_starts.add(start)
        plan.revision = revision
        if not refresh_hard:
            was_dirty = plan.calendar_refresh_required
            plan.calendar_refresh_required = True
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
