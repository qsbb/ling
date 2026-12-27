"""Activity 域：模拟活动进程、检查点与完成证据。

唯一写入方。状态机（设计文档 §6.3）：
``proposed → running → paused/completed/failed/cancelled``

硬规则：
- 做饭被电话打断可暂停，再从检查点恢复。
- 无食材不能说已做完；完成必须有 ``completion_evidence``。
- 无新事件或到期边界时不持续空转调用模型。

## 完成证据必须带**种类**（P0.5）

"有证据"不等于"是事实"。``life.tick`` 的计划时段结束时，证据只说明
"时间到了"，那是 ``clock_only``——不能被自我时间线/日程大纲/控制台当成
"她真做过"。写完成证据时这里会把种类编码进 ``completion_evidence`` 前缀
（约定见 :mod:`ling.domains.evidence`）：

- 调用方显式传 ``evidence_kind=observed|user_confirmed`` → 用它；
- 否则按 ``origin`` 结构化列推断：``tool_receipt`` → ``observed``、
  ``user_stated`` → ``user_confirmed``、其余（含 ``simulated``）→ ``clock_only``。

计划时段结束推导出来的完成都属于最后一种：**模拟活动不是真实经历**。
"""

from __future__ import annotations

import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ling.domains.activity_phrasing import (
    displayed_evidence,
    simulation_body_label,
    simulation_label,
    simulation_text,
)
from ling.domains.evidence_kinds import (
    SCHEDULE_CHOICE,
    SCHEDULE_STEP,
    EvidenceKind,
    encode_completion_evidence,
    evidence_kind_from_origin,
    parse_completion_evidence,
    schedule_choice,
    schedule_outcome,
    schedule_sources,
)
from ling.domains.schedule_sources import legacy_window_end
from ling.infra.models import (
    ActivityForeground,
    ActivityRow,
    OutboxEvent,
    SceneCommitRow,
    ScheduleSegmentRow,
    utcnow,
)
from ling.infra.security import new_id

VALID_STATES = {"proposed", "running", "paused", "completed", "failed", "cancelled"}

# 计划时段结束时**允许**的去向（设计 §3）：paused / cancelled，并留一个
# `needs_review` 原因码。**绝不**自动 completed——"时间到了"不是"她做完了"。
SEGMENT_END_REVIEW = "needs_review"
SEGMENT_END_ACTIONS = ("paused", "cancelled", "noop")

# 允许的状态迁移；其余一律拒绝（确定性硬门，不由模型决定）
TRANSITIONS: dict[str, set[str]] = {
    "proposed": {"running", "cancelled", "failed"},
    "running": {"paused", "completed", "failed", "cancelled"},
    "paused": {"running", "cancelled", "failed"},
    "completed": set(),
    "failed": {"proposed"},
    "cancelled": {"proposed"},
}


class InvalidTransition(Exception):
    pass


@dataclass(frozen=True)
class AttentionClues:
    focus: str | None = None
    step: str | None = None
    stopping_place: str | None = None
    last_operation: str | None = None
    waiting_environment: bool | None = None
    resume_point: str | None = None

    def render(self) -> dict:
        return {label: value if value is not None else "不确定" for label, value in (
            ("焦点", self.focus), ("步骤", self.step), ("可以停在哪", self.stopping_place),
            ("上次实际操作", self.last_operation), ("是否在等环境", self.waiting_environment),
            ("恢复点", self.resume_point),
        )}


@dataclass(frozen=True)
class ActivityView:
    activity_id: str
    kind: str
    state: str
    place_id: str | None
    checkpoint: dict = field(default_factory=dict)
    started_at: datetime | None = None
    ended_at: datetime | None = None
    completion_evidence: str | None = None
    # 完成证据的种类（clock_only / observed / user_confirmed）。
    # 没有证据时是最保守的 clock_only——不要把它读成"事实"。
    evidence_kind: str = EvidenceKind.clock_only.value
    # 来源：simulated（模拟生活）/ tool_receipt（真实回执）/ user_stated
    origin: str = "simulated"
    plan_id: str | None = None
    visibility: str = "subject_private"
    # 这条活动由哪次日程安排发起（新时间轴）。旧 `plan_id` 指的不是同一张表：
    # 计划时段结束**不是**完成证据，见 `end_schedule_window`。
    schedule_segment_id: str | None = None
    source_event_ids: tuple[str, ...] = ()
    created_at: datetime | None = None
    simulation_observed_at: datetime | None = None

    attention: AttentionClues = field(default_factory=AttentionClues)
    simulation_name: str | None = None

    @property
    def is_active(self) -> bool:
        return self.state in {"running", "paused"}


