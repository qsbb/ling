"""自我时间线：角色自己「做过什么」。

**唯一写入方**。一条硬规则：

> **只有已完成且有完成证据的活动才能派生经历。**

计划、打算、想象、模型自述都不能写成经历——那是编造人生。
这也是它跟"计划"分开成两张表的原因：`agenda_plans` 存"打算"，
这里只存"确实发生过的"。

但"有证据"还不够（P0.5）：`life.tick` 把模拟活动收尾时写的证据只说明
"计划时段到了"，那是 ``clock_only``——**不是事实**。所以写入侧和读取侧都
只认 :func:`ling.domains.evidence.is_fact_eligible` 判为事实的证据种类
（``observed`` / ``user_confirmed``）。历史行保留、不回填、不删除，读侧排除
即可：**这是读侧策略，不是数据清洗**。

隐私：自我经历默认 ``actor_private``。群聊里不能拿它讲
"我昨天做了什么"——那对群里其他人没有意义，还可能带上私聊的因果。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.activity_sources import source_current, unbound
from ling.domains.evidence import (
    activity_evidence_kind,
    activity_ids_of_experience,
    experience_evidence_kind,
    experience_source_event_ids,
    fact_eligible_experiences,
    is_fact_eligible,
    parse_completion_evidence,
)
from ling.infra.models import (
    ActivityRow,
    DesktopTaskRow,
    Message,
    SelfExperienceRow,
    Window,
    utcnow,
)
from ling.infra.security import new_id

# 自我经历的可见范围默认 = 角色私有。
# 想让它进私聊上下文，由 SelfView 在**同一受众**里决定是否投影。
DEFAULT_VISIBILITY = "actor_private"

# 单个活动派生一条经历：用活动 id 做去重键，
# 重复完成/重试都只会产生一条。
def dedupe_key_for(activity_id: str) -> str:
    return f"activity:{activity_id}"


def _public_activity_messages(actor_id: str):
    return select(Message).join(Window, Window.id == Message.window_id).where(
        Window.visibility == "public", Window.actor_id == actor_id,
        Message.state == "completed", Message.memory_hidden_at.is_(None),
        Message.retracted_at.is_(None), Message.recalled_at.is_(None),
    )


@dataclass(frozen=True)
class ExperienceView:
    experience_id: str
    kind: str
    summary: str
    origin: str
    occurred_at: datetime
    source_event_ids: list[str]
    # 证据种类（P0.5）：读侧据此判断能不能当事实用。默认最保守。
    evidence_kind: str = "clock_only"


class SelfTimelineService:
    """角色自我经历的唯一写入方。"""

    def __init__(self, session: AsyncSession, *, actor_id: str) -> None:
        self._session = session
        self._actor_id = actor_id

    async def record_completed_activity(self, activity_id: str) -> ExperienceView | None:
        """从一个**已完成且有事实级证据**的活动派生经历。

        不满足条件时返回 None（不写半条记录）：
        - 活动不存在或不属于本角色
        - 状态不是 completed
        - 没有完成证据，或证据只有 ``clock_only``（计划时段到了 ≠ 她做过）
        """
        row = await self._session.get(ActivityRow, activity_id)
        if row is None or row.actor_id != self._actor_id:
            return None
        if row.state != "completed":
            return None
        if not (row.completion_evidence or "").strip():
            # 没有证据就不算做过——宁可少记一条，也不能编
            return None
        if not is_fact_eligible(row) or not await source_current(self._session, row):
            # P0.5：证据种类判定。clock_only（典型：模拟活动的计划时段结束）
            # 只能证明"时间到了"，不能写成"她做过"。
            return None

        key = dedupe_key_for(activity_id)
        existing = (
            await self._session.execute(
                select(SelfExperienceRow).where(SelfExperienceRow.dedupe_key == key)
            )
        ).scalar_one_or_none()
        if existing is not None:
            # 历史行可能没有 evidence 标签（= 判为 clock_only）：读侧会排除它，
            # 但这里也不返回成"新派生的经历"，免得调用方以为它可当事实用。
            return self._view(existing) if is_fact_eligible(existing) else None

        summary = self._summarize(row)
        values = dict(
            id=new_id("selfexp"),
            actor_id=self._actor_id,
            kind="activity",
            summary=summary,
            # 证据种类跟着行一起存：读侧（大纲/控制台/梦境/检索）不必回查活动
            # 也能过滤；回查复核见 `fact_eligible_experiences`。
            source_event_ids=experience_source_event_ids(
                activity_id, activity_evidence_kind(row)
            ),
            dedupe_key=key,
            origin=str(row.origin),
            visibility="public" if row.visibility == "public" else DEFAULT_VISIBILITY,
            occurred_at=row.ended_at or utcnow(),
        )
        await self._session.execute(insert(SelfExperienceRow).values(**values).on_conflict_do_nothing(
            index_elements=[SelfExperienceRow.dedupe_key],
        ))
        stored = await self._session.scalar(select(SelfExperienceRow).where(SelfExperienceRow.dedupe_key == key))
        return self._view(stored) if stored and is_fact_eligible(stored) else None

    async def backfill(self, *, limit: int = 50) -> int:
        """补齐历史：把已完成、有事实级证据、但还没有经历的活动补上。

        幂等——已经派生过的会因为去重键跳过。
        **不补** clock_only 的活动：历史记录不删除、不回填，但也不能补成经历。
        """
        rows = list(
            (
                await self._session.execute(
                    select(ActivityRow)
                    .where(
                        ActivityRow.actor_id == self._actor_id,
                        ActivityRow.state == "completed",
                    )
                    .order_by(ActivityRow.ended_at.desc())
                    .limit(limit)
                )
            ).scalars()
        )
        created = 0
        for row in rows:
            # 先查去重键：`record_completed_activity` 对已存在的行也会返回
            # view（便于调用方拿到结果），直接用它计数会把旧行算成新建。
            key = dedupe_key_for(row.id)
            exists = (
                await self._session.execute(
                    select(SelfExperienceRow.id).where(
                        SelfExperienceRow.dedupe_key == key
                    )
                )
            ).scalar_one_or_none()
            if exists is not None:
                continue
            if await self.record_completed_activity(row.id) is not None:
                created += 1
        return created

    async def today(self, *, now: datetime | None = None) -> list[ExperienceView]:
        """今天的经历（按角色本地日）。供"今天做了什么"用。"""
        from ling.domains.agenda.service import AgendaService

        now = now or utcnow()
        routine = await AgendaService(self._session, actor_id=self._actor_id).routine()
        try:
            from zoneinfo import ZoneInfo

            local_now = now.astimezone(ZoneInfo(routine.timezone))
        except Exception:  # noqa: BLE001
            local_now = now
        start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = list(
            (
                await self._session.execute(
                    select(SelfExperienceRow)
                    .where(
                        SelfExperienceRow.actor_id == self._actor_id,
                        SelfExperienceRow.archived_at.is_(None),
                        SelfExperienceRow.occurred_at >= start_local,
                    )
                    .order_by(SelfExperienceRow.occurred_at)
                )
            ).scalars()
        )
        return [self._view(r) for r in await fact_eligible_experiences(self._session, rows)]

    async def recent(self, *, days: int = 3, limit: int = 5) -> list[ExperienceView]:
        since = utcnow() - timedelta(days=max(1, days))
        rows = list(
            (
                await self._session.execute(
                    select(SelfExperienceRow)
                    .where(
                        SelfExperienceRow.actor_id == self._actor_id,
                        SelfExperienceRow.archived_at.is_(None),
                        SelfExperienceRow.occurred_at >= since,
                    )
                    .order_by(SelfExperienceRow.occurred_at.desc())
                    # 先多取一些：被读侧排除的行（历史 clock_only）不能占满配额，
                    # 否则"最近三条"会被三条假事实吃光，读到的是空。
                    .limit(max(limit, 1) * 4)
                )
            ).scalars()
        )
        eligible = await fact_eligible_experiences(self._session, rows, limit=limit)
        return [self._view(r) for r in eligible]

    def _current_rows(
        self, model: type[SelfExperienceRow] | type[ActivityRow] | type[Window],
    ) -> ColumnElement[bool]:
        # Refresh only the requested actor's candidates. Normal autoflush keeps
        # pending edits in this transaction. If the caller explicitly suppressed
        # it, omit their edits instead of replacing them with older stored text.
        owned = model.actor_id == self._actor_id
        if self._session.autoflush:
            return owned
        pending = {
            row.id for row in (*self._session.dirty, *self._session.deleted)
            if isinstance(row, model)
        }
        return and_(owned, model.id.not_in(pending)) if pending else owned

    async def library_records(
        self, *, allow_actor_private: bool, since: datetime | None = None,
        experience_id: str | None = None, experience_ids: frozenset[str] | None = None,
        limit: int | None = None,
    ) -> list[tuple[SelfExperienceRow, ActivityRow]]:
        """Check activity evidence; a limited preview pages until it has enough visible rows."""
        if limit is not None and limit <= 0:
            return []
        allowed = {"public", "actor_private"} if allow_actor_private else {"public"}
        receipt_id = ActivityRow.checkpoint["desktop_task_id"].as_string()
        verified_task = select(DesktopTaskRow.id).where(
            DesktopTaskRow.actor_id == ActivityRow.actor_id,
            DesktopTaskRow.id == receipt_id,
            DesktopTaskRow.state == "succeeded",
            DesktopTaskRow.step == "verified",
            DesktopTaskRow.source == "life",
        ).exists()
        visible_activity: ColumnElement[bool] = ActivityRow.visibility.in_(allowed)
        if allow_actor_private:
            # Older desktop receipts inherited the activity default. Recover
            # only the actor's own verified life task with a matching receipt.
            visible_activity = or_(visible_activity, and_(
                ActivityRow.origin == "tool_receipt", ActivityRow.visibility == "subject_private",
                verified_task,
            ))
        experience_filter = [
            self._current_rows(SelfExperienceRow),
            SelfExperienceRow.archived_at.is_(None),
            SelfExperienceRow.visibility.in_(allowed),
        ]
        if since is not None:
            experience_filter.append(SelfExperienceRow.occurred_at >= since)
        if experience_id is not None:
            experience_filter.append(SelfExperienceRow.id == experience_id)
        if experience_ids is not None:
            if not experience_ids:
                return []
            experience_filter.append(SelfExperienceRow.id.in_(experience_ids))
        activity_filter = [
            self._current_rows(ActivityRow),
            visible_activity,
            or_(ActivityRow.origin != "tool_receipt", receipt_id.is_(None), verified_task),
        ]
        order_by = (SelfExperienceRow.occurred_at.desc(), SelfExperienceRow.id.desc())
        if limit is None:
            query = (
                select(SelfExperienceRow, ActivityRow)
                .join(ActivityRow, SelfExperienceRow.dedupe_key == func.concat("activity:", ActivityRow.id))
                .where(*experience_filter, *activity_filter)
                .order_by(*order_by)
                .execution_options(populate_existing=True)
            )
            rows = (await self._session.execute(query)).all()
            return await self._verify_library_rows([(experience, activity) for experience, activity in rows])

        # Page experience IDs BEFORE joining evidence. LIMIT after a join can
        # still let PostgreSQL plan work proportional to all historical activities.
        # The follow-up activity lookup gets only up to *batch_size* indexed IDs.
        batch_size = max(24, min(limit * 4, 256))
        accepted: list[tuple[SelfExperienceRow, ActivityRow]] = []
        experience_query = select(SelfExperienceRow).where(
            *experience_filter, SelfExperienceRow.dedupe_key.like("activity:%"),
        ).order_by(*order_by).execution_options(populate_existing=True)
        page_query = experience_query
        while True:
            page = list(await self._session.scalars(page_query.limit(batch_size)))
            if not page:
                return accepted[:limit]
            ids = {row.dedupe_key.removeprefix("activity:") for row in page}
            activities = {activity.id: activity for activity in await self._session.scalars(
                select(ActivityRow).where(ActivityRow.id.in_(ids), *activity_filter)
                .execution_options(populate_existing=True)
            )}
            accepted.extend(await self._verify_library_rows([
                (row, activity) for row in page
                if (activity := activities.get(row.dedupe_key.removeprefix("activity:"))) is not None
            ]))
            # Candidates still need evidence/access validation; do not let a full
            # page of old or inaccessible candidates displace older viable rows.
            if len(accepted) >= limit or len(page) < batch_size:
                return accepted[:limit]
            tail = page[-1]
            page_query = experience_query.where(or_(
                SelfExperienceRow.occurred_at < tail.occurred_at,
                and_(
                    SelfExperienceRow.occurred_at == tail.occurred_at,
                    SelfExperienceRow.id < tail.id,
                ),
            ))

    async def _verify_library_rows(
        self, rows: list[tuple[SelfExperienceRow, ActivityRow]],
    ) -> list[tuple[SelfExperienceRow, ActivityRow]]:
        candidates = [
            (experience, activity)
            for experience, activity in rows
            if activity_ids_of_experience(experience) == [activity.id]
            and is_fact_eligible(experience)
            and is_fact_eligible(activity)
            and experience_evidence_kind(experience) == activity_evidence_kind(activity)
            and experience.origin == activity.origin
            and experience.summary == self._summarize(activity)
        ]
        candidates = [(e, a) for e, a in candidates if await unbound(self._session, a) and await source_current(self._session, a)]
        message_ids = {
            activity.id: {
                value.removeprefix("message:") for value in activity.source_event_ids or []
                if isinstance(value, str) and value.startswith("message:")
            }
            for _, activity in candidates
        }
        referenced = set().union(*message_ids.values())
        if not referenced:
            return candidates
        public_ids = set(await self._session.scalars(
            _public_activity_messages(self._actor_id).where(Message.id.in_(referenced)).with_only_columns(Message.id)
        ))
        return [
            (experience, activity) for experience, activity in candidates
            if message_ids[activity.id] <= public_ids
        ]

    async def conversation_records(
        self, window_id: str, subject_id: str, *, since: datetime, limit: int = 3,
        experience_ids: frozenset[str] | None = None,
    ):
        """Exact originating DM only. Other DMs, even another DM of the owner, are not interchangeable."""
        from ling.infra.models import IntentRow
        if limit <= 0 or experience_ids == frozenset():
            return []
        window = await self._session.scalar(
            select(Window).where(Window.id == window_id, self._current_rows(Window))
            .execution_options(populate_existing=True)
        )
        if not window or window.actor_id != self._actor_id or window.archived or window.subject_id != subject_id or window.visibility != "subject_private":
            return []
        stmt = (select(SelfExperienceRow, ActivityRow)
                .join(ActivityRow, SelfExperienceRow.dedupe_key == func.concat("activity:", ActivityRow.id))
                .join(IntentRow, IntentRow.id == ActivityRow.intent_id)
                .where(self._current_rows(SelfExperienceRow), SelfExperienceRow.archived_at.is_(None),
                       SelfExperienceRow.occurred_at >= since, self._current_rows(ActivityRow),
                       IntentRow.actor_id == self._actor_id, IntentRow.window_id == window_id,
                       IntentRow.subject_id == subject_id, IntentRow.visibility.in_(("subject_private", "window_private")),
                       ActivityRow.visibility.in_(("subject_private", "window_private")))
                .order_by(SelfExperienceRow.occurred_at.desc(), SelfExperienceRow.id.desc())
                .execution_options(populate_existing=True))
        if experience_ids is not None:
            stmt = stmt.where(SelfExperienceRow.id.in_(experience_ids))
        results = []
        for exp, act in await self._session.execute(stmt):
            if (activity_ids_of_experience(exp) == [act.id] and is_fact_eligible(act) and is_fact_eligible(exp)
                    and exp.origin == act.origin and exp.summary == self._summarize(act)
                    and experience_evidence_kind(exp) == activity_evidence_kind(act)
                    and await source_current(self._session, act)):
                results.append((exp, act))
                if len(results) >= limit:
                    break
        return results

    async def simulated_records(self, *, allow_actor_private: bool, since: datetime, limit: int = 3):
        """The simulation ledger is the simulated activity itself, never a real-world memory."""
        from ling.domains.evidence_kinds import schedule_choice, schedule_outcome
        visible = ("public", "actor_private") if allow_actor_private else ("public",)
        rows = await self._session.scalars(select(ActivityRow).where(
            self._current_rows(ActivityRow), ActivityRow.state == "completed",
            ActivityRow.origin == "simulated", ActivityRow.simulation_observed_at.is_not(None),
            ActivityRow.completion_evidence.startswith("kind=simulated_outcome;"),
            ActivityRow.ended_at >= since, ActivityRow.visibility.in_(visible),
        ).order_by(ActivityRow.ended_at.desc()).execution_options(populate_existing=True))
        accepted = []
        for row in rows:
            if (
                schedule_outcome(row) in {None, "simulated"}
                # A public slot does not authorize disclosing a private body episode.
                and (allow_actor_private or schedule_choice(row) != "body")
                and await unbound(self._session, row) and await source_current(self._session, row)
            ):
                accepted.append(row)
                if len(accepted) >= limit:
                    break
        return accepted

    async def library_source(self, experience_id: str, *, allow_actor_private: bool) -> dict | None:
        records = await self.library_records(
            experience_id=experience_id, allow_actor_private=allow_actor_private,
        )
        if not records:
            return None
        _, activity = records[0]
        _, evidence = parse_completion_evidence(activity.completion_evidence)
        source: dict[str, Any] = {
            "activity_id": activity.id,
            "evidence": evidence,
            "evidence_kind": activity_evidence_kind(activity).value,
            "completed_at": activity.ended_at.isoformat() if activity.ended_at else None,
            "observations": [],
        }
        references = [
            value.removeprefix("message:") for value in activity.source_event_ids or []
            if isinstance(value, str) and value.startswith("message:")
        ]
        if references:
            messages = await self._session.scalars(
                _public_activity_messages(self._actor_id)
                .where(Message.id.in_(references)).order_by(Message.created_at)
            )
            observed = list(messages)
            if {message.id for message in observed} != set(references):
                return None
            source["observations"] = [
                {"message_id": message.id, "observed_at": message.created_at.isoformat()}
                for message in observed
            ]
        task_id = (activity.checkpoint or {}).get("desktop_task_id")
        if activity.origin == "tool_receipt" and isinstance(task_id, str):
            receipt = await self._session.get(DesktopTaskRow, (self._actor_id, task_id))
            if receipt is None or receipt.state != "succeeded" or receipt.step != "verified" or receipt.source != "life":
                return None
            source["desktop_receipt_id"] = receipt.id
        return source

    # ---------------------------------------------------------- 内部

    @staticmethod
    def _summarize(row: ActivityRow) -> str:
        """把活动写成一句经历。

        **不添加活动没有的信息**：只写 kind 与证据摘要，
        不编造细节（"读完了三章"这种只有证据里才有的东西不能凭空补）。
        证据文本里的 ``kind=…;`` 结构化前缀不展示给人看。
        """
        _kind, evidence_text = parse_completion_evidence(row.completion_evidence)
        evidence = evidence_text.replace("\n", " ")
        kind_label = {
            "reading": "读书",
            "writing": "写东西",
            "resting": "休息",
            "cooking": "做饭",
        }.get(str(row.kind), str(row.kind))
        if evidence:
            return f"{kind_label}：{evidence[:120]}"
        return kind_label

    @staticmethod
    def _view(row: SelfExperienceRow) -> ExperienceView:
        occurred = row.occurred_at
        if occurred is not None and occurred.tzinfo is None:
            occurred = occurred.replace(tzinfo=UTC)
        return ExperienceView(
            experience_id=row.id,
            kind=str(row.kind),
            summary=str(row.summary),
            origin=str(row.origin),
            occurred_at=occurred,
            source_event_ids=list(row.source_event_ids or []),
            evidence_kind=experience_evidence_kind(row).value,
        )


__all__ = [
    "DEFAULT_VISIBILITY",
    "ExperienceView",
    "SelfTimelineService",
    "dedupe_key_for",
]
