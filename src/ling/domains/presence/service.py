"""Presence 域：角色此刻的生活状态与当前场景。

**唯一写入方**。两条硬规则：

1. 只描述模拟状态。具体语气和参与意愿由角色决定，已有休息策略单独生效。
2. **过期状态不能当现状。** ``scene_commits`` 带 ``valid_until``，
   过期后读出来是 unknown，而不是继续沿用旧场景——
   否则会出现"我还在读书"说了三天。

设计参照同类实现
的 commit/valid_until 思路，但**不照抄它的进程内字典**：那在重启与多副本
下不一致，这里落库并用 CAS 提交。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# 证据种类的判定放在跨域共享的纯规则模块（`domains/evidence_kinds.py`，不是某个域）：
# presence 只读它，不复制"什么算事实"的第二套判据。
from ling.domains.evidence_kinds import FACT_KINDS, EvidenceKind
from ling.domains.fallback import DependencyState, DependencyValue, ResolvedInput
from ling.domains.presence.action_evidence import verified_actions as verified_actions
from ling.domains.presence.availability import idle_attention as idle_attention
from ling.domains.presence.availability import rest as rest
from ling.domains.presence.clock import (
    REST_RECOVER_THRESHOLD,
    SATIETY_DECAY_PER_HOUR_ASLEEP,
    SATIETY_DECAY_PER_HOUR_AWAKE,
    adjust,
    project,
)
from ling.infra.models import PresenceState, SceneCommitRow, utcnow
from ling.ports.config import LifePolicy

if TYPE_CHECKING:
    from sqlalchemy.dialects.postgresql.dml import Insert as PostgreSQLInsert

# 场景状态。``unknown`` 是**合法且常用**的答案：
# 没有证据时就说不知道，不硬编一个"我在看书"。
SCENE_STATES = ("chat", "focus", "rest", "errand", "unknown")

# 回退契约里"上游"的名字（行为日志与响应标记都用它）。
SCENE_UPSTREAM = "scene"

# 场景不可用（过期 / 未知 / 从没提交过）时的**领域默认**：不冒充任何场景。
#
# 为什么默认是 ``unknown`` 而不是 "rest"/"chat"：设计 §4 明令"不把 unknown
# 改写为 idle/rest"。她只是**不知道**自己在做什么，不是"在休息"：
# 写成一个具体状态会让表达层说出"我在歇着"这种没有证据的话。
SCENE_DEFAULT_STATE = "unknown"
SCENE_DEFAULT_REASON = "暂无有效场景"

#: 哪些上游状态值得记一条 `upstream_fallback` 行为日志。
#:
#: **故意不含 `empty` 与 `unknown`**：前者是"从没提交过场景/已过期"（最常见
#: 的正常状态），后者是"本来就不明"。把这两个记成回退，会让 500 条环形日志
#: 被正常状态刷满，真正的故障反而看不见——这是 `domains/fallback.py` 开头
#: 明写的取向（"上游为空是正常状态，不是故障"）。
_SCENE_FALLBACK_WORTH_LOGGING: frozenset[DependencyState] = frozenset(
    {DependencyState.failed, DependencyState.unavailable}
)

# 场景默认有效期。太短会让"刚才在干什么"反复变成 unknown；
# 太长会让旧场景残留。15 分钟是一个普通"手头这件事"的量级。
DEFAULT_SCENE_TTL = timedelta(minutes=15)

# 精力衰减：每小时掉多少。取小值——它是背景缓慢变化，不是每轮剧变。
ENERGY_DECAY_PER_HOUR = 1.5
# 社交负担：每次对话上涨，每小时回落。负担涨得快、落得慢，
# 这样"聊了很久"能被感知到，而不会一轮就"社交疲劳"。
SOCIAL_LOAD_PER_TURN = 3
SOCIAL_LOAD_DECAY_PER_HOUR = 6.0

MIN_ENERGY = 0
MAX_ENERGY = 100
MIN_LOAD = 0
MAX_LOAD = 100

# ---------------------------------------------------------------- 饱腹（阶段 2）
#
SATIETY_MIN = 0
SATIETY_MAX = 100
# 餐食只有在**完成且有证据**（observed / user_confirmed）时才加：
# 计划了早餐不等于吃过。区间 20..35 是设计 §3 的工程初值。
MEAL_SATIETY_GAIN: dict[str, int] = {
    "breakfast": 20,
    "lunch": 30,
    "dinner": 35,
    "snack": 20,
    "meal": 25,
}
MEAL_KINDS: tuple[str, ...] = tuple(MEAL_SATIETY_GAIN)

# 场景 TTL 续期的**合法原因**（设计 §3）：真实边界事件，或活动仍在运行。
# 没有这两条之一就不许续期——否则停机后过期场景会被"每分钟一次的空 tick"
# 续成永久现状，又变成"我还在读书"说三天。
SCENE_REFRESH_REASON_SEGMENT = "segment_boundary"
SCENE_REFRESH_REASON_SLEEP = "sleep_boundary"
SCENE_REFRESH_REASON_COMMITMENT = "commitment_boundary"
SCENE_REFRESH_REASON_RUNNING = "running_activity"
SCENE_REFRESH_REASONS = frozenset(
    {
        SCENE_REFRESH_REASON_SEGMENT,
        SCENE_REFRESH_REASON_SLEEP,
        SCENE_REFRESH_REASON_COMMITMENT,
        SCENE_REFRESH_REASON_RUNNING,
    }
)
# 剩余 TTL 少于一半时才续：既不让场景在活跃期过期，也不每分钟写一行。
SCENE_REFRESH_THRESHOLD_RATIO = 0.5


def _clamp(value: float, low: int, high: int) -> int:
    return int(max(low, min(high, round(value))))


def describe_availability(availability: str) -> str:
    """Low availability can also be caused by social load. It is not a sleep record."""
    return {
        "resting": "当前模拟精力较低",
        "low": "当前可用于交流的精力有限",
        "available": "当前交流状态正常",
    }.get(availability, "状态未知")


@dataclass(frozen=True)
class PresenceView:
    energy: int
    social_load: int
    # 由精力与负担推出的可打扰程度。这是给表达层用的**唯一**结论，
    # 不让调用方各自解读 energy 数值（那样每个地方都会有一套阈值）。
    availability: str  # available / low / resting
    # 模拟饱腹（0–100）。低饱腹只影响选择，不阻断直接答复。
    satiety: int = 70

    def describe(self) -> str:
        """给提示词的一句话。刻意简短且不断言生理。"""
        return describe_availability(self.availability) if self.availability in {"resting", "low"} else ""


@dataclass(frozen=True)
class SatietyUpdate:
    """一次"餐食 → 饱腹"的结果（不写表以外的任何地方）。

    ``applied`` 为假时 ``reason_code`` 说明为什么没加：
    ``evidence_clock_only``（只有时钟/计划，不算吃过）、``unknown_meal_kind``。
    """

    applied: bool
    reason_code: str
    satiety_before: int
    satiety_after: int

    @property
    def delta(self) -> int:
        return self.satiety_after - self.satiety_before


@dataclass(frozen=True)
class SceneView:
    state: str
    activity_id: str | None
    place_id: str | None
    origin: str
    committed_at: datetime | None
    expired: bool
    # Internal audience evidence; descriptions and channel responses do not emit it.
    source_event_ids: tuple[object, ...] = field(default=(), repr=False, compare=False)
    # Keep expired ancestry for privacy filtering without reporting a live activity.
    expired_activity_id: str | None = field(default=None, repr=False, compare=False)
    valid_until: datetime | None = field(default=None, repr=False, compare=False)

    @property
    def is_schedule_simulation(self) -> bool:
        # A scene category controls attention. For example, a walk shares the
        # errand cadence but does not establish that the actor ran an errand.
        return self.origin == "simulated" and bool(self.activity_id) and any(
            isinstance(ref, str) and ref.startswith("schedule_segment:") for ref in self.source_event_ids
        )

    def dependency(self) -> DependencyValue[SceneView]:
        """投影成回退契约要的上游状态。

        - 有有效场景（未过期、不是 unknown）→ ``ready``；
        - 过期 → ``empty``（**不**是"她还在做"，也不是故障）；
        - 记录本身缺失 → ``empty``；
        - ``unknown`` → ``unknown``。

        这三种不可用状态**都不带值**：读侧拿不到任何可断言的场景，
        只能走领域默认（「不知道」/不注入提示词），见 `scene_default`。
        """
        state = str(self.state)
        if self.expired:
            return DependencyValue(
                state=DependencyState.empty,
                upstream=SCENE_UPSTREAM,
                reason="场景已过期",
            )
        if state == "unknown" or not state:
            missing = self.committed_at is None
            return DependencyValue(
                state=DependencyState.empty if missing else DependencyState.unknown,
                upstream=SCENE_UPSTREAM,
                reason="暂无场景记录" if missing else SCENE_DEFAULT_REASON,
            )
        return DependencyValue(state=DependencyState.ready, upstream=SCENE_UPSTREAM, value=self)

    def describe(self) -> str:
        """只在有真实状态时给出一句；unknown/过期返回空字符串。

        空字符串很关键：调用方拿到空就不注入，避免提示词里出现
        "你现在在做：unknown"这种既占预算又不像人的内容。
        """
        if self.expired or self.state == "unknown":
            return ""
        if self.is_schedule_simulation:
            return "你此刻有一项模拟活动正在进行。"
        label = {
            "chat": "在跟人说话",
            "focus": "手头有事在做",
            "rest": "在歇着",
            "errand": "在外面办事",
        }.get(self.state, "")
        if not label:
            return ""
        # 模拟生活必须明示，不能冒充真实经历
        suffix = "（这是你的模拟生活，不是真实身体经历）" if self.origin == "simulated" else ""
        return f"你此刻的状态：{label}{suffix}"


async def can_simulate_food(session: AsyncSession, actor: str) -> bool:
    """The body profile also constrains which simulated results a planner may wait for."""
    from ling.domains.presence.outcomes import BodyProfile

    data = await session.scalar(select(PresenceState.body).where(PresenceState.actor_id == actor)) or {}
    try:
        return BodyProfile.model_validate(data.get("profile", {})).food
    except ValueError:
        return False


async def resting_now(session: AsyncSession, actor: str, now: datetime) -> bool:
    return (await rest(session, actor, now)).occupied


class PresenceService:
    """生活状态的唯一写入方。"""

    def __init__(
        self, session: AsyncSession, *, actor_id: str, policy: LifePolicy | None = None
    ) -> None:
        self._session = session
        self._actor_id = actor_id
        # 生活节奏来自已发布配置的 life 段。不传时用原常量，行为不变。
        self._policy = policy or LifePolicy()

    # ---------------------------------------------------------- 精力与负担

    async def _row(self, *, now: datetime | None = None) -> PresenceState:
        row = await self._session.get(PresenceState, self._actor_id)
        if row is not None:
            return row

        values = {
            "actor_id": self._actor_id,
            "energy": 70,
            "social_load": 20,
            "settled_at": now or utcnow(),
            "revision": 0,
        }
        if self._session.get_bind().dialect.name != "postgresql":
            raise RuntimeError("状态初始化需要 PostgreSQL")
        from sqlalchemy.dialects.postgresql import insert as postgresql_insert

        statement: PostgreSQLInsert = postgresql_insert(PresenceState)

        # A concurrent transaction may have inserted this actor after our read.
        # Keep its values and leave the transaction boundary to the caller.
        await self._session.execute(
            statement.values(**values)
            .on_conflict_do_nothing(index_elements=[PresenceState.actor_id])
        )
        return (await self._session.execute(
            select(PresenceState).where(PresenceState.actor_id == self._actor_id)
        )).scalar_one()

    async def settle_rest_boundary(self, *, now: datetime) -> None:
        """没有下一段活动时，也要保留开始休息和恢复完毕的时间点。"""
        def crossed(row: PresenceState) -> bool:
            values = project(row, now, self._policy).meters
            if values is None:
                return False
            if row.energy <= REST_RECOVER_THRESHOLD:
                return values[0] == MAX_ENERGY
            return values[0] <= REST_RECOVER_THRESHOLD

        row = await self._session.get(PresenceState, self._actor_id)
        if row is None or not crossed(row):
            return
        # Do not lock on ordinary ticks or reset the clock for fractional changes.
        await self._session.refresh(row, with_for_update=True)
        if crossed(row):
            await self.settle(now=now)

    async def settle(
        self, *, now: datetime | None = None, asleep: bool = False
    ) -> PresenceState:
        """先取得同一角色的最新时钟，按半开区间结算，保留小数余额。"""
        now = now or utcnow()
        row = await self._row(now=now)
        await self._session.flush()
        await self._session.refresh(row, with_for_update=True)
        if now > row.settled_at:
            current = project(row, now, self._policy, asleep=asleep)
            row.energy, row.social_load, row.satiety = current.meters
            row.body = current.body
            row.settled_at = now
            row.revision += 1
            await self._session.flush()
        return row

    async def on_turn(self, *, now: datetime | None = None) -> PresenceState:
        """一轮对话对状态的影响：社交负担上升。"""
        row = await self.settle(now=now)
        adjust(row, "social_load", self._policy.social_load_per_turn)
        row.revision = int(row.revision or 0) + 1
        await self._session.flush()
        return row

    async def view(self, *, now: datetime | None = None) -> PresenceView:
        row = await self.settle(now=now)
        return self._view(row.energy, row.social_load, row.satiety)

    async def snapshot(self, *, now: datetime | None = None) -> PresenceView:
        """按当前时间读取，不初始化、不结算写库。收消息时不能再等生成方的状态锁。"""
        # 同一个会话可能已缓存旧状态。重新读已提交的值，避免误用上一次决定时的精力。
        row = await self._session.scalar(
            select(PresenceState).where(PresenceState.actor_id == self._actor_id)
            .execution_options(populate_existing=True)
        )
        if row is None:
            return self._view(70, 20, 70)
        return self._projected_view(row, now=now or utcnow())

    async def planning(self, now: datetime) -> dict[str, int]:
        """Neutral, applicable meters only. No episode text or authored private traits."""
        row = await self._session.get(PresenceState, self._actor_id, populate_existing=True)
        current = project(row, now, self._policy) if row else None
        data = current.body if current else {}
        profile = data.get("profile", {})
        result = {"energy": current.energy if current else 70}
        if profile.get("food", True):
            result["satiety"] = current.satiety if current else 70
        if profile.get("water", True):
            result["water"] = round(data.get("water", 70))
        return result

    async def conversation_snapshot(self) -> PresenceView:
        """首次生成时并发安全地建立状态，此后只投影，保留上次结算的时钟。"""
        now = utcnow()
        return self._projected_view(await self._row(now=now), now=now)

    def _projected_view(self, row: PresenceState, *, now: datetime) -> PresenceView:
        return self._view(*project(row, now, self._policy).meters)

    @staticmethod
    def _view(energy: int, load: int, satiety: int) -> PresenceView:
        if energy <= REST_RECOVER_THRESHOLD:
            availability = "resting"
        elif energy <= 50 or load >= 75:
            availability = "low"
        else:
            availability = "available"
        return PresenceView(
            energy=energy,
            social_load=load,
            availability=availability,
            satiety=satiety,
        )

    async def record_meal(
        self,
        *,
        evidence_kind: EvidenceKind | str,
        meal_kind: str = "meal",
        now: datetime | None = None,
    ) -> SatietyUpdate:
        """餐食**完成且有证据**时才加饱腹（设计 §3）。

        硬门：只有 ``observed`` / ``user_confirmed`` 两种证据才加。计划了餐食、
        或只有时钟证据（"中午到了"）时**不加**——那正是"把计划当事实"的入口。

        幂等由调用方保证：本方法只处理"一次真实的完成事件"，活动终态本身就
        是一次性的；``presence_states`` 没有可存事件键的列（迁移不归本任务），
        所以这里不另造去重表，**也不假装有**去重。
        """
        try:
            kind = EvidenceKind(str(evidence_kind))
        except ValueError as exc:
            raise ValueError(f"未知的证据种类: {evidence_kind}") from exc
        row = await self.settle(now=now)
        before = int(row.satiety)
        if kind not in FACT_KINDS:
            # clock_only：时间到了不等于吃过。原样返回，不写表。
            return SatietyUpdate(
                applied=False,
                reason_code="evidence_clock_only",
                satiety_before=before,
                satiety_after=before,
            )
        gain = MEAL_SATIETY_GAIN.get(str(meal_kind).strip())
        if gain is None:
            return SatietyUpdate(
                applied=False,
                reason_code="unknown_meal_kind",
                satiety_before=before,
                satiety_after=before,
            )
        adjust(row, "satiety", gain)
        row.revision = int(row.revision or 0) + 1
        await self._session.flush()
        return SatietyUpdate(
            applied=True,
            reason_code="",
            satiety_before=before,
            satiety_after=int(row.satiety),
        )

    # ---------------------------------------------------------- 当前场景

    async def _scene_deadline(
        self, row: SceneCommitRow, now: datetime, deadline: datetime | None,
    ) -> datetime | None:
        # 无活动编号的模拟休息由身体记录支撑。独立活动和真实陈述有自己的有效期。
        if row.state != "rest" or row.origin != "simulated" or row.activity_id:
            return deadline
        from ling.domains.presence.body import rest

        end = (await rest(self._session, self._actor_id, now)).until or now
        return min(deadline, end) if deadline else end

    async def commit_scene(
        self,
        *,
        state: str,
        origin: str = "simulated",
        activity_id: str | None = None,
        place_id: str | None = None,
        source_event_ids: list[str] | None = None,
        ttl: timedelta | None = None,
        now: datetime | None = None,
    ) -> SceneCommitRow:
        """提交"此刻在做什么"。

        ``origin`` 必须如实：``simulated`` 是模拟生活（不能冒充现实），
        ``tool_receipt`` 是有真实回执的动作，``user_stated`` 是用户刚说的。
        """
        if state not in SCENE_STATES:
            raise ValueError(f"未知场景状态: {state}")
        now = now or utcnow()
        row = await self._session.get(SceneCommitRow, self._actor_id)
        if row is None:
            row = SceneCommitRow(actor_id=self._actor_id)
            self._session.add(row)
        row.state = state
        row.activity_id = activity_id
        row.place_id = place_id
        row.origin = origin
        row.source_event_ids = list(source_event_ids or [])
        row.committed_at = now
        window = ttl or timedelta(minutes=self._policy.scene_ttl_minutes)
        row.valid_until = await self._scene_deadline(row, now, now + window)
        await self._session.flush()
        return row

    async def clear_scene(self, *, now: datetime | None = None, scheduled_ids: set[str] | None = None) -> bool:
        """调度只收回自己的模拟场景，保留其后发生的对话、工具回执和其他活动。"""
        moment = now or utcnow()
        row = await self._session.get(SceneCommitRow, self._actor_id, with_for_update=True, populate_existing=True)
        if row is None or row.state == "unknown":
            return False
        if scheduled_ids is not None and (
            row.origin != "simulated" or row.committed_at > moment
            or (row.activity_id is not None and row.activity_id not in scheduled_ids)
            or (row.activity_id is None and row.state == "chat")
        ):
            return False
        row.state = "unknown"
        row.activity_id = None
        row.place_id = None
        row.valid_until = moment
        await self._session.flush()
        return True

    async def refresh_scene_ttl(
        self,
        *,
        reason: str,
        activity_running: bool = False,
        ttl: timedelta | None = None,
        now: datetime | None = None,
    ) -> bool:
        """给**当前**场景续期；不合法就不写（返回 ``False``）。

        设计 §3 的唯一允许条件：**真实边界事件**（段开始/结束、进入睡眠窗、
        已确认约定到期）或**活动仍在运行**。所以：

        - ``reason`` 必须在 :data:`SCENE_REFRESH_REASONS` 里，或 ``activity_running``
          为真；两者都没有 → 拒绝续期（这是"停机上三天还说在读书"的洞）；
        - 场景是 ``unknown`` / 已过期 / 本来就没有 → 不续（过期就是 unknown，
          不能靠续期把过期状态救回来）；
        - 剩余 TTL 还超过一半 → 不写（避免每 60 秒一行 churn）。

        返回 ``True`` 表示这一次真的写了 ``valid_until``。
        """
        if reason not in SCENE_REFRESH_REASONS and not activity_running:
            return False
        moment = now or utcnow()
        row = await self._session.get(SceneCommitRow, self._actor_id)
        if row is None:
            return False
        valid_until = row.valid_until
        if valid_until is not None and valid_until.tzinfo is None:
            valid_until = valid_until.replace(tzinfo=UTC)
        if str(row.state) == "unknown" or valid_until is None or valid_until <= moment:
            return False
        window = ttl or timedelta(minutes=self._policy.scene_ttl_minutes)
        remaining = valid_until - moment
        if remaining > window * SCENE_REFRESH_THRESHOLD_RATIO:
            return False
        deadline = await self._scene_deadline(row, moment, moment + window)
        if deadline is None or deadline <= valid_until:
            return False
        row.valid_until = deadline
        await self._session.flush()
        return True

    async def scene(self, *, now: datetime | None = None) -> SceneView:
        """读当前场景。**过期即 unknown**，不沿用旧值。"""
        now = now or utcnow()
        row = (
            await self._session.execute(
                select(SceneCommitRow).where(SceneCommitRow.actor_id == self._actor_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None:
            return SceneView("unknown", None, None, "simulated", None, expired=False)
        valid_until = row.valid_until
        if valid_until is not None and valid_until.tzinfo is None:
            valid_until = valid_until.replace(tzinfo=UTC)
        # 中断或撤回可以早于原结束时刻，也要兼容旧的整段 TTL。
        if valid_until is None or valid_until > now:
            valid_until = await self._scene_deadline(row, now, valid_until)
        # clear_scene 会把有效期设为当前时刻，主动清空与旧场景自然过期需要区分。
        expired = row.state != "unknown" and valid_until is not None and valid_until <= now
        if not expired and row.origin == "simulated" and row.activity_id:
            from ling.domains.evidence_kinds import schedule_outcome
            from ling.domains.schedule_sources import (
                body_rest_ended,
                legacy_window_end,
                schedule_current,
            )
            from ling.infra.models import ActivityRow

            activity = await self._session.get(ActivityRow, row.activity_id, populate_existing=True)
            if any(isinstance(ref, str) and ref.startswith("schedule_segment:") for ref in row.source_event_ids or ()):
                expired = (
                    not activity or activity.actor_id != self._actor_id or schedule_outcome(activity) != "simulating"
                    or not await schedule_current(self._session, activity, now=now)
                    or await body_rest_ended(self._session, activity, now=now)
                )
            elif activity and activity.origin == "simulated" and activity.plan_id and not activity.schedule_segment_id:
                # 旧场景未存来源标记，且通用 TTL 可能长于计划。暂停、撤回和改期立即生效。
                end = await legacy_window_end(self._session, self._actor_id, activity.plan_id, now)
                expired = (
                    end is None or activity.actor_id != self._actor_id or activity.state != "running"
                    or activity.ended_at is not None or (activity.started_at is not None and activity.started_at > now)
                )
                if end is not None:
                    valid_until = min(end, valid_until) if valid_until else end
        if expired:
            # 过期不返回旧状态，避免"我还在读书"说三天
            return SceneView(
                "unknown", None, None, row.origin, row.committed_at, expired=True,
                source_event_ids=tuple(row.source_event_ids or ()),
                expired_activity_id=row.activity_id,
            )
        return SceneView(
            state=str(row.state),
            activity_id=row.activity_id,
            place_id=row.place_id,
            origin=str(row.origin),
            committed_at=row.committed_at,
            valid_until=valid_until,
            expired=False,
            source_event_ids=tuple(row.source_event_ids or ()),
        )


    def resolve_scene(
        self, view: SceneView
    ) -> tuple[SceneView, ResolvedInput[SceneView]]:
        """场景不可用（过期 / 未知）时回退到**领域默认**，而不是让调用点各自判断。

        回退值的来源是 `SCENE_DEFAULT_STATE`（`unknown`），**不是**旧场景：
        过期场景塞回去就是"我还在读书"说三天，那是本项目明令禁止的事实伪造。

        回退时只保留原有的过期标记，不能把从未提交或主动清空说成自然过期。
        """
        from ling.domains.fallback import log_fallback, resolve_input

        dependency = view.dependency()
        default = SceneView(
            state=SCENE_DEFAULT_STATE,
            activity_id=None,
            place_id=None,
            origin="unknown",
            committed_at=None,
            expired=view.expired,
        )
        resolved = resolve_input(
            dependency, default=default, default_reason=dependency.reason or SCENE_DEFAULT_REASON
        )
        # **只在上游"该有却没有"时记回退日志，不把"从没提交过场景"记成故障。**
        #
        # 这一条是修真实噪声：`scene()` 在库里没有 `scene_commits` 行时返回
        # `state=unknown, expired=False`（这是**最常见**的默认状态——新装、
        # 长期没跑过场景投影、或者刚清理过）。原来这里无条件调
        # `log_fallback`，于是每一次首屏读仪表盘、每一次看手机，都往行为
        # 日志里塞一条 `upstream_fallback`。日志是 500 条环形缓冲，很快就被
        # "一切正常"刷满，真正的回退反而看不见了。
        #
        # 这与 `fallback.py` 开头的取向本来是一致的：「上游为空（今天没安排）
        # 是**正常状态**，不是故障」。过期也一样——过期即未知是设计，不是故障。
        # 所以只有 `dependency.state` 是**故障类**（failed/unavailable）才记；
        # `empty`（从没有/已过期）与 `unknown`（本来就不明）都不记。
        if dependency.state in _SCENE_FALLBACK_WORTH_LOGGING:
            log_fallback(resolved, consumer="presence.scene")
        return resolved.value, resolved


__all__ = [
    "DEFAULT_SCENE_TTL",
    "MEAL_KINDS",
    "MEAL_SATIETY_GAIN",
    "SATIETY_DECAY_PER_HOUR_ASLEEP",
    "SATIETY_DECAY_PER_HOUR_AWAKE",
    "SCENE_REFRESH_REASONS",
    "SCENE_REFRESH_REASON_COMMITMENT",
    "SCENE_REFRESH_REASON_RUNNING",
    "SCENE_REFRESH_REASON_SEGMENT",
    "SCENE_REFRESH_REASON_SLEEP",
    "SCENE_DEFAULT_REASON",
    "SCENE_DEFAULT_STATE",
    "SCENE_STATES",
    "SCENE_UPSTREAM",
    "PresenceService",
    "PresenceView",
    "SatietyUpdate",
    "SceneView",
]