@dataclass(frozen=True)
class SegmentStart:
    """一次"到段边界起活动"的结果。

    ``action``：``created``（新建，等待决定或明确开始）/ ``resumed``（从 paused 恢复）/
    ``existing``（这一段已经有活动，本次什么都没写）。
    """

    action: str
    activity: ActivityView

    @property
    def created(self) -> bool:
        return self.action == "created"


@dataclass(frozen=True)
class SegmentWindowEnd:
    """一次"计划时段结束"的结果。

    ``action``：``paused``（running → paused）/ ``cancelled``（proposed → cancelled）/
    ``noop``（已经处理过或没有活动）。``reason_code`` 恒为 ``needs_review``：
    计划结束**不等于**完成，值一次显式复核。
    """

    action: str
    reason_code: str
    activity: ActivityView | None = None


class ActivityService:
    def __init__(self, session: AsyncSession, *, actor_id: str = "actor_ling") -> None:
        self._session = session
        self._actor_id = actor_id

    async def propose(
        self,
        *,
        kind: str,
        place_id: str | None = None,
        plan_id: str | None = None,
        origin: str = "simulated",
        source_event_ids: list[str] | None = None,
        visibility: str = "subject_private",
        schedule_segment_id: str | None = None,
        now: datetime | None = None,
    ) -> ActivityView:
        """新建一个活动。

        ``origin`` 必须如实：``simulated`` 是模拟生活（不能冒充真实经历），
        ``tool_receipt`` 是有真实回执的动作，``user_stated`` 是用户刚说的。

        ``schedule_segment_id`` 只在"从新时间轴的原安排启动"时给：它让同一个段
        的活动可以**唯一去重**（重启/重复 tick 不会各开一个）。
        """
        row = ActivityRow(
            id=new_id("act"),
            actor_id=self._actor_id,
            kind=kind,
            state="proposed",
            place_id=place_id,
            checkpoint={},
            plan_id=plan_id,
            origin=origin,
            source_event_ids=list(source_event_ids or []),
            visibility=visibility,
            schedule_segment_id=schedule_segment_id,
        )
        if now is not None:
            row.created_at = row.updated_at = now
        self._session.add(row)
        await self._session.flush()
        return self._view(row)

    async def accept_intent(
        self, item, *, now: datetime, reason: str | None = None, enqueue: bool = True, inspiration: dict | None = None,
    ) -> str:
        """Register the activity and its first decision alongside the intent handoff."""
        row = ActivityRow(
            id=new_id("act"), intent_id=item.intent_id, actor_id=self._actor_id, kind="independent",
            state="cancelled" if reason else "proposed", ended_at=now if reason else None,
            origin="model_inference", visibility=item.visibility,
            source_event_ids=[f"intent:{item.intent_id}", item.source_ref],
            checkpoint={"outcome": reason} if reason else {"goal": item.goal, "step": 0},
        )
        if inspiration is not None:
            if reason or item.visibility != "actor_private" or item.window_id or item.subject_id:
                raise InvalidTransition("私人创作只能由角色自行发起")
            row.checkpoint = {**row.checkpoint, "inspiration": inspiration}
        self._session.add(row)
        if not reason and enqueue:
            self._session.add(OutboxEvent(id=f"step_{row.id}_0", topic="activity.intent.step",
                                          available_at=now, payload={"activity_id": row.id, "step": 0}))
        await self._session.flush()
        return f"activity:{row.id}"

    async def _get(self, activity_id: str) -> ActivityRow:
        row = await self._session.get(ActivityRow, activity_id)
        if row is None or row.actor_id != self._actor_id:
            raise KeyError(f"活动不存在: {activity_id}")
        return row

    async def transition(
        self,
        activity_id: str,
        to_state: str,
        *,
        completion_evidence: str | None = None,
        checkpoint: dict | None = None,
        evidence_kind: EvidenceKind | str | None = None,
        on_intent_completed: Callable[[AsyncSession, ActivityRow], Awaitable[None]] | None = None,
        now: datetime | None = None,
    ) -> ActivityView:
        """状态迁移。

        ``evidence_kind`` 只在标 ``completed`` 时有意义：显式说明"这条证据
        是哪一种"。注意它**不会被自动放大**——不传就按 ``origin`` 判，
        模拟生活的活动永远是 ``clock_only``，调用方不能靠传文本自封事实。
        """
        if to_state not in VALID_STATES:
            raise InvalidTransition(f"未知状态: {to_state}")
        row = await self._get(activity_id)
        allowed = TRANSITIONS.get(row.state, set())
        if to_state not in allowed:
            raise InvalidTransition(f"不允许 {row.state} → {to_state}")
        if to_state == "completed" and not (completion_evidence or "").strip():
            # 没有完成证据就不能标记完成
            raise InvalidTransition(
                "标记 completed 必须提供完成证据（completion_evidence）："
                "计划不等于完成，不能仅凭自称就标记做完"
            )
        kind = self._resolve_evidence_kind(row, evidence_kind) if completion_evidence else None
        if row.origin == "simulated" and kind in (EvidenceKind.observed, EvidenceKind.user_confirmed):
            raise InvalidTransition("模拟活动只能记录模拟结果；现实回执应登记在其实际执行的活动上")
        if kind is EvidenceKind.simulated_outcome and (
            to_state != "completed" or row.origin != "simulated" or row.started_at is None
        ):
            raise InvalidTransition("只有已经开始的模拟活动可取得模拟完成结果")
        # Independent activities require the caller's timeline and promise
        # settlement. Refuse a missing coordinator before changing the row.
        settle = None
        if to_state == "completed" and row.intent_id:
            if on_intent_completed is None:
                raise InvalidTransition("完成意图活动时必须同时处理经历和通知承诺")
            settle = on_intent_completed
        moment = now or utcnow()
        if (
            to_state == "running" and row.origin == "simulated" and row.plan_id and not row.schedule_segment_id
            and await legacy_window_end(self._session, self._actor_id, row.plan_id, moment) is None
        ):
            raise InvalidTransition("当前不在这项模拟活动的有效计划时段内")
        row.state = to_state
        if to_state == "running" and row.started_at is None:
            row.started_at = moment
        if to_state in {"completed", "failed", "cancelled"}:
            row.ended_at = moment
        if completion_evidence and kind is not None:
            if row.intent_id and kind is EvidenceKind.observed:
                row.origin = "tool_receipt"
            if kind is EvidenceKind.simulated_outcome and row.simulation_observed_at is None:
                row.simulation_observed_at = moment
                row.simulation_action = completion_evidence[:120]
            row.completion_evidence = encode_completion_evidence(
                kind, completion_evidence,
            )[:1000]
        if checkpoint is not None:
            row.checkpoint = dict(checkpoint)
        row.updated_at = moment
        await self._session.flush()
        if settle is not None:
            await settle(self._session, row)
        return self._view(row)

    @staticmethod
    def _resolve_evidence_kind(
        row: ActivityRow, declared: EvidenceKind | str | None
    ) -> EvidenceKind:
        """决定这次完成证据的种类。

        优先级：调用方显式声明 > ``origin`` 推断 > ``clock_only``。
        没有"证据文本看起来像观测"这种分支：文本可以被模型写，不能自封事实。
        """
        if declared is not None:
            try:
                return EvidenceKind(str(declared))
            except ValueError as exc:  # 未知种类要报错，不能静默降级成事实
                raise InvalidTransition(f"未知的证据种类: {declared}") from exc
        return evidence_kind_from_origin(row.origin)

    async def save_checkpoint(self, activity_id: str, checkpoint: dict) -> ActivityView:
        row = await self._get(activity_id)
        if row.state != "running":
            raise InvalidTransition("只有 running 的活动可以保存检查点")
        row.checkpoint = dict(checkpoint)
        row.updated_at = utcnow()
        await self._session.flush()
        return self._view(row)

    async def observe(
        self, activity_id: str, *, receipt_ref: str, at: datetime, foreground: bool = False,
        focus: str | None = None, step: str | None = None, stopping_place: str | None = None,
        last_operation: str | None = None, waiting_environment: bool | None = None,
        resume_point: str | None = None,
    ) -> ActivityView:
        """Replace the observed snapshot. A background receipt advances just its own activity."""
        if not receipt_ref.strip() or len(receipt_ref) > 240 or at.tzinfo is None:
            raise ValueError("需要观察回执")
        if foreground:
            await self._lock_focus()
        row = await self._session.get(ActivityRow, activity_id, with_for_update=True, populate_existing=True)
        if row is None or row.actor_id != self._actor_id:
            raise KeyError(activity_id)
        if row.origin == "simulated":
            raise ValueError("模拟活动没有真实操作回执")
        old = row.attention or {}
        if old.get("receipt_ref") == receipt_ref or (
            old.get("at") and datetime.fromisoformat(old["at"]) > at
        ):
            return self._view(row)
        if foreground and row.state in {"running", "paused"}:
            await self._switch(f"activity:{activity_id}", receipt_ref, at)
        row.attention = {
            **({"interruption": old["interruption"]} if "interruption" in old else {}),
            "receipt_ref": receipt_ref, "at": at.isoformat(),
            "focus": focus, "step": step, "stopping_place": stopping_place,
            "last_operation": last_operation, "waiting_environment": waiting_environment,
            "resume_point": resume_point,
        }
        await self._session.flush()
        return self._view(row)

    async def completed_receipts(
        self, activity_ids: set[str], *, kind: str, source: str,
    ) -> dict[str, str]:
        """Return only the observed completion receipts for this actor and source."""
        if not activity_ids:
            return {}
        rows = await self._session.execute(
            sa.select(
                ActivityRow.id, ActivityRow.attention, ActivityRow.source_event_ids,
                ActivityRow.completion_evidence,
            )
            .where(
                ActivityRow.actor_id == self._actor_id,
                ActivityRow.id.in_(activity_ids),
                ActivityRow.kind == kind,
                ActivityRow.origin == "tool_receipt",
                ActivityRow.state == "completed",
                ActivityRow.completion_evidence.is_not(None),
            )
        )
        return {
            key: attention["receipt_ref"]
            for key, attention, sources, evidence in rows
            if source in sources and attention and attention.get("receipt_ref")
            and parse_completion_evidence(evidence)[0] is EvidenceKind.observed
        }

    async def _lock_focus(self) -> None:
        if self._session.get_bind().dialect.name == "postgresql":
            await self._session.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                                        {"key": f"activity-focus:{self._actor_id}"})

    async def _pause_simulation(self, at: datetime) -> None:
        """A new foreground receipt interrupts the scene, never a background update."""
        scene = await self._session.get(SceneCommitRow, self._actor_id, populate_existing=True)
        if not scene or not scene.activity_id or scene.origin != "simulated" or scene.committed_at > at:
            return
        current = await self._session.get(ActivityRow, scene.activity_id, with_for_update=True, populate_existing=True)
        if (
            not current or current.actor_id != self._actor_id or schedule_outcome(current) != "simulating"
            or (current.simulation_observed_at and current.simulation_observed_at > at)
        ):
            return
        scene = await self._session.get(SceneCommitRow, self._actor_id, with_for_update=True, populate_existing=True)
        if not scene or scene.activity_id != current.id or scene.committed_at > at:
            return
        await self.transition(current.id, "paused", now=at, checkpoint={
            **(current.checkpoint or {}), "reason_code": "interrupted", "closed_by": "attention_switch",
            "paused_at": at.isoformat(),
        })

    async def _switch(self, target: str, receipt_ref: str, at: datetime, *, expected: str | None = None) -> bool:
        pointer = await self._session.get(ActivityForeground, self._actor_id, populate_existing=True)
        if expected and (pointer is None or pointer.target_ref != expected):
            return False
        if pointer is not None and (pointer.observed_at > at or pointer.receipt_ref == receipt_ref):
            return False
        await self._pause_simulation(at)
        if pointer is not None and pointer.target_ref != target and pointer.target_ref.startswith("activity:"):
            old_id = pointer.target_ref.removeprefix("activity:")
            previous = await self._session.get(ActivityRow, old_id, with_for_update=True, populate_existing=True)
            if previous and previous.actor_id == self._actor_id and previous.state in {"running", "paused"}:
                snapshot = previous.attention or {}
                previous.attention = {**snapshot, "interruption": {
                    "at": at.isoformat(), "source_ref": receipt_ref,
                    "resume_point": snapshot.get("resume_point"), "step": snapshot.get("step"),
                    "observed_ref": snapshot.get("receipt_ref"),
                }}
                # Supersede a pending batch before handing foreground to the next task.
                if (previous.state == "running" and (previous.kind == "video_browse" or previous.intent_id)
                        and (video := previous.checkpoint.get("video_session"))):
                    video = {k: v for k, v in video.items() if k != "claim"}
                    video.update(stage="paused", reason="已切换注意力", control=video["control"] + 1)
                    await self.transition(previous.id, "paused", now=at, checkpoint={
                        **previous.checkpoint, "video_session": video, "step": previous.checkpoint["step"] + 1,
                    })
        if pointer is None:
            self._session.add(ActivityForeground(actor_id=self._actor_id, target_ref=target,
                                                 receipt_ref=receipt_ref, observed_at=at))
        else:
            pointer.target_ref, pointer.receipt_ref, pointer.observed_at = target, receipt_ref, at
        await self._session.flush()
        return True

    async def switch_to_conversation(self, *, window_id: str, expected_activity_id: str,
                                     receipt_ref: str, at: datetime) -> bool:
        await self._lock_focus()
        return await self._switch(f"window:{window_id}", receipt_ref, at, expected=f"activity:{expected_activity_id}")

    async def current(
        self, *, visibility: str | None = None,
        exclude: Callable[[ActivityRow], Awaitable[bool]] | None = None,
    ) -> ActivityView | None:
        pointer = await self._session.get(ActivityForeground, self._actor_id)
        if pointer is None or not pointer.target_ref.startswith("activity:"):
            return None
        row = await self._session.get(ActivityRow, pointer.target_ref.removeprefix("activity:"))
        if (row is None or row.actor_id != self._actor_id or row.state not in {"running", "paused"}
                or (visibility is not None and row.visibility != visibility)):
            return None
        if exclude and await exclude(row):
            return None
        return self._view(row)

    async def scheduled(self) -> list[ActivityView]:
        rows = await self._session.scalars(select(ActivityRow).where(
            ActivityRow.actor_id == self._actor_id, ActivityRow.origin == "simulated",
            sa.or_(
                ActivityRow.state == "running",
                (ActivityRow.state == "paused")
                & ActivityRow.checkpoint["closed_by"].as_string().is_distinct_from("schedule_window")
                & ActivityRow.checkpoint["closed_by"].as_string().is_distinct_from("attention_switch"),
                (ActivityRow.state == "proposed") & ActivityRow.schedule_segment_id.is_not(None),
            ),
        ).order_by(ActivityRow.created_at, ActivityRow.id).execution_options(populate_existing=True))
        return [self._view(row) for row in rows]

    async def history(
        self, limit: int = 20, *, visibility: str | None = None,
        exclude: Callable[[ActivityRow], Awaitable[bool]] | None = None,
    ) -> list[ActivityView]:
        if limit <= 0:
            return []
        query = select(ActivityRow).where(ActivityRow.actor_id == self._actor_id)
        if visibility is not None:
            query = query.where(ActivityRow.visibility == visibility)
        query = query.order_by(ActivityRow.updated_at.desc(), ActivityRow.id)
        if exclude is None:
            return [self._view(row) for row in await self._session.scalars(query.limit(limit))]
        # 私有来源不能挤掉公开历史，否则仅凭返回条数就能推断隐藏的活动。
        views = []
        rows = await self._session.stream_scalars(query.execution_options(yield_per=limit))
        try:
            async for row in rows:
                if not await exclude(row):
                    views.append(self._view(row))
                    if len(views) == limit:
                        break
        finally:
            await rows.close()
        return views

    @staticmethod
    def _view(row: ActivityRow) -> ActivityView:
        def _utc(value: datetime | None) -> datetime | None:
            if value is None:
                return None
            return value if value.tzinfo else value.replace(tzinfo=UTC)

        # 对外的 `completion_evidence` 只给人读文本：`kind=…;` 前缀是**存储层**
        # 的结构化段（见 `ling.domains.evidence`），不该漏进界面或回复。
        # 种类单独用 `evidence_kind` 透出，读侧据此判断能不能当事实用。
        evidence_kind, evidence_text = displayed_evidence(row)
        return ActivityView(
            activity_id=row.id,
            kind=row.kind,
            state=row.state,
            place_id=row.place_id,
            checkpoint={**(row.checkpoint or {}), **({"interruption": row.attention["interruption"]}
                       if row.attention and "interruption" in row.attention else {})},
            attention=AttentionClues(**{k: (row.attention or {}).get(k) for k in AttentionClues.__dataclass_fields__}),
            started_at=_utc(row.started_at),
            ended_at=_utc(row.ended_at),
            completion_evidence=evidence_text or None,
            evidence_kind=evidence_kind.value,
            origin=str(row.origin),
            plan_id=row.plan_id,
            visibility=str(row.visibility),
            schedule_segment_id=row.schedule_segment_id,
            source_event_ids=tuple(row.source_event_ids or ()),
            created_at=_utc(row.created_at),
            simulation_observed_at=_utc(row.simulation_observed_at),
            simulation_name=simulation_label(row),
        )

    # ---------------------------------------------------------- 日程段边界（阶段 2）
    #
    # 设计 §3：**到段边界才动**，而且"计划时段结束"只是边界，不是完成。
    # 这两个方法就是那条规则的可执行版本：
    #   - `start_for_segment`：同一个 `schedule_segment_id` **只有一条**活动，
    #     重启/重复 tick 都不会再开一个；
    #   - `end_schedule_window`：只允许 paused / cancelled，并留 `needs_review`
    #     原因码；**绝不**自动 completed（那需要 observed/user_confirmed 证据）。

    async def activity_for_segment(self, segment_id: str) -> ActivityView | None:
        """这条日程段已经开出来的活动（没有就 ``None``）。"""
        if not segment_id:
            return None
        row = (
            await self._session.execute(
                select(ActivityRow)
                .where(
                    ActivityRow.actor_id == self._actor_id,
                    ActivityRow.schedule_segment_id == segment_id,
                )
                .order_by(ActivityRow.created_at, ActivityRow.id)
                .limit(1)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return self._view(row) if row else None

    async def follow_calendar_projection(self, item: ActivityView, *, now: datetime) -> ActivityView:
        """Keep the same activity when an edit retires its projected shift row."""
        from ling.infra.agenda_source_refs import stale_schedule_observations

        source = next((ref for ref in item.source_event_ids
                       if isinstance(ref, str) and ref.startswith("recurrence:")), None)
        onset = item.started_at or item.created_at
        if not source or not onset or not item.schedule_segment_id or item.state not in {"proposed", "running"}:
            return item
        old = await self._session.get(ScheduleSegmentRow, item.schedule_segment_id, populate_existing=True)
        if not old or old.actor_id != self._actor_id or old.status != "superseded" or old.anchor_source_key != source:
            return item
        # A later return after a real break has its own occurrence id. Match
        # the original start, even when this is the first tick after an edit.
        replacement = (await self._session.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.actor_id == self._actor_id,
            ScheduleSegmentRow.plan_id == old.plan_id, ScheduleSegmentRow.status == "current",
            ScheduleSegmentRow.anchor_source_key == source, ScheduleSegmentRow.anchor_kind == "commitment",
            ScheduleSegmentRow.start_at <= onset, ScheduleSegmentRow.end_at > onset,
        ).with_for_update())).one_or_none()
        if not replacement:
            return item
        if await stale_schedule_observations(
            self._session, actor_id=self._actor_id, now=onset, rows=[replacement], active_occurrence=source,
        ):
            return item
        row = await self._session.get(ActivityRow, item.activity_id, with_for_update=True, populate_existing=True)
        if (
            not row or row.actor_id != self._actor_id or row.state != item.state
            or row.schedule_segment_id != old.id or source not in row.source_event_ids
        ):
            return item
        row.schedule_segment_id = replacement.id
        row.source_event_ids = [
            f"schedule_segment:{replacement.id}" if ref == f"schedule_segment:{old.id}" else ref
            for ref in row.source_event_ids
        ]
        row.updated_at = now
        await self._session.flush()
        return self._view(row)

    async def start_for_segment(
        self,
        *,
        segment_id: str,
        kind: str,
        place_id: str | None = None,
        visibility: str = "subject_private",
        origin: str = "simulated",
        source_event_ids: list[str] | None = None,
        resume: bool = True,
        offer_only: bool = False,
        now: datetime | None = None,
    ) -> SegmentStart:
        """到段边界起活动：**按 ``schedule_segment_id`` 唯一去重**。

        三种结果（``SegmentStart.action``）：

        - ``created``：仅投递机会时保留 ``proposed``，明确开始才进 ``running``；
        - ``resumed``：这一段之前被暂停过，边界重新到了 → 恢复 ``running``；
        - ``existing``：已经有活动（running/proposed/终态）→ 原样返回，**不**再写。

        并发：先按段取 PG advisory 事务锁再查-插（其它方言退化为无锁）。
        ``activities.schedule_segment_id`` 没有唯一索引（迁移不归本任务），
        所以"重启不重复"靠这把锁 + 先查后插；单进程重复 tick 一定幂等，
        多 worker 的竞态窗口被这把锁压到事务级。
        """
        recurrence = next((
            ref for ref in source_event_ids or () if isinstance(ref, str) and ref.startswith("recurrence:")
        ), None)
        async with _SegmentLock(self._session, recurrence or segment_id):
            existing = await self.activity_for_segment(segment_id)
            if existing is None and offer_only:
                # Earlier versions keyed activities by the child. A restart must not
                # give a second chance to a different projection of the same item.
                if recurrence:
                    query = select(ActivityRow).where(sa.cast(ActivityRow.source_event_ids, JSONB).contains([recurrence]))
                else:
                    parent = aliased(ScheduleSegmentRow)
                    query = (
                        select(ActivityRow)
                        .join(ScheduleSegmentRow, ScheduleSegmentRow.id == ActivityRow.schedule_segment_id)
                        .outerjoin(parent, parent.id == ScheduleSegmentRow.parent_id)
                        .where(sa.or_(ScheduleSegmentRow.parent_id == segment_id, parent.parent_id == segment_id))
                    )
                other = await self._session.scalar(query.where(
                    ActivityRow.actor_id == self._actor_id, ActivityRow.schedule_segment_id.is_not(None),
                ).order_by(ActivityRow.created_at, ActivityRow.id).limit(1))
                existing = self._view(other) if other else None
            if existing is not None:
                if (
                    resume
                    and not offer_only
                    and existing.state == "paused"
                    and existing.origin == "simulated"
                ):
                    resumed = await self.transition(existing.activity_id, "running", now=now)
                    return SegmentStart("resumed", resumed)
                return SegmentStart("existing", existing)
            proposed = await self.propose(
                kind=kind,
                place_id=place_id,
                origin=origin,
                visibility=visibility,
                source_event_ids=source_event_ids,
                schedule_segment_id=segment_id,
                now=now,
            )
            if offer_only:
                return SegmentStart("created", proposed)
            running = await self.transition(proposed.activity_id, "running", now=now)
            return SegmentStart("created", running)

    async def resolve_schedule_choice(
        self, activity_id: str, *, segment_id: str, choice: str, now: datetime,
        step_ids: tuple[str, ...] = (), simulation_action: str | None = None,
    ) -> bool:
        """Bind one verified decision. A handoff never claims the downstream result."""
        row = await self._session.get(ActivityRow, activity_id, with_for_update=True, populate_existing=True)
        if (
            row is None or row.actor_id != self._actor_id or row.origin != "simulated"
            or row.schedule_segment_id != segment_id or row.state not in {"proposed", "running"}
            or schedule_choice(row) is not None
        ):
            return False
        row.source_event_ids = [
            *(row.source_event_ids or ()), f"{SCHEDULE_CHOICE}{choice}",
            *(f"{SCHEDULE_STEP}{key}" for key in step_ids),
        ]
        if choice in {"simulate", "attempt"}:
            # A pre-upgrade running row may contain a title copied by the clock.
            row.simulation_action = simulation_action[:120] if choice == "simulate" and simulation_action else None
            row.simulation_observed_at = None
            if row.state == "proposed":
                await self.transition(row.id, "running", now=now)
            else:
                row.started_at = now
                row.updated_at = now
                await self._session.flush()
        else:
            await self.transition(row.id, "cancelled", now=now)
        return True

    async def refresh_simulation(self, activity_id: str) -> None:
        """Redact private body details and supersede any previous schedule-title observation."""
        from ling.infra.models import BodyEpisode

        activity = await self._session.get(
            ActivityRow, activity_id, with_for_update=True, populate_existing=True,
        )
        if not activity or activity.actor_id != self._actor_id or activity.origin != "simulated":
            return
        latest = await self._session.scalar(
            select(BodyEpisode)
            .where(
                BodyEpisode.actor_id == activity.actor_id,
                BodyEpisode.activity_id == activity.id,
                BodyEpisode.segment_id == activity.schedule_segment_id,
                BodyEpisode.invalidated_at.is_(None),
                BodyEpisode.result["outcome"].astext.in_(("done", "partial")),
            )
            .order_by(BodyEpisode.occurred_at.desc(), BodyEpisode.id.desc())
            .limit(1)
        )
        activity.simulation_action = None
        activity.simulation_observed_at = None
        if activity.schedule_segment_id:
            refs = [ref for ref in activity.source_event_ids or () if not str(ref).startswith(SCHEDULE_CHOICE)]
            activity.source_event_ids = [*refs, SCHEDULE_CHOICE + ("body" if latest else "attempt")]
        if latest:
            activity.simulation_action = simulation_body_label(latest.proposal["kind"], latest.result["outcome"])
            activity.simulation_observed_at = latest.occurred_at
        if activity.state == "completed" and (activity.completion_evidence or "").startswith(
            "kind=simulated_outcome;"
        ):
            activity.completion_evidence = (
                encode_completion_evidence(
                    EvidenceKind.simulated_outcome, simulation_text(activity, ended=True)
                )
                if latest
                else encode_completion_evidence(EvidenceKind.clock_only, "原模拟结果已撤回")
            )

    async def advance_simulation(
        self, segment_id: str, *, now: datetime, active: bool,
        occurrence_end: datetime | None = None,
    ) -> str | None:
        """Persist a simulated action during a live segment and settle it at the boundary."""
        async with _SegmentLock(self._session, segment_id):
            segment = await self._session.get(
                ScheduleSegmentRow, segment_id, with_for_update=True, populate_existing=True,
            )
            if segment is None or segment.actor_id != self._actor_id:
                return None
            view = await self.activity_for_segment(segment_id)
            if view is None or view.origin != "simulated" or view.state not in {"proposed", "running", "paused"}:
                return None
            row = await self._session.get(ActivityRow, view.activity_id, with_for_update=True, populate_existing=True)
            if row is None or row.state != view.state:
                return None
            if segment.status != "current":
                await self.transition(
                    view.activity_id, "cancelled", now=now,
                    checkpoint={**view.checkpoint, "reason_code": f"segment_{segment.status}"},
                )
                return "cancelled"
            from ling.infra.agenda_source_refs import stale_schedule_observations

            if await stale_schedule_observations(
                self._session, actor_id=self._actor_id, now=now, rows=[segment], segment_ids=schedule_sources(row),
            ):
                return None  # Do not turn a withdrawn description into progress or evidence.
            choice = schedule_choice(row)
            if row.state != "running" or choice not in {"simulate", "body"}:
                return None
            end = occurrence_end or segment.end_at
            if active and segment.start_at <= now < end:
                from ling.domains.schedule_sources import body_rest_ended

                if await body_rest_ended(self._session, row, now=now):
                    # 与休息期间收到 tick 时一致，原安排不因醒来自动恢复。
                    await self.transition(view.activity_id, "paused", now=now)
                    return "paused"
                if (
                    choice == "simulate" and row.simulation_action and view.started_at is not None and view.started_at < now
                    and row.simulation_observed_at is None
                ):
                    row.simulation_observed_at = now
                    row.updated_at = now
                    # A later live observation witnesses participation, never the goal or an artifact.
                    await self._session.flush()
                    return "progressed"
                return None
            if (
                row.simulation_action and row.simulation_observed_at is not None
                and segment.start_at <= row.simulation_observed_at < end <= now
            ):
                await self.transition(
                    view.activity_id, "completed",
                    completion_evidence=simulation_text(row, ended=True),
                    evidence_kind=EvidenceKind.simulated_outcome,
                    checkpoint={**view.checkpoint, "reason_code": "simulation_completed"},
                    now=end,
                )
                return "completed"
            return None

    async def close_legacy_window(self, activity_id: str, *, now: datetime) -> None:
        """接管后保留旧模拟活动的停点，已暂停的活动只需标记时段结束。"""
        row = await self._session.get(ActivityRow, activity_id, with_for_update=True, populate_existing=True)
        if (
            not row or row.actor_id != self._actor_id or row.origin != "simulated" or not row.plan_id
            or row.schedule_segment_id or row.state not in {"running", "paused"}
        ):
            return
        row.checkpoint = {**(row.checkpoint or {}), "closed_by": "schedule_window"}
        if row.state == "running":
            await self.transition(activity_id, "paused", now=now)
        else:
            row.updated_at = now
            await self._session.flush()

    async def end_schedule_window(
        self, segment_id: str, *, detail: str = "计划时段已结束", now: datetime | None = None,
    ) -> SegmentWindowEnd:
        """计划时段结束：``running → paused``、``proposed → cancelled``。

        **不允许 completed**：时间到点只能说明"这一段计划结束了"，不能证明
        "她做完了"。要进 ``self_experiences``，必须有 observed / user_confirmed
        的完成证据（见 :mod:`ling.domains.evidence`），那不在边界路径里。

        原因码 ``needs_review`` 写进活动自己的 ``checkpoint``（不改日程段的表）：
        这一段"计划结束但没证据"，值一次显式复核。
        """
        view = await self.activity_for_segment(segment_id)
        if view is None:
            return SegmentWindowEnd("noop", SEGMENT_END_REVIEW, None)
        if view.state == "running":
            paused = await self.transition(
                view.activity_id,
                "paused",
                now=now,
                checkpoint={
                    **dict(view.checkpoint or {}),
                    "reason_code": SEGMENT_END_REVIEW,
                    "closed_by": "schedule_window",
                    "detail": detail,
                },
            )
            return SegmentWindowEnd("paused", SEGMENT_END_REVIEW, paused)
        if view.state == "proposed":
            await self.resolve_schedule_choice(
                view.activity_id, segment_id=segment_id, choice="elapsed", now=now or utcnow(),
            )
            cancelled = await self.activity_for_segment(segment_id)
            return SegmentWindowEnd("cancelled", SEGMENT_END_REVIEW, cancelled)
        # paused / 终态：边界已处理过，不重复写（幂等）。
        return SegmentWindowEnd("noop", SEGMENT_END_REVIEW, view)


class _SegmentLock:
    """日程段级的 PostgreSQL 事务级 advisory lock（其它方言退化为无锁）。

    ``schedule_segment_id`` 在库里只是普通索引，没有唯一约束（迁移不归本任务），
    所以"同一段只起一个活动"要靠服务层串行化。锁的 key 只由段 id 决定：
    两个 worker 同时到边界时，一个插、一个看到已有行。
    """

    def __init__(self, session: AsyncSession, segment_id: str) -> None:
        self._session = session
        self._segment_id = segment_id

    async def __aenter__(self) -> None:
        bind = self._session.get_bind()
        if bind.dialect.name != "postgresql":
            return
        key = zlib.crc32(f"schedule_segment:{self._segment_id}".encode()) % 2_147_483_648
        await self._session.execute(
            sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": key}
        )

    async def __aexit__(self, *exc: object) -> None:
        return None
