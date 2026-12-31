"""看一眼手机的状态机。

## 它解决什么

没有这个，她只能两种状态：秒回，或者装死。真人有第三种——**在忙别的**。
她会隔一阵子拿起手机扫一眼，看有没有人找她，然后放下继续做手头的事。

## 三条规则

1. **下次看手机从"这次看完"开始算**，不是从"开始看"算。
   否则一次看得久了，下次就会提前到来。
2. **正在看的时候不排下一次**（`next_look_at` 为空）。界面显示「等她收起」，
   而不是一个会跳的数字。
3. **间隔不是固定的**：在忙就拉长，在睡就不排（醒来再说），刚聊完就缩短。
   真实的间隔由调用方（日程/调度）决定并传进来，这里只负责状态流转。
   这个模块**不读配置**——它只记账，怎么算间隔是外面的事。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.fallback import (
    DependencyState,
    DependencyValue,
    ResolvedInput,
    is_usable,
    log_fallback,
    resolve_input,
    state_from_timeline,
)
from ling.domains.phone.devices import inherit_attention
from ling.infra.models import utcnow

DEFAULT_IDLE_MINUTES = 10
"""日程空档时，两次普通通知查看机会之间的参考间隔。"""

IDLE = "idle"
WATCHING = "watching"
# 正在做的活动类别 → 多久看一次手机。日程给不出"现在在做什么"时用
# `DEFAULT_IDLE_MINUTES`；给了就按这条映射调整（"在忙就拉长"）。
ACTIVITY_INTERVAL_MINUTES: dict[str, int] = {
    "work": 45,
    "focus": 45,
    "study": 45,
    "meal": 30,
    "leisure": 15,
    "errand": 20,
    "chat": 5,
    "reading": 45,
    "exercise": 45,
    "walk": 20,
    "chore": 20,
    "social": 5,
    "hobby": 15,
    "rest": 15,
    "commute": 20,
    "free": DEFAULT_IDLE_MINUTES,
    "commitment": 45,
}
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


@dataclass(frozen=True)
class PhoneInterval:
    """一次"下次多久看手机"的结论：分钟数 + 它从哪来。

    ``minutes == 0`` 的语义是**不排下一次**（睡着），与 `stop_watching`
    里 ``next_in_minutes=0`` 一致。
    """

    minutes: int
    resolved: ResolvedInput[int]
    ends_at: datetime | None = None

    def minutes_from(self, now: datetime) -> float:
        """基于日程的间隔只在该时段有效。跨过边界后让调度重新核实占用。"""
        if self.ends_at is None:
            return self.minutes
        remaining = (self.ends_at - now) / timedelta(minutes=1)
        return min(self.minutes, max(remaining, 0))

    @property
    def used_default(self) -> bool:
        return self.resolved.used_default

    def notice(self) -> dict[str, object]:
        return self.resolved.notice()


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
            next_look_at=row.next_look_at,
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

    async def reserve_opportunity(self, *, now: datetime, minutes: float) -> bool:
        """多个 worker 可领取不同群。只允许一个为同一角色发起选择。"""
        from sqlalchemy.dialects.postgresql import insert

        from ling.infra.models import PhoneStateRow

        await self._session.execute(insert(PhoneStateRow).values(
            actor_id=self._actor_id, state=IDLE,
        ).on_conflict_do_nothing(index_elements=[PhoneStateRow.actor_id]))
        row = await self._session.get(
            PhoneStateRow, self._actor_id, with_for_update=True, populate_existing=True,
        )
        if row is None or row.state != IDLE:
            return False
        if minutes <= 0:
            row.next_look_at = None
            return False
        if row.next_look_at and row.next_look_at > now:
            return False
        row.next_look_at = now + timedelta(minutes=minutes)
        await self._session.flush()
        return True

    async def observe_qq_view(
        self, *, message_count: int, now: datetime | None = None, next_in_minutes: float | None = None,
    ) -> None:
        """An explicit successful QQ viewport action; not a physical unlock, reply or read receipt."""
        from sqlalchemy.dialects.postgresql import insert

        from ling.infra.models import PhoneStateRow

        if message_count < 1:
            return
        at = now or utcnow()
        values: dict[str, object] = {
            "last_looked_at": at, "last_result": f"查看了 {message_count} 条 QQ 消息",
        }
        if next_in_minutes is not None:
            values["next_look_at"] = (
                at + timedelta(minutes=next_in_minutes) if next_in_minutes > 0 else None
            )
        stmt = insert(PhoneStateRow).values(actor_id=self._actor_id, **values)
        await self._session.scalar(stmt.on_conflict_do_update(
            # ON CONFLICT does not invoke the column's onupdate. Even an
            # observation without a new schedule supersedes a pending choice.
            index_elements=[PhoneStateRow.actor_id], set_={**values, "updated_at": utcnow()},
            where=(PhoneStateRow.state == IDLE)
            & (PhoneStateRow.last_looked_at.is_(None) | (PhoneStateRow.last_looked_at <= at)),
        ).returning(PhoneStateRow), execution_options={"populate_existing": True})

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
        """收起手机。**下次时间从这一刻开始算**，不是从开始看那一刻。

        这条是用户明说的：「刷新下次看手机时间，从本次看手机结束之后开始重新计时」。
        从开始算的话，一次看得久了下次就会提前到来，人会觉得不对劲。
        """
        moment = now or utcnow()
        row = await self._row(create=True)
        row.state = IDLE
        row.watching_app = None
        row.watching_ref = None
        row.watching_since = None
        row.last_looked_at = moment
        if result is not None:
            row.last_result = result[:64]
        minutes = DEFAULT_IDLE_MINUTES if next_in_minutes is None else next_in_minutes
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
            row.next_look_at = (
                moment + timedelta(minutes=minutes) if minutes > 0 else None
            )
            await self._session.flush()
        return self._view(row)

    # ------------------------------------------------------------ 上游回退
    #
    # 「多久看一次手机」本来该看日程（在忙拉长、睡着不排），但日程是**上游**：
    # 它可能还没生成（21:00 才到期）、生成失败、或者干脆读不到。这三种情况下
    # 用本领域自己的 `DEFAULT_IDLE_MINUTES` 跑这一次，并说清楚"这是默认值"。
    #
    # **不缓存上游结果**：上游恢复后下一次调用直接读新的；也不把默认值写进
    # 任何事实表——这里只算一个分钟数，`_apply_interval` 之外不碰数据库。

    def interval_from_schedule(
        self, dependency: DependencyValue[ScheduleNow]
    ) -> PhoneInterval:
        """按日程决定"下次多久看"；日程不可用就用自己的默认值。

        纯函数：不读库、不写库、不记日志（日志由 `schedule_next_from_upstream`
        在真正应用时记一次，避免同一个决定记两遍）。
        """
        minutes = None
        reason = _default_reason(dependency.state)
        if is_usable(dependency.state, allow_degraded=True) and dependency.value is not None:
            minutes = ACTIVITY_INTERVAL_MINUTES.get(dependency.value.kind)
            if dependency.value.kind == "sleep":
                reason = "计划就寝，尚无正在睡眠的记录"
            elif minutes is None:
                reason = "当前安排未设查看间隔"
        resolved: ResolvedInput[int] = resolve_input(
            DependencyValue(
                state=dependency.state, upstream=dependency.upstream,
                value=minutes, reason=dependency.reason,
            ),
            default=DEFAULT_IDLE_MINUTES, default_reason=reason, allow_degraded=True,
        )
        return PhoneInterval(
            minutes=resolved.value, resolved=resolved,
            ends_at=dependency.value.ends_at if dependency.value and not resolved.used_default else None,
        )

    @staticmethod
    def interval_from_attention(kind: str, *, resting: bool = False) -> PhoneInterval:
        """此刻确有休息占用时等结束，其余前台活动沿用同类节奏。"""
        minutes = 0 if resting else ACTIVITY_INTERVAL_MINUTES.get(kind, DEFAULT_IDLE_MINUTES)
        resolved = resolve_input(
            DependencyValue(state=DependencyState.ready, value=minutes, upstream="presence"),
            default=DEFAULT_IDLE_MINUTES, default_reason="暂无生效中的活动",
        )
        return PhoneInterval(minutes=minutes, resolved=resolved)

    async def schedule_next_from_upstream(
        self,
        dependency: DependencyValue[ScheduleNow],
        *,
        now: datetime | None = None,
    ) -> tuple[PhoneView, PhoneInterval]:
        """读上游算出的节奏 → 应用到"下次什么时候看"，并记录是否回退。

        回退时记一条**人话**行为日志（`upstream_fallback`，INFO 级）：
        上游为空是正常状态，不该打成告警。
        """
        interval = self.interval_from_schedule(dependency)
        log_fallback(interval.resolved, consumer="phone.next_look")
        moment = now or utcnow()
        view = await self.schedule_next(minutes=interval.minutes_from(moment), now=moment)
        return view, interval


__all__ = [
    "ACTIVITY_INTERVAL_MINUTES",
    "DEFAULT_IDLE_MINUTES",
    "IDLE",
    "UPSTREAM_SCHEDULE",
    "WATCHING",
    "PhoneInterval",
    "PhoneService",
    "PhoneView",
    "ScheduleNow",
    "schedule_dependency",
    "schedule_at",
]
