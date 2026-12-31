"""One private, actor-requested return to a planning question. This grants no action."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import array

from ling.domains.agenda.day_context import _stamp, valid_sources
from ling.domains.evidence_kinds import schedule_choice
from ling.domains.presence.service import can_simulate_food, verified_actions
from ling.domains.schedule_sources import schedule_current
from ling.infra.agenda_source_refs import autonomous_life_epoch, stale_schedule_observations
from ling.infra.models import ActivityRow, ActorRoutineRow, DayPlanRow, ScheduleSegmentRow
from ling.infra.security import new_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


MISSING = object()


@dataclass(frozen=True)
class Offer:
    epoch: int
    food: bool

    def instruction(self, *, cancel: bool = False) -> str:
        parts = [
            '若今天还有一件事想留待稍后再决定，可用顶层 revisit，非必填，只能一项。'
            'revise、keep、leave_open 可选 {"at":"目标日未来的当地时刻（ISO，带当地偏移）","note":"想再考虑的事"}。'
            '到时只再想一次，不预设已经发生任何事。'
        ]
        if self.food:
            parts.append(
                '也可改用 {"after_eat":1,"note":"想再考虑的事"}，数字指本次 items 从 1 数的第几项新安排的 meal。'
                '只在有对应模拟进食记录后再想。两种条件不能合用。'
            )
        if cancel:
            parts.append('不提会保留原来未到的条件，明确取消它用 revisit:null。')
        parts.append("note 最多120字，只写自己的问题，省略他人信息、代号和推理，不创建行动或联系。")
        return "".join(parts)


async def offer(
    db: AsyncSession, actor: str, config_reader, *, enabled: bool, lock: bool = False,
) -> Offer | None:
    if not enabled or config_reader is None:
        return None
    epoch = await autonomous_life_epoch(db, actor, lock=lock)
    if epoch is None:
        return None
    config = await config_reader.effective()
    if not config.resolve_profile("life.plan").usable:
        return None
    food = config.resolve_profile("life.action").usable and await can_simulate_food(db, actor)
    return Offer(epoch, food)


def _timing(plan: DayPlanRow) -> str:
    return _stamp([plan.id, plan.plan_day.isoformat(), plan.timezone, plan.timezone_revision,
                   plan.routine_revision, plan.night])


def _meal(row: ScheduleSegmentRow) -> str:
    return _stamp([row.kind, row.title, row.detail, row.attention, row.place_id, (row.end_at - row.start_at).total_seconds()])


def pending(plan: DayPlanRow) -> dict | None:
    data = (plan.outline or {}).get("revisit")
    return data if isinstance(data, dict) else None


def replace_request(plan: DayPlanRow, request: dict | None, now: datetime) -> None:
    data = dict(plan.outline or {})
    data.pop("revisit", None)
    if request:
        data["revisit"] = request
    plan.outline = data or None
    plan.updated_at = now


def local_instant(value: object, zone: ZoneInfo, start: datetime, end: datetime, now: datetime) -> datetime | None:
    """Round trip the supplied offset, including the two distinct instants at a DST fold."""
    if not isinstance(value, str):
        return None
    try:
        local = datetime.fromisoformat(value)
        if not local.tzinfo or local.second or local.microsecond:
            return None
        instant = local.astimezone(UTC)
        if not start <= instant < end or instant <= now or local.utcoffset() != instant.astimezone(zone).utcoffset():
            return None
        return instant
    except (OverflowError, ValueError):
        return None


def register(
    plan: DayPlanRow, *, value: object, offered: Offer | None, now: datetime, start: datetime,
    items: dict[int, ScheduleSegmentRow], proofs: dict,
) -> bool:
    """Bind a model selection only after its original item actually has a persisted identity."""
    from ling.domains.agenda.timeline import plan_detail

    if offered is None or not isinstance(value, dict) or plan.state != "ready":
        return False
    try:
        note = plan_detail(value.get("note"))
    except ValueError:
        return False
    if not note:
        return False
    if set(value) == {"at", "note"}:
        instant = local_instant(
            value["at"], ZoneInfo(plan.timezone), max(start, plan.window_start_at), plan.window_end_at, now,
        )
        if instant is None:
            return False
        condition = {"at": instant.isoformat()}
    elif offered.food and set(value) == {"after_eat", "note"}:
        number = value["after_eat"]
        if type(number) is not int or number <= 0 or not (row := items.get(number)):
            return False
        if (row.kind != "meal" or row.parent_id or row.plan_id != plan.id or row.actor_id != plan.actor_id
                or row.status != "current" or row.anchor_kind or row.start_at <= now or row.end_at > plan.window_end_at):
            return False
        condition = {"segment": row.id, "meal": _meal(row)}
    else:
        return False
    replace_request(plan, {
        **proofs, **condition, "request_id": new_id("revisit"), "note": note,
        "until": plan.window_end_at.astimezone(UTC).isoformat(), "timing": _timing(plan),
    }, now)
    return True


@dataclass(frozen=True)
class Question:
    request_id: str
    note: str
    at: datetime | None
    segment: str | None
    due: bool
    receipt: tuple[str, str, datetime, str] | None
    proof: str
    refs: tuple[str, ...]
    memory: tuple[str, ...]

    def material(self, zone: ZoneInfo) -> dict[str, Any]:
        """A title, an action proposal and a self-report cannot establish an intake."""
        data: dict[str, Any] = {"note": self.note, "due": self.due}
        if self.at:
            data["at"] = self.at.astimezone(zone).isoformat()
        elif self.receipt:
            _, _, moment, outcome = self.receipt
            data["evidence"] = "有过部分模拟进食" if outcome == "partial" else "有过模拟进食"
            data["observed_at"] = moment.astimezone(zone).isoformat()
        else:
            data["waiting_for"] = "对应的模拟进食记录，尚未证实"
        return data


def follow_move(
    plan: DayPlanRow, old: ScheduleSegmentRow, now: datetime, *, successor: str | None = None,
) -> None:
    """Only the transaction that rigidly moved this exact item can transfer its identity."""
    value = pending(plan)
    if not value or value.get("segment") != old.id:
        return
    if successor and value.get("meal") == _meal(old):
        replace_request(plan, {**value, "segment": successor}, now)
    else:
        replace_request(plan, None, now)


async def read(
    db: AsyncSession, plan: DayPlanRow, *, actor_id: str, now: datetime, offered: Offer | None,
    timezone: str,
) -> Question | None:
    from ling.domains.agenda.timeline import plan_detail

    value = pending(plan)
    if (
        not value or offered is None or plan.state != "ready" or plan.actor_id != actor_id
        or plan.calendar_refresh_required or timezone != plan.timezone or now >= plan.window_end_at
        or value.get("timing") != _timing(plan)
        or value.get("until") != plan.window_end_at.astimezone(UTC).isoformat()
        or not isinstance(key := value.get("request_id"), str) or not key
        or ("at" in value) == ("segment" in value)
    ):
        return None
    try:
        note = plan_detail(value.get("note"))
    except ValueError:
        return None
    if not note or not await valid_sources(db, plan, value, now):
        return None
    routine = await db.scalar(select(ActorRoutineRow.revision).where(ActorRoutineRow.actor_id == actor_id))
    if plan.routine_revision != (routine or 0):
        return None
    at, segment_id, receipt = None, None, None
    if "at" in value:
        try:
            at = datetime.fromisoformat(value["at"])
        except (ValueError, TypeError):
            return None
        if at.tzinfo is None or not plan.window_start_at <= at < plan.window_end_at:
            return None
        due = now >= at
    else:
        segment_id = value["segment"]
        if not offered.food or not isinstance(segment_id, str):
            return None
        segment = await db.get(ScheduleSegmentRow, segment_id, populate_existing=True)
        if (
            not segment or segment.actor_id != actor_id or segment.plan_id != plan.id
            or segment.kind != "meal" or segment.status != "current" or segment.parent_id
            or _meal(segment) != value.get("meal")
            or await stale_schedule_observations(db, actor_id=actor_id, now=now, rows=[segment])
        ):
            return None
        activities = list((await db.scalars(select(ActivityRow).where(
            ActivityRow.actor_id == actor_id, ActivityRow.origin == "simulated",
            ActivityRow.schedule_segment_id == segment.id,
        ).execution_options(populate_existing=True))).all())
        rows = [row for row in activities if await schedule_current(db, row, now=now)]
        actions = await verified_actions(
            db, rows, actor_id=actor_id, persona_id=value["persona"], visible={segment.id: segment},
            now=now, window_start=segment.start_at, window_end=segment.end_at,
        )
        event = next((action for action in actions if action.kind == "eat"), None)
        if event:
            receipt = (event.event_id, event.activity_id, event.occurred_at, event.outcome)
        elif actions or any(schedule_choice(row) for row in activities) or now >= segment.end_at:
            # One opportunity. Drinking or skipping cannot lead to a second invitation.
            return None
        due = receipt is not None
    return Question(
        key, note, at, segment_id, due, receipt, _stamp(value), tuple(value["refs"]), tuple(value["memory"]),
    )


async def meal_activities(db: AsyncSession, plan: DayPlanRow) -> frozenset[str]:
    """Never match the next breakfast by time, title or another actor's activity."""
    value = pending(plan)
    if not value or not isinstance(segment_id := value.get("segment"), str):
        return frozenset()
    row = await db.get(ScheduleSegmentRow, segment_id, populate_existing=True)
    if (not row or row.plan_id != plan.id or row.actor_id != plan.actor_id or row.kind != "meal"
            or row.status != "current" or row.parent_id or _meal(row) != value.get("meal")):
        return frozenset()
    return frozenset(await db.scalars(select(ActivityRow.id).where(
        ActivityRow.actor_id == plan.actor_id, ActivityRow.origin == "simulated",
        ActivityRow.schedule_segment_id == row.id,
    )))


