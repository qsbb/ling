"""Agenda 域：角色的软作息、自己的小事，以及计划与事实的对账。

**唯一写入方**。三条硬规则：

1. **作息是软的。** 它给出"活动可以发生的宽窗口"，不是"到点必须执行"。
   用户来聊天可以打断，被打断的活动能恢复。
2. **计划不是事实。** ``AgendaPlanRow`` 永远不能被写成"已完成"——
   完成必须来自 ``ActivityRow`` 且有完成证据。
   把计划当经历说出去，就是在编造人生。
3. **tentative 不能说成"约好"。** 只有 ``confirmed`` 才能用确定语气。

作息与 ``CommitmentRow`` 严格分开：后者是对用户的硬承诺。
混在一起会让"没按作息起床"和"答应了用户却没做到"变成同一类失信，
而这两件事对用户的意义完全不同。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import ActorRoutineRow, AgendaPlanRow, utcnow
from ling.infra.security import new_id
from ling.ports.config import LifePolicy

if TYPE_CHECKING:
    # 只为注解：service 与 timeline 运行时互相引用，真导入都写在函数体内。
    from ling.domains.agenda.timeline import Anchor

PLAN_STATES = ("planned", "active", "done", "cancelled", "skipped")
COMMITMENT_LEVELS = ("tentative", "confirmed")
# 一次最多保留几件"可选小事"。多了会让角色像在念行程表，
# 也违反"不要每分钟生成一份完美日记"的原则。
MAX_LIVE_PLANS = 4

DEFAULT_WAKE_MINUTE = 8 * 60
DEFAULT_REST_MINUTE = 23 * 60


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # 时区非法时退回 UTC 而不是服务器本地时区——
        # 服务器本地时区会让"我的早上"变成机房所在时区的早上。
        return ZoneInfo("UTC")


def resolve_timezone(name: str | None) -> ZoneInfo:
    """把配置里的 IANA 时区解析成 ``ZoneInfo``；未配置或非法时退回 UTC。

    只用**配置的**时区，不猜服务器本地时区：部署机器的时区与用户无关，
    按它算"今天"会让同一份数据在不同机器上落到不同日期。
    """
    return _tz(name or "UTC")


def local_today(
    timezone: str | None, *, now: datetime | None = None
) -> date:
    """给定时区里的"今天"。

    "今天"是人的本地日历概念，必须由用户在配置里声明的时区决定；
    用 UTC 会让东八区 00:00-08:00 的"今天"退回前一天。
    """
    moment = now or utcnow()
    return moment.astimezone(resolve_timezone(timezone)).date()


def local_day_bounds(day: date, timezone: str | None) -> tuple[datetime, datetime]:
    """本地日 ``[00:00, 次日 00:00)`` 对应的 UTC 半开区间。

    用本地墙钟的 00:00 重新组合两端的边界，而不是 ``start + 24h``：
    DST 当天只有 23 小时或 25 小时，加固定 24 小时会把边界挪到 01:00 / 23:00，
    于是当天的最后/最初一小时会被算进错误的一天。

    区间是**左闭右开**：当天 00:00:00 属于今天，次日 00:00:00 属于明天。
    ``start_at`` 恰好落在边界上的计划只会出现一次。
    """
    tz = resolve_timezone(timezone)
    start = datetime.combine(day, time.min, tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return start.astimezone(UTC), end.astimezone(UTC)


@dataclass(frozen=True)
class RoutineView:
    timezone: str
    wake_minute: int
    rest_minute: int
    source: str

    def is_awake(self, now: datetime) -> bool:
        """按角色自己的时区判断此刻是否在"醒着"的窗口内。

        支持跨午夜：``wake_minute > rest_minute`` 表示例如
        02:00 睡、10:00 起。
        """
        local = now.astimezone(_tz(self.timezone))
        minute = local.hour * 60 + local.minute
        if self.wake_minute == self.rest_minute:
            return True  # 未配置有效窗口时默认醒着，不要凭空造出"在睡觉"
        if self.wake_minute < self.rest_minute:
            return self.wake_minute <= minute < self.rest_minute
        # 跨午夜：醒着的时间是 [wake, 24) ∪ [0, rest)
        return minute >= self.wake_minute or minute < self.rest_minute

    def describe(self) -> str:
        wake = f"{self.wake_minute // 60:02d}:{self.wake_minute % 60:02d}"
        rest = f"{self.rest_minute // 60:02d}:{self.rest_minute % 60:02d}"
        return f"你的作息大致是 {wake} 起、{rest} 睡"


@dataclass(frozen=True)
class PlanView:
    plan_id: str
    kind: str
    title: str
    start_at: datetime
    end_at: datetime
    commitment_level: str
    state: str

    def describe(self) -> str:
        """只描述"打算"，绝不说成已发生。

        tentative 与 confirmed 用词不同——用户会据此判断能不能当约定依赖。
        """
        if self.state == "active":
            # 正在进行：直接说在做什么，不用时间前缀
            return f"正在{self.title}"
        when = self.start_at.astimezone(_tz("Asia/Shanghai")).strftime("%H:%M")
        if self.commitment_level == "confirmed":
            return f"约好 {when} {self.title}"
        return f"可能 {when} 想{self.title}"


class AgendaService:
    """作息与计划的唯一写入方。"""

    def __init__(
        self, session: AsyncSession, *, actor_id: str, policy: LifePolicy | None = None
    ) -> None:
        self._session = session
        self._actor_id = actor_id
        self._policy = policy or LifePolicy()

    async def planned_night(
        self, wake_day: date, timezone: str, revision: int,
    ) -> tuple[datetime, datetime] | tuple[()] | None:
        """A pair is a chosen window, an empty tuple leaves it open, None inherits the routine."""
        from ling.domains.agenda.nights import interval, valid
        from ling.domains.agenda.timeline import load_day_plan

        plan = await load_day_plan(
            self._session, actor_id=self._actor_id, plan_day=wake_day - timedelta(days=1),
        )
        choice = valid(plan, timezone, revision)
        return (interval(choice) or ()) if choice else None

    # ------------------------------------------------------ 行为模型预算账本

    async def reserve_model_call(
        self,
        *,
        kind: str,
        plan_day: date,
        idempotency_key: str,
        now: datetime,
        lease_owner: str,
        max_calls: int | None,
        daily_token_budget: int,
        reserved_input_tokens: int,
        reserved_output_tokens: int,
        lease_seconds: float,
        window_id: str = "",
    ) -> str | None:
        """在共享的 `behavior_model_calls` 账本里预留一次模型调用。

        保留日程服务的既有入口。共享账本按用途分开统计，调用方指定计日、
        次数、token 额度和租期。max_calls=None 时只按 token 额度检查。
        获得预留时返回 call_id，额度不足或并发未获预留时返回 None。
        """
        from ling.domains.agenda.timeline import reserve_behavior_call

        reserved = await reserve_behavior_call(
            self._session,
            actor_id=self._actor_id,
            plan_day=plan_day,
            idempotency_key=idempotency_key,
            now=now,
            lease_owner=lease_owner,
            kind=kind,
            max_calls=max_calls,
            daily_token_budget=daily_token_budget,
            reserved_input_tokens=reserved_input_tokens,
            reserved_output_tokens=reserved_output_tokens,
            lease_seconds=lease_seconds,
            window_id=window_id,
        )
        if reserved is None:
            return None
        return str(getattr(reserved, "call_id", "") or "") or None

    async def finish_model_call(
        self,
        *,
        call_id: str,
        state: str,
        actual_tokens: int | None = None,
        error_code: str | None = None,
    ) -> None:
        """结清一次预留（`committed` / `failed`）。失败同样占额，不退款。"""
        from ling.domains.agenda.timeline import finish_behavior_call

        await finish_behavior_call(
            self._session,
            call_id=call_id,
            state=state,
            actual_tokens=actual_tokens,
            error_code=error_code,
        )

    # ---------------------------------------------------------- 作息

    async def routine(self) -> RoutineView:
        row = await self._session.get(ActorRoutineRow, self._actor_id)
        if row is None:
            return RoutineView(
                timezone="Asia/Shanghai",
                wake_minute=DEFAULT_WAKE_MINUTE,
                rest_minute=DEFAULT_REST_MINUTE,
                source="default",
            )
        return RoutineView(
            timezone=str(row.timezone),
            wake_minute=int(row.wake_minute),
            rest_minute=int(row.rest_minute),
            source=str(row.source),
        )

    async def set_routine(
        self,
        *,
        timezone: str = "Asia/Shanghai",
        wake_minute: int = DEFAULT_WAKE_MINUTE,
        rest_minute: int = DEFAULT_REST_MINUTE,
        source: str = "configured",
    ) -> RoutineView:
        if not (0 <= wake_minute < 1440 and 0 <= rest_minute < 1440):
            raise ValueError("wake_minute/rest_minute 必须在 0..1439")
        row = await self._session.get(ActorRoutineRow, self._actor_id)
        if row is None:
            row = ActorRoutineRow(actor_id=self._actor_id)
            self._session.add(row)
        row.timezone = timezone
        row.wake_minute = wake_minute
        row.rest_minute = rest_minute
        row.source = source
        row.revision = int(row.revision or 0) + 1
        await self._session.flush()
        return await self.routine()

    # ---------------------------------------------------------- 计划

    async def propose_plan(
        self,
        *,
        kind: str,
        title: str,
        start_at: datetime,
        end_at: datetime,
        commitment_level: str = "tentative",
        place_id: str | None = None,
        source_event_ids: list[str] | None = None,
    ) -> PlanView | None:
        """新增一件小事。超过策略里的 ``max_live_plans`` 时返回 None（不排行程表）。"""
        if commitment_level not in COMMITMENT_LEVELS:
            raise ValueError(f"未知承诺等级: {commitment_level}")
        if end_at <= start_at:
            raise ValueError("end_at 必须晚于 start_at")
        live = await self._live_plans()
        if len(live) >= self._policy.max_live_plans:
            return None
        routine = await self.routine()
        row = AgendaPlanRow(
            id=new_id("plan"),
            actor_id=self._actor_id,
            kind=kind,
            title=title.strip()[:120],
            start_at=start_at,
            end_at=end_at,
            timezone=routine.timezone,
            commitment_level=commitment_level,
            state="planned",
            place_id=place_id,
            source_event_ids=list(source_event_ids or []),
        )
        self._session.add(row)
        await self._session.flush()
        return self._view(row)

    async def _live_plans(self) -> list[AgendaPlanRow]:
        rows = await self._session.execute(
            select(AgendaPlanRow)
            .where(
                AgendaPlanRow.actor_id == self._actor_id,
                # planned 与 active 都算"手头的事"。
                # 只查 planned 会让计划一被推进就从上下文里消失——
                # 表现为角色明明在做这件事，却说"我没在读什么"。
                AgendaPlanRow.state.in_(["planned", "active"]),
            )
            .order_by(AgendaPlanRow.start_at)
        )
        return list(rows.scalars())

    async def due_plans(
        self, *, now: datetime | None = None, for_update: bool = False,
    ) -> list[PlanView]:
        """旧模拟活动可用的计划。主人日历的固定约定不等于选择出席。"""
        now = now or utcnow()
        query = select(AgendaPlanRow).where(
            AgendaPlanRow.actor_id == self._actor_id,
            AgendaPlanRow.state.in_(("planned", "active")),
            AgendaPlanRow.calendar_title.is_(None),
            AgendaPlanRow.start_at <= now,
            AgendaPlanRow.end_at > now,
        ).order_by(AgendaPlanRow.start_at, AgendaPlanRow.id)
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return [self._view(r) for r in await self._session.scalars(query)]

    async def settle_legacy_window(self, plan_id: str, *, now: datetime) -> bool:
        """活动需退出时返回 True。取消和已有的完成证据优先于时钟。"""
        row = await self._session.get(
            AgendaPlanRow, plan_id, with_for_update=True, populate_existing=True,
        )
        if (
            row is None or row.actor_id != self._actor_id or row.calendar_title is not None
            or row.state not in {"planned", "active"}
        ):
            return True
        if _aware(row.end_at) <= now:
            await self.set_state(plan_id, "skipped", reason="schedule_window")
            return True
        return _aware(row.start_at) > now

    async def upcoming(
        self,
        *,
        limit: int | None = None,
        on_date: date | None = None,
        timezone: str | None = None,
    ) -> list[PlanView]:
        """还没结束的待办计划（``planned`` / ``active``）。

        不带 ``on_date`` 时是"接下来最多 N 件"，供 worker / 自我视图这类
        **不限日期**的内部调用使用——语义没变，仍然不加时间窗。

        带 ``on_date`` 时只保留 ``start_at`` 落在该**本地日**里的计划，
        用于"今天的安排"这类按日历切片的地方。本地日由 ``timezone`` 决定
        （未传时退回角色作息时区）。区间左闭右开，见 ``local_day_bounds``。

        **按 ``start_at`` 归日**：23:30 开始、次日 00:30 结束的计划属于开始那天；
        昨天 23:30 开始、今天 00:30 结束的计划**不属于今天**（它昨天已经出现过）。
        这样"今天"和前端按 ``start_at`` 判定的"不是今天"用同一套语义。
        """
        # Owner-managed appointments only go through calendar/audience projections;
        # legacy subject-unscoped upcoming readers must not get their time slots.
        rows = [row for row in await self._live_plans() if row.calendar_title is None]
        if on_date is not None:
            tz_name = timezone or (await self.routine()).timezone
            start, end = local_day_bounds(on_date, tz_name)
            rows = [r for r in rows if start <= _aware(r.start_at) < end]
        cap = self._policy.max_live_plans if limit is None else limit
        return [self._view(r) for r in rows[:cap]]

    async def set_state(self, plan_id: str, state: str, *, reason: str = "") -> None:
        """推进计划状态。

        **不接受把计划直接标成 done**：完成必须由 Activity 携带证据来推进，
        否则会出现"计划写完了就等于做过了"的假经历。
        调用方要标记完成，应当走 ``ActivityService.transition``。
        """
        if state not in PLAN_STATES:
            raise ValueError(f"未知计划状态: {state}")
        if state == "done":
            raise ValueError(
                "计划不能直接被标为 done；完成必须来自 Activity 的完成证据"
            )
        row = await self._session.get(AgendaPlanRow, plan_id)
        if row is None or row.actor_id != self._actor_id:
            return
        row.state = state
        row.revision = int(row.revision or 0) + 1
        _ = reason
        await self._session.flush()

    async def cancel(self, plan_id: str) -> None:
        await self.set_state(plan_id, "cancelled")

    async def on_activity_completed(self, plan_id: str) -> None:
        """由 Activity 侧在**有完成证据**时调用，把计划标为 done。

        单独开一个入口，与 ``set_state`` 分开：
        这样代码里一眼能看出"谁能把计划标成完成"。
        """
        row = await self._session.get(AgendaPlanRow, plan_id)
        if row is None or row.actor_id != self._actor_id:
            return
        row.state = "done"
        row.revision = int(row.revision or 0) + 1
        await self._session.flush()

    # ---------------------------------------------------------- 日计划（时间轴）

    async def ensure_day_plan(
        self,
        *,
        router: object | None = None,
        config_reader: object | None = None,
        plan_day: date | None = None,
        now: datetime | None = None,
        timezone: str | None = None,
        lease_owner: str | None = None,
    ):  # noqa: ANN201 - 返回 timeline.OutlineOutcome（延迟导入避免循环）
        """确保某个**计划日**有一版大纲（阶段 1 的唯一写入入口）。

        实现全在 ``agenda/timeline.py``：这里只转发，理由与 ``propose_plan``
        相同——日程的写入必须只有一个门，``AgendaService`` 是那个门。
        没有 worker 定时接线之前，测试与未来的 worker 都直接调它。
        """
        from ling.domains.agenda.timeline import ensure_day_plan

        return await ensure_day_plan(
            self._session,
            actor_id=self._actor_id,
            router=router,
            config_reader=config_reader,
            plan_day=plan_day,
            now=now,
            timezone=timezone,
            lease_owner=lease_owner,
        )

    async def outline_work(
        self,
        plan_day: date,
        phase: str,
        *,
        router: object | None = None,
        config_reader: object | None = None,
        now: datetime | None = None,
        timezone: str | None = None,
        lease_owner: str | None = None,
    ):  # noqa: ANN201 - 返回 timeline.OutlineOutcome（延迟导入避免循环）
        """按**目标日 + 相位**跑一次大纲作业（调度入口）。

        转发而不是另写一遍：相位（``due`` / ``catchup`` / ``late``）决定
        "能不能调模型、从哪儿开始排"，这个判断只能有一份实现，否则调度与
        测试会各说各话（``late`` 零模型是最容易被抄错的一条）。
        """
        from ling.domains.agenda.timeline import outline_work

        return await outline_work(
            self._session,
            plan_day,
            phase,
            actor_id=self._actor_id,
            router=router,
            config_reader=config_reader,
            now=now,
            timezone=timezone,
            lease_owner=lease_owner,
        )

    async def seam_check(
        self, plan_day: date, *, now: datetime | None = None
    ):  # noqa: ANN201 - 返回 timeline.SeamReport
        """午夜接缝校验（**零模型**）：冲突的可选段置 superseded + 原因码。

        与 ``ensure_day_plan`` 同一个门：接缝修补也是日程写入，不能由别的域
        自己拼 SQL 改段。
        """
        from ling.domains.agenda.timeline import seam_check

        return await seam_check(
            self._session, plan_day, actor_id=self._actor_id, now=now
        )

    async def on_new_confirmed_anchor(
        self, plan_day: date, anchor: Anchor, *, now: datetime | None = None
    ):  # noqa: ANN201 - 返回 timeline.ReplanTodo | None
        """新确认锚点落地后即时复核同一计划日（**零模型**，只登记待办）。

        由**确认提交方**（承诺/确认安排链路）在同一个事务里调用：这样"锚点已
        入库"和"受影响的可选段已被标记"不会分成两笔事务（中间崩溃会留下看不见
        的冲突）。真正的局部重排属阶段 3，这里只落 ``todo:replan``。
        """
        from ling.domains.agenda.timeline import on_new_confirmed_anchor

        return await on_new_confirmed_anchor(
            self._session,
            plan_day,
            anchor,
            actor_id=self._actor_id,
            now=now,
        )

    # ---------------------------------------------------------- 时段边界

    def next_boundary(self, routine: RoutineView, *, now: datetime) -> datetime:
        """下一次"作息切换时刻"（醒→歇 或 歇→醒）。

        worker 只在**边界**推进，不每分钟调用模型——
        这是路线图里"不要每分钟生成一份完美日记"的执行点。
        """
        tz = _tz(routine.timezone)
        local = now.astimezone(tz)
        day = local.date()
        candidates: list[datetime] = []
        for offset in (0, 1):
            current = day + timedelta(days=offset)
            for minute in (routine.wake_minute, routine.rest_minute):
                moment = datetime.combine(
                    current, time(hour=minute // 60, minute=minute % 60), tzinfo=tz
                )
                if moment > local:
                    candidates.append(moment)
        if not candidates:
            return now + timedelta(hours=1)
        return min(candidates)

    # ---------------------------------------------------------- 视图

    @staticmethod
    def _view(row: AgendaPlanRow) -> PlanView:
        return PlanView(
            plan_id=row.id,
            kind=str(row.kind),
            title=str(row.title),
            start_at=_aware(row.start_at),
            end_at=_aware(row.end_at),
            commitment_level=str(row.commitment_level),
            state=str(row.state),
        )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def build_enriched_agenda_prompt(
    *,
    data_dir: object,
    persona_summary: str,
    local_date: str,
    mood_note: str = "",
    recent_highlights: str = "",
    now: datetime | None = None,
    reality_service: object | None = None,
) -> str:
    """构造注入角色多日弧线与可选真实天气的日程提示词（fail-safe 降级）。"""
    import logging
    from pathlib import Path

    from ling.domains.agenda.prompt_templates import build_agenda_outline_prompt
    from ling.domains.world.service import (
        OPEN_LOOPS_FILENAME,
        REALITY_FILENAME,
        OpenLoopStore,
        RealityService,
        RealityStore,
        render_reality_prompt_block,
    )

    log = logging.getLogger("ling.domains.agenda.service")
    base_dir = Path(str(data_dir))
    current = _aware(now or datetime.now(UTC))

    active_arcs: list[str] = []
    try:
        store = OpenLoopStore(base_dir / OPEN_LOOPS_FILENAME)
        for loop in store.list_loops(now=current):
            if loop.owner != "actor" or loop.state not in {"open", "mentioned"}:
                continue
            if loop.expires_at <= current:
                continue
            step = loop.progress_steps[-1] if loop.progress_steps else loop.context_note
            active_arcs.append(f"{loop.title}：{step}" if step and step != loop.title else loop.title)
    except Exception as exc:  # noqa: BLE001 - 弧线读取失败降级为空
        log.debug("读取角色多日弧线失败 type=%s", type(exc).__name__)

    reality_block = ""
    try:
        svc = reality_service or RealityService(RealityStore(base_dir / REALITY_FILENAME))
        snapshot = await svc.get_weather()  # type: ignore[attr-defined]
        reality_block = render_reality_prompt_block(snapshot)
    except Exception as exc:  # noqa: BLE001 - 天气查询失败降级为空
        log.debug("获取真实天气参考失败 type=%s", type(exc).__name__)

    return build_agenda_outline_prompt(
        persona_summary=persona_summary,
        local_date=local_date,
        reality_block=reality_block,
        mood_note=mood_note,
        recent_highlights=recent_highlights,
        active_arcs=active_arcs,
    )


def apply_optional_agenda_action(
    *,
    data_dir: object,
    optional_action: object,
    local_date: str | None = None,
    mood: str = "calm",
    weather_note: str | None = None,
    source_activity_ids: list[str] | None = None,
):  # noqa: ANN201 - 返回 DiaryEntry | None
    """执行日程可选动作（如 write_diary / diary_write 写入主观日记），失败静默降级。"""
    import logging
    from collections.abc import Mapping
    from pathlib import Path

    from ling.domains.world.service import DIARY_FILENAME, DiaryStore

    log = logging.getLogger("ling.domains.agenda.service")
    if optional_action is None:
        return None
    try:
        if isinstance(optional_action, Mapping):
            raw_kind = optional_action.get("kind") or optional_action.get("optional_action") or ""
            title = str(optional_action.get("title") or "").strip()
            content = str(
                optional_action.get("content")
                or optional_action.get("action_hint")
                or optional_action.get("note")
                or ""
            ).strip()
            action_mood = str(optional_action.get("mood") or mood or "calm").strip()
            action_date = str(optional_action.get("date") or local_date or "").strip() or None
            action_weather = optional_action.get("weather_note", weather_note)
        else:
            raw_kind = getattr(optional_action, "kind", None) or getattr(optional_action, "optional_action", "") or ""
            title = str(getattr(optional_action, "title", "") or "").strip()
            content = str(
                getattr(optional_action, "content", None)
                or getattr(optional_action, "action_hint", None)
                or getattr(optional_action, "note", "")
                or ""
            ).strip()
            action_mood = str(getattr(optional_action, "mood", None) or mood or "calm").strip()
            action_date = str(getattr(optional_action, "date", None) or local_date or "").strip() or None
            action_weather = getattr(optional_action, "weather_note", weather_note)

        kind = str(raw_kind).strip().lower()
        if kind not in {"write_diary", "diary_write"}:
            return None
        if not content:
            return None
        resolved_date = action_date or datetime.now(UTC).date().isoformat()
        resolved_title = title or f"{resolved_date} 随笔"
        store = DiaryStore(Path(str(data_dir)) / DIARY_FILENAME)
        return store.add_entry(
            title=resolved_title,
            content=content,
            mood=action_mood,
            weather_note=str(action_weather).strip() if action_weather is not None else None,
            date_str=resolved_date,
            source_activity_ids=source_activity_ids,
        )
    except Exception as exc:  # noqa: BLE001 - 日记写入失败不阻断日程
        log.debug("日程可选动作写入失败 type=%s", type(exc).__name__)
        return None


__all__ = [
    "COMMITMENT_LEVELS",
    "DEFAULT_REST_MINUTE",
    "DEFAULT_WAKE_MINUTE",
    "MAX_LIVE_PLANS",
    "PLAN_STATES",
    "AgendaService",
    "PlanView",
    "RoutineView",
    "apply_optional_agenda_action",
    "build_enriched_agenda_prompt",
    "local_day_bounds",
    "local_today",
    "resolve_timezone",
]
