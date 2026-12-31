"""Reconcile existing day plans without generating activities or new plans."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.agenda.calendar_book import CalendarBook
from ling.domains.agenda.calendar_commands import Proposal
from ling.domains.agenda.calendar_rules import DAY, Occurrence, dates
from ling.infra.local_time import resolve_local_minute
from ling.infra.models import DayPlanRow, ScheduleSegmentRow
from ling.infra.security import new_id


def _relevant(
    book: CalendarBook, plan: DayPlanRow, schedule_id: str,
) -> dict[str, Occurrence]:
    from ling.domains.agenda.nights import planned_bounds

    start, end = plan.window_start_at, plan.window_end_at
    night = planned_bounds(plan)
    if night:
        end = max(end, night[1])
    return {
        event.source_id: replace(event, revision=0)
        for event in book.expand(start, end + DAY)
        if event.schedule_id == schedule_id
        and (event.start_at < end or (event.prepare_at and event.prepare_at < end))
    }


async def _plans(
    session: AsyncSession, actor_id: str, now: datetime, windows: list[tuple[datetime, datetime]],
) -> list[DayPlanRow]:
    # Include preparation on the preceding day. Select real plans by UTC
    # window, not by another zone's weekday or a fixed look-ahead limit.
    return list(await session.scalars(select(DayPlanRow).where(
        DayPlanRow.actor_id == actor_id,
        DayPlanRow.window_end_at > now,
        or_(*(
            and_(DayPlanRow.window_start_at < end, DayPlanRow.window_end_at > start - DAY)
            for start, end in windows
        )),
    ).order_by(DayPlanRow.plan_day).with_for_update().execution_options(populate_existing=True)))


@dataclass(frozen=True)
class LegacyPeriod:
    """Where a single-weekday rule or appointment applied before or after an edit."""

    id: str
    first: date
    last: date
    zone: ZoneInfo
    weekday: int | None

    def sources(self, start: datetime, end: datetime) -> set[str]:
        first = max(self.first, start.astimezone(self.zone).date())
        last = min(self.last, (end - timedelta(microseconds=1)).astimezone(self.zone).date())
        if self.weekday is None:
            return {f"agenda_plan:{self.id}"} if first <= last else set()
        return {
            f"recurrence:{self.id}:{day}" for day in dates(first, last)
            if day.weekday() == self.weekday
        }


async def reconcile_legacy_change(
    session: AsyncSession, *, actor_id: str, now: datetime, periods: list[LegacyPeriod],
) -> None:
    windows = [
        (resolve_local_minute(p.first, 0, p.zone), resolve_local_minute(p.last, 1440, p.zone))
        for p in periods
    ]
    for plan in await _plans(session, actor_id, now, windows):
        start, end = plan.window_start_at, plan.window_end_at
        refs = {ref for p in periods for ref in p.sources(start, end)}
        upcoming = {ref for p in periods for ref in p.sources(end, end + DAY)} - refs
        if upcoming:
            sources = await session.scalars(select(ScheduleSegmentRow.source_event_ids).where(
                ScheduleSegmentRow.plan_id == plan.id, ScheduleSegmentRow.status == "current",
                ScheduleSegmentRow.anchor_kind == "", ScheduleSegmentRow.start_at >= now,
            ))
            refs.update(ref for row in sources for ref in row if ref in upcoming)
        if refs:
            await reconcile_plan(session, plan, now=now, changed_sources=refs)
        elif upcoming and plan.night:
            from ling.domains.agenda.nights import reconcile_calendar_night

            if await reconcile_calendar_night(session, plan, now=now, revision=plan.revision + 1):
                plan.revision += 1
                plan.updated_at = now
    await session.flush()


async def reconcile_reservation(
    session: AsyncSession, *, actor_id: str, now: datetime, commitment_id: str,
    due_at: datetime, duration_minutes: int | None, previous: datetime | None = None,
    cancelled: bool = False,
) -> None:
    """Project a booking into existing days after the promise and its clock have changed."""
    from ling.domains.agenda import nights, timeline

    if duration_minutes == 0 or previous == due_at:
        return
    minutes = timeline.COMMITMENT_PROTECTIVE_MINUTES if duration_minutes is None else duration_minutes
    ref = f"commitment:{commitment_id}"
    windows = []
    for origin in (previous, due_at):
        if origin is None:
            continue
        start = origin.astimezone(UTC)
        end = start + timedelta(minutes=minutes)
        if end > now:
            windows.append((max(start, now), end))
    if not windows:
        return
    for plan in await _plans(session, actor_id, now, windows):
        touched = any(
            start < plan.window_end_at and plan.window_start_at < end for start, end in windows
        )
        if touched and cancelled:
            # A replayed cancellation has no remaining future projection to retire.
            touched = bool(await session.scalar(select(ScheduleSegmentRow.id).where(
                ScheduleSegmentRow.plan_id == plan.id, ScheduleSegmentRow.status == "current",
                ScheduleSegmentRow.anchor_source_key == ref, ScheduleSegmentRow.end_at > now,
            ).limit(1)))
        if touched:
            await reconcile_plan(session, plan, now=now, changed_sources={ref})
        elif plan.night and await nights.reconcile_calendar_night(
            session, plan, now=now, revision=plan.revision + 1,
        ):
            plan.revision += 1
            plan.updated_at = now
    await session.flush()


async def reconcile_schedule_change(session: AsyncSession, proposal: Proposal) -> None:
    record = proposal.record
    zone = ZoneInfo(proposal.timezone)
    windows = [
        (resolve_local_minute(first, 0, zone), resolve_local_minute(last + DAY, 1440, zone))
        for first, last in proposal.affected()
    ]
    plans = await _plans(session, record.actor_id, record.effective_at, windows)
    for plan in plans:
        before = _relevant(proposal.before, plan, record.schedule_id)
        after = _relevant(proposal.after, plan, record.schedule_id)
        changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
        # An evening draft may prepare for tomorrow, before the commute itself.
        changed.update(await _stale_preparations(session, proposal, plan))
        if changed:
            await reconcile_plan(
                session, plan, now=record.effective_at, changed_sources=changed,
            )
    await session.flush()


async def _stale_preparations(
    session: AsyncSession, proposal: Proposal, plan: DayPlanRow,
) -> set[str]:
    from ling.domains.agenda.calendar import preparation_refs

    sources = await session.scalars(select(ScheduleSegmentRow.source_event_ids).where(
        ScheduleSegmentRow.plan_id == plan.id, ScheduleSegmentRow.status == "current",
        ScheduleSegmentRow.anchor_kind == "", ScheduleSegmentRow.start_at >= proposal.record.effective_at,
    ))
    prefix = f"recurrence:{proposal.record.schedule_id}:"
    linked = [
        (ref, refs) for refs in sources for ref in refs
        if isinstance(ref, str) and ref.startswith(prefix)
    ]
    if not linked:
        return set()
    current = {
        item.source_id: preparation_refs(item)[1] for item in proposal.after.expand(
            plan.window_start_at, plan.window_end_at + DAY,
        )
    }
    return {key for key, refs in linked if current.get(key) not in refs}


async def reconcile_plan(
    session: AsyncSession, plan: DayPlanRow, *, now: datetime, changed_sources: set[str],
    omit: tuple[str, ...] = (),
) -> None:
    """Replace only affected anchors, dependent preparations and colliding flexible blocks."""
    from ling.domains.agenda import nights, timeline
    from ling.domains.agenda.calendar import calendar_source_refs

    start, end = plan.window_start_at, plan.window_end_at
    revision = plan.revision + 1
    await nights.reconcile_calendar_night(session, plan, now=now, revision=revision, omit=omit)
    rows = list(await session.scalars(select(ScheduleSegmentRow).where(
        ScheduleSegmentRow.plan_id == plan.id,
        ScheduleSegmentRow.status == "current",
        ScheduleSegmentRow.end_at > now,
    ).with_for_update()))
    commitments = {ref for ref in changed_sources if ref.startswith("commitment:")}
    hard = [
        item for item in await timeline.load_commitment_anchors(
            session, actor_id=plan.actor_id, window_start=start, window_end=end,
        ) if item.source_id not in omit
    ]
    view = await nights.windows(session, plan.actor_id, plan.plan_day, plan.timezone)
    resolved, _ = timeline.resolve_anchor_conflicts(
        [*view.anchors(), *hard], window_start=start, window_end=end, routine=view.routine,
    )
    # A calendar change can trim or restore a night that was planned
    # before. It cannot create a bedtime on an otherwise empty day.
    baseline = (await session.execute(select(
        ScheduleSegmentRow.start_at, ScheduleSegmentRow.end_at,
    ).where(
        ScheduleSegmentRow.plan_id == plan.id, ScheduleSegmentRow.source == "baseline",
        ScheduleSegmentRow.anchor_kind == "sleep", ScheduleSegmentRow.end_at > now,
    ))).all()
    desired = timeline.rule_outline(
        anchors=[
            a for a in resolved
            if calendar_source_refs([a.source_id]) or a.source_id in commitments
            or (a.kind == "sleep" and not a.source_id and any(
                left < a.end_at and right > a.start_at for left, right in baseline
            ))
        ], window_start=start, window_end=end, not_before=now,
    )
    additions = {}
    for draft in desired:
        if draft.start_at < now:
            # Restoring an early shift's time does not make the person go
            # back to bed, or add a second full night over elapsed segments.
            active = next((
                row for row in rows if row.start_at < now and row.anchor_kind == draft.anchor_kind
                and (row.source == "baseline" if draft.anchor_kind == "sleep"
                     else draft.source_event_ids[0] in row.source_event_ids)
            ), None)
            if draft.anchor_kind == "sleep" and active is None:
                continue
            draft = replace(draft, start_at=max(draft.start_at, active.start_at if active else now))
        additions[(draft.start_at, draft.end_at, tuple(draft.source_event_ids))] = draft
    calendar = [
        a for a in additions.values()
        if a.anchor_kind == "commitment" and a.source_event_ids[0] in changed_sources
    ]
    retired: set[str] = set()
    for row in sorted(rows, key=lambda r: ("block", "hour", "minute").index(r.layer)):
        refs = tuple(row.source_event_ids or ())
        managed = (
            (row.anchor_kind == "commitment" and (calendar_source_refs(refs) or commitments.intersection(refs)))
            or (row.anchor_kind == "sleep" and row.source == "baseline")
        )
        if managed:
            if additions.pop((row.start_at, row.end_at, refs), None) is not None:
                continue
            # The original row remains available to activity receipts and
            # older revisions. Carry its elapsed part into the current view.
            if row.start_at < now and not any(
                d.start_at == row.start_at and d.anchor_kind == row.anchor_kind
                and (row.anchor_kind == "sleep" or d.source_event_ids[0] in refs)
                for d in additions.values()
            ):
                session.add(ScheduleSegmentRow(
                    id=new_id("seg"), plan_id=plan.id, actor_id=plan.actor_id,
                    layer="block", kind=row.kind, title=row.title, attention=row.attention, start_at=row.start_at,
                    end_at=now, source=row.source, anchor_kind=row.anchor_kind,
                    anchor_source_key=row.anchor_source_key, is_leaf=False,
                    commitment_level=row.commitment_level, visibility=row.visibility,
                    source_event_ids=list(refs), revision_created=revision,
                ))
        elif row.start_at < now or row.anchor_kind or row.commitment_level == "confirmed" or not (
            row.parent_id in retired or changed_sources.intersection(refs)
            or any(a.start_at < row.end_at and a.end_at > row.start_at for a in calendar)
        ):
            continue
        row.status = "superseded"
        row.revision_ended = revision
        retired.add(row.id)
    for draft in additions.values():
        commitment = draft.anchor_kind == "commitment"
        session.add(ScheduleSegmentRow(
            id=new_id("seg"), plan_id=plan.id, actor_id=plan.actor_id,
            kind=draft.kind, title=draft.title, start_at=draft.start_at, end_at=draft.end_at,
            layer="block", source=draft.source, anchor_kind=draft.anchor_kind, is_leaf=False,
            anchor_source_key=draft.source_event_ids[0] if commitment else "",
            commitment_level="confirmed", visibility=draft.visibility,
            source_event_ids=list(draft.source_event_ids), revision_created=revision,
        ))
    plan.revision = revision
    plan.updated_at = now
    await session.flush()