def merged_activities(plan: DayPlanRow) -> frozenset[str]:
    keys = (plan.outline or {}).get("merged_activities")
    return frozenset(k for k in keys if isinstance(k, str)) if isinstance(keys, list) else frozenset()


async def retire_expired(db: AsyncSession, actor: str, now: datetime) -> None:
    """Never run yesterday's question, even if the worker was stopped at midnight."""
    await db.execute(update(DayPlanRow).where(
        DayPlanRow.actor_id == actor, DayPlanRow.window_end_at <= now,
        DayPlanRow.outline.has_any(array(["revisit", "merged_activities"])),
    ).values(outline=DayPlanRow.outline.delete_path(["revisit"]).delete_path(["merged_activities"]))
    .execution_options(synchronize_session=False))


async def retire_invalid(db: AsyncSession, plan: DayPlanRow, now: datetime) -> bool:
    """Don't let a read of a cancelled meal erase a replacement submitted concurrently."""
    values = dict(plan.outline or {})
    values.pop("revisit", None)
    # A drink can close the question while its activity is still running. Keep just
    # the matching identities until midnight so its completion won't wake it again.
    if ids := await meal_activities(db, plan):
        values["merged_activities"] = sorted(merged_activities(plan) | ids)
    result = await db.execute(update(DayPlanRow).where(
        DayPlanRow.id == plan.id, DayPlanRow.revision == plan.revision, DayPlanRow.outline == plan.outline,
    ).values(outline=values or None, updated_at=now).execution_options(synchronize_session=False))
    if not getattr(result, "rowcount", 0):
        return False
    await db.commit()
    await db.refresh(plan)
    return True
