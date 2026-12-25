"""A bounded chance to reflect in a verified gap, not a task or an activity."""

from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.agenda.nights import windows
from ling.domains.agenda.observation_sources import autonomous_life_epoch
from ling.domains.agenda.timeline import (
    boundary_view,
    load_commitment_anchors,
    plan_day_for,
    plan_day_window,
    resolve_plan_timezone,
)
from ling.domains.presence.body import rest
from ling.infra.models import (
    ActivityRow,
    AgendaPlanRow,
    DayPlanRow,
    OutboxEvent,
    ScheduleSegmentRow,
    SpeakLeaseRow,
)
from ling.kernel.reflection import active_lease

TOPIC = "activity.intent.consider"
_ID_PREFIX = "gap_"


def _boundary_id(actor: str, timezone: str, plan_day: str, epoch: int, end: str = "") -> str:
    # Poll time is not a new opportunity. A later free interval ends at a different boundary.
    key = f"{actor}\0{timezone}\0{plan_day}\0{epoch}"
    if end:
        key += f"\0{end}"
    return _ID_PREFIX + sha256(key.encode()).hexdigest()[:40]


def _listen_until(now: datetime, endpoint: datetime, start: datetime) -> datetime:
    return min(endpoint, start) if start > now else endpoint


async def _window(
    db: AsyncSession, settings: Settings, now: datetime, *, lock: bool,
) -> tuple[str, str, datetime, int] | None:
    actor = settings.actor_id
    if not settings.autonomous_life_enabled:
        return None
    epoch = await autonomous_life_epoch(db, actor, lock=lock)
    if epoch is None:
        return None
    if (await rest(db, actor, now)).occupied:
        return None
    # In-flight dialogue and actual work are not free-time gaps.
    from ling.kernel.work.boundaries import attention

    if await attention(db, actor, now) is None:
        return None
    if await db.scalar(select(SpeakLeaseRow.actor_id).where(
        SpeakLeaseRow.actor_id == actor, SpeakLeaseRow.expires_at > now,
    )):
        return None
    if await db.scalar(select(ActivityRow.id).where(
        ActivityRow.actor_id == actor, ActivityRow.state == "running",
    ).limit(1)):
        return None
    timezone, _ = await resolve_plan_timezone(db)
    day = plan_day_for(now, timezone)
    _, end = plan_day_window(day, timezone)
    if lock:
        # Serialize with ordinary revisions of the existing day. This is not a plan write.
        await db.scalar(select(DayPlanRow.id).where(
            DayPlanRow.actor_id == actor, DayPlanRow.plan_day == day,
        ).with_for_update())
    view = await boundary_view(db, actor_id=actor, now=now, plan_day=day)
    if view.sleep or view.active_leaf or view.commitment:
        return None
    if view.window_end is not None:
        end = min(end, view.window_end)
    for anchor in (await windows(db, actor, day, timezone)).anchors():
        if anchor.start_at <= now < anchor.end_at:
            return None
        end = _listen_until(now, end, anchor.start_at)
    if not view.has_plan:
        legacy = (await db.execute(select(AgendaPlanRow.start_at).where(
            AgendaPlanRow.actor_id == actor, AgendaPlanRow.state.in_(("planned", "active")),
            AgendaPlanRow.end_at > now, AgendaPlanRow.start_at < end,
        ).order_by(AgendaPlanRow.start_at).limit(1))).scalar_one_or_none()
        if legacy is not None and legacy <= now:
            return None
        if legacy is not None:
            end = _listen_until(now, end, legacy)
    else:
        upcoming = (await db.execute(select(ScheduleSegmentRow.start_at).where(
            ScheduleSegmentRow.plan_id == view.plan_id, ScheduleSegmentRow.status == "current",
            or_(ScheduleSegmentRow.is_leaf.is_(True), ScheduleSegmentRow.anchor_kind != ""),
            ScheduleSegmentRow.start_at > now,
        ).order_by(ScheduleSegmentRow.start_at).limit(1))).scalar_one_or_none()
        if upcoming is not None:
            end = _listen_until(now, end, upcoming)
    if end <= now:
        return None
    for anchor in await load_commitment_anchors(db, actor_id=actor, window_start=now, window_end=end):
        if anchor.start_at <= now < anchor.end_at:
            return None
        end = _listen_until(now, end, anchor.start_at)
    return (timezone, day.isoformat(), end, epoch) if now < end else None


