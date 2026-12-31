"""设备共用的查看记录。日程提供情境，只有明确选择复看才记录下次时间。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.device_attention import inherit_attention
from ling.domains.fallback import (
    DependencyState,
    DependencyValue,
    ResolvedInput,
    resolve_input,
    state_from_timeline,
)
from ling.infra.models import utcnow

IDLE = "idle"
WATCHING = "watching"
UPSTREAM_SCHEDULE = "schedule"


@dataclass(frozen=True)
class ScheduleNow:
    """最具体的有效步骤。标题、内部来源和主观安排不能带入对外回复。"""

    kind: str
    title: str
    ends_at: datetime | None
    attention: dict[str, object] | None = None
    step_id: str | None = None


def schedule_dependency(
    view: object, *, now: datetime, upstream: str = UPSTREAM_SCHEDULE
) -> DependencyValue[ScheduleNow]:
    """把 `ActorDayView`（`api.routes.life_timeline.load_actor_day` 的返回值）
    折成回退契约要的 `DependencyValue`。

    为什么在这里而不是在 API 里：判定"什么算可用"必须只有一份
    （`domains/fallback.py`），否则每个调用点都会各自解释一遍 `TimelineState`。
    """
    return schedule_at(
        getattr(view, "state", None), getattr(view, "segments", ()) or (), now=now, upstream=upstream,
    )


def schedule_at(
    plan_state: object, segments: Iterable[object], *, now: datetime, upstream: str = UPSTREAM_SCHEDULE,
) -> DependencyValue[ScheduleNow]:
    """只取有效时间内最具体的计划。休息锚点优先，结束时刻不含在内。"""
    state = state_from_timeline(plan_state)
    if state not in {DependencyState.ready, DependencyState.degraded}:
        # 空/待生成/失败/读不到：**不拿段凑**——那些段可能属于别的计划日。
        return DependencyValue(state=state, upstream=upstream)
    current = None
    best = (-1, -1, -1)
    active: dict[str, object] = {}
    for seg in segments:
        if getattr(seg, "status", "current") != "current":
            continue
        start = getattr(seg, "start_at", None)
        end = getattr(seg, "end_at", None)
        if start is None or end is None:
            continue
        if start <= now < end:
            if key := getattr(seg, "id", None):
                active[key] = seg
            rank = (
                int(getattr(seg, "kind", "") == "sleep"),
                int(getattr(seg, "is_leaf", False)),
                {"minute": 2, "hour": 1}.get(getattr(seg, "layer", ""), 0),
            )
            if rank > best:
                current, best = seg, rank
    if current is None:
        # 计划是 ready 的，但此刻没有段覆盖——这是"没安排"，不是读不到。
        return DependencyValue(state=state, upstream=upstream)
    lineage = [current]
    while parent := active.get(getattr(lineage[-1], "parent_id", None) or ""):
        if any(item is parent for item in lineage):
            break
        lineage.append(parent)
    return DependencyValue(
        state=state,
        upstream=upstream,
        value=ScheduleNow(
            kind=str(getattr(current, "kind", "") or ""),
            title=str(getattr(current, "title", "") or ""),
            ends_at=getattr(current, "end_at", None),
            attention=inherit_attention(*(getattr(seg, "attention", None) for seg in reversed(lineage))),
            step_id=getattr(current, "id", None),
        ),
    )


def _default_reason(state: DependencyState) -> str:
    return {
        DependencyState.empty: "今天还没有日程",
        DependencyState.pending: "今天的日程待生成",
        DependencyState.failed: "今天的日程生成失败",
        DependencyState.unavailable: "暂时读不到日程",
        DependencyState.degraded: "当前时段没有可参考的安排",
        DependencyState.unknown: "日程状态未知",
        DependencyState.ready: "当前时段没有安排",
    }[state]


def schedule_reference(dependency: DependencyValue[ScheduleNow]) -> ResolvedInput[ScheduleNow]:
    """计划未知时不推断在忙或空闲，更不安排一次虚构的查看。"""
    return resolve_input(
        dependency, default=ScheduleNow("", "", None), allow_degraded=True,
        default_reason=_default_reason(dependency.state),
    )


@dataclass(frozen=True)
class PhoneView:
    """她此刻跟手机的关系，给界面和调度读。"""

    state: str
    watching_app: str | None = None
    watching_since: datetime | None = None
    last_looked_at: datetime | None = None
    next_look_at: datetime | None = None
    last_result: str | None = None
    last_context: str | None = None
    last_device: str | None = None
    revisit_scene: str | None = None

    @property
    def is_watching(self) -> bool:
        return self.state == WATCHING


class PhoneService:
    def __init__(self, session: AsyncSession, *, actor_id: str = "actor_ling") -> None:
        self._session = session
        self._actor_id = actor_id

    async def _row(self, *, create: bool = False):  # noqa: ANN202
        from ling.infra.models import PhoneStateRow

        row = await self._session.get(PhoneStateRow, self._actor_id)
        if row is None and create:
            row = PhoneStateRow(actor_id=self._actor_id, state=IDLE)
            self._session.add(row)
            await self._session.flush()
        return row

    def _view(self, row) -> PhoneView:  # noqa: ANN001
        if row is None:
            return PhoneView(state=IDLE)
        return PhoneView(
            state=row.state or IDLE,
            watching_app=row.watching_app,
            watching_since=row.watching_since,
            last_looked_at=row.last_looked_at,
            next_look_at=row.next_look_at if row.opportunity else None,
            last_device=(row.opportunity or {}).get("last_device"),
            revisit_scene=(row.opportunity or {}).get("scene") if row.next_look_at else None,
            last_result=row.last_result,
            last_context=row.last_context,
        )

    async def current(self) -> PhoneView:
        return self._view(await self._row())

    async def due(self, *, now: datetime | None = None) -> bool:
        """到点该看了吗。

        `next_look_at` 为空表示**正在看**（或从没排过），两种情况都不触发。
        """
        view = await self.current()
        if view.is_watching or view.next_look_at is None:
            return False
        return view.next_look_at <= (now or utcnow())

    async def observe_qq_view(
        self, *, message_count: int, now: datetime | None = None, next_in_minutes: float | None = None,
    ) -> None:
        """An explicit successful QQ viewport action; not a physical unlock, reply or read receipt."""
        from sqlalchemy.dialects.postgresql import insert

        from ling.infra.models import PhoneStateRow

        if message_count < 1:
            return
        at = now or utcnow()
        from ling.infra.security import new_id

        await self._session.execute(insert(PhoneStateRow).values(
            actor_id=self._actor_id, state=IDLE,
        ).on_conflict_do_nothing())
        row = await self._session.get_one(
            PhoneStateRow, self._actor_id, with_for_update=True, populate_existing=True,
        )
        if row.state != IDLE or (row.last_looked_at and row.last_looked_at > at):
            return
        row.last_looked_at = at
        row.last_result = f"查看了 {message_count} 条 QQ 消息"
        if next_in_minutes is not None:
            row.next_look_at = at + timedelta(minutes=next_in_minutes) if next_in_minutes > 0 else None
            row.opportunity = {"manual": True}
        elif "opening" in (visit := row.opportunity or {}):
            # A direct reminder reopened a closed visit. Use the same key as
            # Reservation.release while committing this page's listen/leave choice.
            if visit.get("closed") and visit.get("claim"):
                row.opportunity = {**visit, "key": visit["claim"]}
        else:
            # A separately confirmed view supersedes a pending choice or a prior
            # decision to stop. Do not attribute an unspecified device to it.
            row.next_look_at = None
            row.opportunity = {"external": new_id("view"), "last_read": at.isoformat()}
        await self._session.flush()

    async def start_watching(
        self,
        *,
        app: str | None = None,
        ref: str | None = None,
        context: str | None = None,
        now: datetime | None = None,
    ) -> PhoneView:
        """拿起手机。**清空下次时间**——正在看的时候不排下一次。"""
        moment = now or utcnow()
        row = await self._row(create=True)
        row.state = WATCHING
        row.watching_app = app
        row.watching_ref = ref
        row.watching_since = moment
        row.next_look_at = None
        row.opportunity = {"manual": True}
        if context is not None:
            row.last_context = context[:128]
        await self._session.flush()
        return self._view(row)

    async def stop_watching(
        self,
        *,
        result: str | None = None,
        next_in_minutes: int | None = None,
        now: datetime | None = None,
    ) -> PhoneView:
        """收起手机。只有主动指定的复看时间才从本次查看结束起算。"""
        moment = now or utcnow()
        row = await self._row(create=True)
        row.state = IDLE
        row.watching_app = None
        row.watching_ref = None
        row.watching_since = None
        row.last_looked_at = moment
        if result is not None:
            row.last_result = result[:64]
        row.opportunity = {"manual": True, "last_device": "phone"}
        minutes = next_in_minutes or 0
        row.next_look_at = moment + timedelta(minutes=minutes) if minutes > 0 else None
        await self._session.flush()
        return self._view(row)

    async def schedule_next(
        self, *, minutes: float, now: datetime | None = None
    ) -> PhoneView:
        """只改"下次什么时候看"，不动状态。

        睡着时用：醒来之前不排，或者排到醒来的时刻。
        """
        row = await self._row(create=True)
        if row.state != WATCHING:
            moment = now or utcnow()
            row.opportunity = {"manual": True}
            row.next_look_at = (
                moment + timedelta(minutes=minutes) if minutes > 0 else None
            )
            await self._session.flush()
        return self._view(row)
