"""联系之前的共同事实。只给内部调度必要的占用、停点和版本，不携带活动正文。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.activity_sources import source_current
from ling.domains.attention.availability import FREE, Availability, read_availability
from ling.domains.evidence_kinds import schedule_outcome
from ling.domains.fallback import DependencyValue
from ling.domains.phone.service import PhoneInterval, PhoneService, ScheduleNow
from ling.domains.presence.availability import on_call
from ling.domains.presence.body import rest
from ling.domains.presence.service import PresenceService
from ling.infra.models import ActivityForeground, ActivityRow
from ling.kernel.calendar_lineage import CalendarLineage


@dataclass(frozen=True)
class AttentionNow:
    availability: Availability = FREE
    kind: str | None = None
    resting: bool = False
    waiting: bool | None = None
    stopping_place: bool | None = None
    # 仅复查本次选择，禁止将内部标识传给模型。
    version: tuple[object, ...] = ()
    scheduled_activity: bool = False

    def phone_interval(self, phone: PhoneService, schedule: DependencyValue[ScheduleNow]) -> PhoneInterval:
        # 日程场景由父段建立，手机按当前最具体的步骤安排。独立前台任务有自己的节奏。
        if self.kind and not (self.scheduled_activity and schedule.value):
            return phone.interval_from_attention(self.kind, resting=self.resting)
        return phone.interval_from_schedule(schedule)

    def for_choice(self) -> dict[str, object]:
        """模型只判断现在能否切换。对话和外发草稿仍按自身受众单独取材。"""
        if not self.kind:
            return {}
        return {"眼前": {"占用": self.kind, "等环境": self.waiting, "有停点": self.stopping_place}}


async def current_attention(session: AsyncSession, actor: str, now: datetime) -> AttentionNow:
    """先核对身体，再看实际切到的前台和生效场景。后台任务及计划都不独占注意力。"""
    body = await rest(session, actor, now)
    if body.occupied:
        return AttentionNow(
            Availability("asleep" if body.mode == "sleep" else "rest"), body.mode, resting=True,
            version=(body.generation, body.until),
        )
    if await on_call(session, actor, now):
        return AttentionNow(
            Availability("call", ordinary_kind="free"), "focus",
            version=(body.generation, "call"),
        )
    scene = await PresenceService(session, actor_id=actor).scene(now=now)
    pointer = await session.get(ActivityForeground, actor, populate_existing=True)
    if (
        pointer and pointer.target_ref.startswith("activity:") and pointer.observed_at <= now
        and (not scene.committed_at or scene.expired or scene.state == "unknown"
             or pointer.observed_at >= scene.committed_at or pointer.target_ref == f"activity:{scene.activity_id}")
    ):
        row = await session.get(ActivityRow, pointer.target_ref.removeprefix("activity:"), populate_existing=True)
        if (
            row and row.actor_id == actor and row.state == "running" and row.origin != "simulated"
            and row.ended_at is None and (row.started_at is None or row.started_at <= now)
            and await source_current(session, row, now=now)
        ):
            # 用前台指针选中活动，之后的同活动回执才可以更新「等待中」。
            clue = row.attention or {}
            waiting = clue.get("waiting_environment")
            free = waiting is True
            return AttentionNow(
                FREE if free else Availability("focus", ordinary_kind="free"),
                "free" if free else "focus",
                waiting=waiting, stopping_place=bool(clue.get("stopping_place")),
                version=(body.generation, row.id, pointer.receipt_ref, clue.get("receipt_ref")),
            )
    idle = AttentionNow(version=(body.generation,))
    if scene.expired or scene.state == "unknown" or (scene.committed_at and scene.committed_at > now):
        return idle
    if scene.state == "rest" and not scene.activity_id:
        # 旧作息场景的 TTL 可能长于实际休息。
        return idle
    if scene.activity_id:
        activity = await session.get(ActivityRow, scene.activity_id, populate_existing=True)
        if not activity or (
            activity.actor_id != actor or activity.state != "running" or activity.ended_at is not None
            or (activity.started_at is not None and activity.started_at > now)
            or schedule_outcome(activity) not in {None, "simulating"}
            or not await source_current(session, activity, now=now)
        ):
            return idle
    busy = read_availability(
        scene_state=scene.state, scene_activity_id=scene.activity_id,
    )
    if busy.busy and await CalendarLineage(session, actor).scene(scene):
        busy = Availability(busy.kind, ordinary_kind="free")
    elif busy.busy and scene.is_schedule_simulation:
        # Keep the internal cadence. The ticket may mention being busy, never
        # infer a specific action from an attention category.
        busy = Availability(busy.kind, ordinary_kind="focus")
    return AttentionNow(
        busy, scene.state, version=(body.generation, scene.activity_id, scene.committed_at),
        scheduled_activity=scene.is_schedule_simulation,
    )