async def offer_if_free(db: AsyncSession, settings: Settings, *, now: datetime) -> bool:
    """Existing time-boundary tick; duplicates never add a second offer."""
    window = await _window(db, settings, now, lock=False)
    if not window:
        return False
    from ling.kernel.solitude import config, generation, may_offer

    timezone, plan_day, end, epoch = window
    end_at = end.astimezone(UTC).isoformat()
    ref = _boundary_id(settings.actor_id, timezone, plan_day, epoch, end_at)
    if not await may_offer(db, await config(db, settings), ref):
        return False
    # The earlier day-wide key may already cover this exact interval after upgrade.
    legacy = await origin(db, settings, _boundary_id(settings.actor_id, timezone, plan_day, epoch))
    if legacy:
        try:
            if datetime.fromisoformat(legacy["end_at"]) == end:
                return False
        except ValueError:
            pass
    result = await db.scalar(insert(OutboxEvent).values(
        id=f"offer_{ref}", topic=TOPIC, available_at=now, created_at=now,
        payload={
            "life_boundary_id": ref, "actor_id": settings.actor_id, "plan_day": plan_day,
            "timezone": timezone, "start_at": now.isoformat(), "end_at": end_at,
            "autonomous_epoch": epoch, "reflection_generation": await generation(db),
            # An older worker sees no ActivityRow for this namespaced opaque id
            # and acknowledges it without action; no fake activity is created.
            "source_activity_id": ref,
        },
    ).on_conflict_do_nothing().returning(OutboxEvent.id))
    return bool(result)


async def _event(
    db: AsyncSession, settings: Settings, boundary_id: str, *, lock: bool = False,
) -> OutboxEvent | None:
    if not isinstance(boundary_id, str) or not boundary_id.startswith(_ID_PREFIX) or len(boundary_id) != 44:
        return None
    event = await db.get(OutboxEvent, f"offer_{boundary_id}", with_for_update=lock, populate_existing=True)
    payload = event.payload if event else None
    if not event or event.topic != TOPIC or not isinstance(payload, dict):
        return None
    if payload.get("actor_id") != settings.actor_id or payload.get("life_boundary_id") != boundary_id:
        return None
    if type(payload.get("autonomous_epoch")) is not int or not all(
        isinstance(payload.get(key), str) for key in ("timezone", "plan_day", "start_at", "end_at")
    ):
        return None
    identity = (settings.actor_id, payload["timezone"], payload["plan_day"], payload["autonomous_epoch"])
    if boundary_id not in {_boundary_id(*identity, payload["end_at"]), _boundary_id(*identity)}:
        return None
    return event


async def origin(db: AsyncSession, settings: Settings, boundary_id: str) -> dict | None:
    """Past boundaries may remain provenance; they don't become completed work."""
    event = await _event(db, settings, boundary_id)
    return dict(event.payload) if event and event.state in {"pending", "in_flight", "done"} else None


async def live(
    db: AsyncSession, settings: Settings, boundary_id: str, now: datetime, *, lock: bool = False,
) -> dict | None:
    window = await _window(db, settings, now, lock=lock)
    if window is None:
        return None
    timezone, day, end, epoch = window
    event = await _event(db, settings, boundary_id, lock=lock)
    if not event:
        return None
    claim = active_lease.get()
    if claim:
        if claim.event_id != event.id or not await claim.valid(db, topic=TOPIC, lock=lock):
            return None
    elif event.state != "pending":
        return None
    data = event.payload
    if (data["timezone"], data["plan_day"], data["autonomous_epoch"]) != (timezone, day, epoch):
        return None
    try:
        if datetime.fromisoformat(data["end_at"]) != end or not datetime.fromisoformat(data["start_at"]) <= now < end:
            return None
    except (TypeError, ValueError):
        return None
    from ling.kernel.solitude import generation

    if data.get("reflection_generation") != await generation(db):
        return None
    return dict(data)
