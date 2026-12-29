"""Proactivity 域：主动机会、勿扰、限额与可达性硬门。

唯一写入方。硬规则（设计文档 §6.3）：
- 生活、天气、目标和记忆只产生**有时效的机会**；不直接发消息。
- 统一检查：勿扰、受众、当前占用、渠道可达、联系负担、预算、真实回执。
- 只有一个调度器拥有候选提交权。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import ProactiveDraftBinding, ProactiveOpportunity, Subject, utcnow
from ling.infra.security import new_id
from ling.ports.config import DialoguePolicy

if TYPE_CHECKING:
    from ling.domains.proactive.sources import Candidate

# 联系负担：每 24 小时最多主动发起次数（产品初值，可由用户调低）
DEFAULT_DAILY_LIMIT = 2
# 勿扰默认窗口（本地时间）
DEFAULT_QUIET_START = time(23, 0)
DEFAULT_QUIET_END = time(8, 0)


@dataclass(frozen=True)
class OpportunityView:
    opportunity_id: str
    subject_id: str
    kind: str
    reason: str
    state: str
    expires_at: datetime
    # 生成好的开场白。None = 还没生成（不是"生成了空的"）。
    draft_text: str | None = None
    output_modality: str = "text"
    visibility: str = "subject_private"
    draft_state: str | None = None
    draft_origin: str | None = None
    reconsider_at: datetime | None = None


@dataclass
class GateDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ShareDecision:
    reason: str
    terminal: bool = False


def _resolve_timezone(name: str | None) -> tzinfo:
    """解析用户时区。

    **默认值不在这个文件里**：`lings/settings/user_preferences.py` 是"DB 偏好 >
    环境变量 > 默认"的唯一实现，调用方（总览、worker、`/v1/proactive`）
    已经用它算好再传进来。这里只处理"调用方没传"和"传了个坏名字"两种情况，
    两者都退到同一个默认值——原来这里退到 UTC 并**整条停掉主动联系**，
    结果是"没配环境变量"这一个原因就能让她再也不主动开口。

    注意缺省**不能**用 `datetime.now().astimezone()`（服务器本地时区）：
    那会让同一份代码在不同部署机器上行为不同，且与用户实际作息无关。
    """
    from ling.settings.user_preferences import resolve_timezone

    resolved, _source = resolve_timezone(name, None)
    from zoneinfo import ZoneInfo

    return ZoneInfo(resolved)


class ProactivityService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        actor_id: str = "actor_ling",
        policy: DialoguePolicy | None = None,
    ) -> None:
        self._session = session
        self._actor_id = actor_id
        # 免打扰与日限额来自已发布配置的 dialogue 段。
        # 不传时用原常量，行为不变。
        self._policy = policy or DialoguePolicy()

    async def propose(
        self,
        *,
        subject_id: str,
        kind: str,
        reason: str,
        ttl_minutes: int = 60,
        # --- 因果字段（阶段 4）。旧调用方不传也能工作，但那样产生的
        # 机会缺少"为什么是现在"，会在收集器里被当成无来源候选跳过。
        source_event_id: str | None = None,
        dedupe_key: str | None = None,
        reason_code: str | None = None,
        not_before: datetime | None = None,
        best_until: datetime | None = None,
        visibility: str = "subject_private",
        reply_expected: bool = False,
        channel_hint: str | None = None,
        related_memory_id: str | None = None,
        target_window_id: str | None = None,
        source_consent_revision: int | None = None,
        source_target_fingerprint: str | None = None,
        draft_text: str | None = None,
    ) -> OpportunityView | None:
        """登记一个主动机会。``dedupe_key`` 已存在时返回 None（不重复登记）。"""
        from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT, private_followup

        if dedupe_key:
            existing = (
                await self._session.execute(
                    select(ProactiveOpportunity).where(
                        ProactiveOpportunity.dedupe_key == dedupe_key
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return None
        now = utcnow()
        row = ProactiveOpportunity(
            id=new_id("opp"),
            actor_id=self._actor_id,
            subject_id=subject_id,
            kind=kind,
            # Scheduled contacts store a JSON record with provenance here.
            # Its complete set of references is required at the next review.
            reason=reason,
            state="candidate",
            expires_at=(
                best_until if best_until and (related_memory_id or reason_code == REASON_SCHEDULE_CONTACT)
                else (best_until or now) + timedelta(minutes=max(1, ttl_minutes))
            ),
            created_at=now,
            source_event_id=source_event_id,
            dedupe_key=dedupe_key,
            reason_code=reason_code,
            not_before=not_before,
            best_until=best_until,
            visibility=visibility,
            reply_expected=reply_expected,
            channel_hint=channel_hint,
            related_memory_id=related_memory_id,
            target_window_id=target_window_id,
            source_consent_revision=source_consent_revision,
            source_target_fingerprint=source_target_fingerprint,
            draft_text=draft_text,
        )
        # A personal intention has its own expiry, including any time spent
        # waiting. Handoff must not add the generic post-event grace period.
        if best_until and private_followup(row):
            row.expires_at = best_until
        self._session.add(row)
        await self._session.flush()
        return self._view(row)

    async def gate(
        self,
        *,
        subject_id: str,
        now: datetime | None = None,
        quiet_start: time | None = None,
        quiet_end: time | None = None,
        daily_limit: int | None = None,
        channel_can_proactive: bool = False,
        # 不能主动推送的**具体原因**（调用方知道是环境变量没开还是没配）。
        # 不给就只能说笼统的"不支持"，用户会找错方向。
        channel_proactive_reason: str | None = None,
        actor_busy: bool = False,
        authorized_delivery: bool = False,
        user_opted_out: bool = False,
        subject_timezone: str | None = None,
    ) -> GateDecision:
        """统一硬门。任何一项不满足都不允许主动联系。

        ``subject_timezone`` 必须是**用户**的时区（IANA 名，如
        ``Asia/Shanghai``）。原实现用 ``now.astimezone()``——那是**服务器**
        本地时区。服务器在 UTC、用户在东八区时，"22:00-08:00 勿扰"
        会按 UTC 算，等于在用户清醒时静音、在凌晨打扰。
        "今日已发几条"同理，必须按用户当地的"今天"划分。

        **时区缺失不再是一道门**：默认值（``Asia/Shanghai``）由
        ``lings/settings/user_preferences.py`` 统一给出。以前这里"不知道时区
        就整条停掉"，方向是对的（不知道就别按错的时段打扰），代价太大：
        没配一个环境变量 = 她永远不主动开口，而用户只看到一句
        "用户时区未设置"却找不到能填的地方。现在时区**总是有值**，这道门
        也就不存在了；"这是默认值不是你设的"由设置页负责说清楚。
        """
        now = now or datetime.now(UTC)
        # 调用方显式传的优先；没传才用策略。这样既能让设置生效，
        # 又不妨碍单测/特殊场景覆盖。
        qs = self._policy.quiet_start
        qe = self._policy.quiet_end
        quiet_start = quiet_start or time(qs[0], qs[1])
        quiet_end = quiet_end or time(qe[0], qe[1])
        if daily_limit is None:
            daily_limit = self._policy.proactive_daily_limit
        tz = _resolve_timezone(subject_timezone)
        reasons: list[str] = []
        if user_opted_out:
            reasons.append("用户已关闭主动联系")
        from ling.domains.presence.service import resting_now

        # A previously authorized work dispatch has no new foreground choice.
        if not authorized_delivery and await resting_now(self._session, self._actor_id, now):
            reasons.append("当前在休息，稍后重新考虑")
        if actor_busy:
            reasons.append("角色当前正在与用户对话，避免打断")
        local = now.astimezone(tz)
        local_time = local.timetz().replace(tzinfo=None)
        if _in_quiet_hours(local_time, quiet_start, quiet_end):
            reasons.append(f"处于勿扰时段（{quiet_start:%H:%M}-{quiet_end:%H:%M}）")
        if not channel_can_proactive:
            # 调用方能给精确原因就用它。原来这里只有一句
            # 「需账号权限探测通过」，用户会去找一个不存在的平台权限。
            reasons.append(
                channel_proactive_reason or "当前渠道不支持主动投递"
            )
        sent_today = await self._count_sent_today(subject_id, now, tz=tz)
        if sent_today >= daily_limit:
            reasons.append(f"今日主动联系已达上限（{sent_today}/{daily_limit}）")
        return GateDecision(allowed=not reasons, reasons=reasons)

    async def _count_sent_today(
        self, subject_id: str, now: datetime, *, tz: tzinfo | None = None
    ) -> int:
        # "今天"必须是**用户当地**的今天。按 UTC 划分会让跨时区用户的
        # 每日限额在错误时刻重置（例如东八区早上 8 点重置）。
        local_now = now.astimezone(tz) if tz is not None else now
        start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        count = (
            await self._session.execute(
                select(func.count(ProactiveOpportunity.id)).where(
                    ProactiveOpportunity.actor_id == self._actor_id,
                    ProactiveOpportunity.subject_id == subject_id,
                    ProactiveOpportunity.state == "sent",
                    # 按**实际送达时间**计日，不是创建时间。
                    # 23:50 创建、00:10 发送的机会不该占掉前一天的额度。
                    ProactiveOpportunity.sent_at.is_not(None),
                    ProactiveOpportunity.sent_at >= start,
                )
            )
        ).scalar_one()
        return int(count or 0)

    async def mark(
        self,
        opportunity_id: str,
        *,
        state: str,
        reason: str | None = None,
        operation_id: str | None = None,
        delivery_state: str | None = None,
    ) -> None:
        """结算一条机会。

        ``operation_id`` / ``delivery_state`` 是 0027 迁移加的结算字段，之前
        一直是空的：投递失败时只写 ``state`` 和一句文案，事后既查不到"是哪
        一次投递"，也分不清"确定没发"和"可能已经发了"。这两个字段在**失败
        路径**上比成功路径上更重要——成功有回执可查，失败时至少还能对上同一
        轮那条 warning 日志。

        ``operation_id`` 是**本地** operation 行 ID（`DeliveryService` 新建的
        那一条），不是平台侧幂等键：onebot/qqbot/qq 的 ``connector.send`` 都
        不把它透传给平台，平台也无从按它去重或对账。

        ``uncertain`` 与 ``failed`` 是两件事：前者是"平台可能已经收下，结果
        未知，等对账"，后者是"确定没发出去"。两者都**不能回头再发**（发消息
        撤不回），但报给运维的话必须说清是哪一种。

        ``operation_id`` **不保证本地有对应行**：回执写库失败时，那次投递的
        operation / 回执会随 SAVEPOINT 回滚，这里记下的只是本地 operation ID
        的残留。本地查不到对应记录，它只能和同一轮那条 warning
        （``operation=``）对上；**不能**用它向平台去重/对账，也**不代表现在有
        可用的对账**。
        所以这两列是**审计线索**，不是外键——读的一方必须容忍查不到 operation
        （见 `ling.kernel.proactive.dispatch` 的「已知限制」）。
        """
        allowed = {"candidate", "sent", "rejected", "expired", "failed", "uncertain", "continued"}
        if state not in allowed:
            raise ValueError(f"未知机会状态: {state}")
        row = await self._session.get(ProactiveOpportunity, opportunity_id)
        if row is None:
            raise KeyError(opportunity_id)
        row.state = state
        # 只有真正送到才记送达时间；"标记发送"却没发出时也该留空，
        # 否则限额会算错（详见 0024 迁移说明）。
        if state == "sent" and row.sent_at is None:
            row.sent_at = datetime.now(UTC)
        if reason:
            row.rejected_reason = reason[:500]
        # 结算字段按列宽截断：宁可截断也不能让"记一笔结算"自己抛异常，
        # 那会把一轮投递的回滚范围放大。
        if operation_id:
            row.delivery_operation_id = operation_id[:64]
        if delivery_state:
            row.delivery_state = delivery_state[:32]
        await self._session.flush()

    async def set_draft(
        self,
        opportunity_id: str,
        *,
        text: str,
        output_modality: str = "text",
    ) -> None:
        """写入生成好的开场白。

        单独一个方法而不是塞进 `mark`：草稿和状态是两件事，
        混在一起会让"生成好了但还没发"和"发过了"难以区分。
        """
        row = await self._session.get(ProactiveOpportunity, opportunity_id)
        if row is None:
            raise KeyError(opportunity_id)
        if output_modality not in {"text", "voice"}:
            raise ValueError("主动草稿表达形态无效")
        row.draft_text = text[:2000]
        row.output_modality = output_modality
        await self._session.flush()

    async def collect_candidates(
        self, *, now: datetime | None = None, additional: Sequence[Candidate] = (),
    ) -> dict:
        """从可追溯事件收集主动候选。**只登记，不发送。**

        这里没有 "shadow" 参数：收集这一步本来就只有一种行为——把候选
        写进库里（`state=candidate`），从不发消息。真正的发送开关是
        `DialoguePolicy.proactive_delivery_enabled`（在 `dispatch` 里）。
        之前那个 `shadow` 只被原样放进返回值、不参与任何逻辑，用户改它
        毫无作用，还会让人以为"关着影子模式就会发"。

        返回统计，便于 worker 日志与运维观察。
        """
        from ling.domains.proactive.sources import CausalSource, dedupe_key_for

        now = now or utcnow()
        source = CausalSource(self._session, actor_id=self._actor_id)
        candidates = await source.collect(now=now)
        candidates.extend(additional)

        created = 0
        skipped_duplicate = 0
        skipped_not_due = 0
        for candidate in candidates:
            if candidate.not_before > now:
                # 还没到该说的时候：不登记，避免占着候选位
                skipped_not_due += 1
                continue
            if candidate.related_memory_id:
                await self._session.execute(select(Subject.id).where(
                    Subject.id == candidate.subject_id,
                ).with_for_update())
                queued = await self._session.scalar(select(ProactiveOpportunity.id).where(
                    ProactiveOpportunity.actor_id == self._actor_id,
                    ProactiveOpportunity.subject_id == candidate.subject_id,
                    ProactiveOpportunity.related_memory_id == candidate.related_memory_id,
                    ProactiveOpportunity.target_window_id == candidate.target_window_id,
                    ProactiveOpportunity.state.in_(("candidate", "drafting", "bound_candidate", "dispatching")),
                    ProactiveOpportunity.expires_at > now,
                ).limit(1))
                if queued is not None:
                    skipped_duplicate += 1
                    continue
            row = await self.propose(
                subject_id=candidate.subject_id,
                kind=candidate.reason_code,
                reason=candidate.reason,
                source_event_id=candidate.source_event_id,
                dedupe_key=dedupe_key_for(candidate),
                reason_code=candidate.reason_code,
                not_before=candidate.not_before,
                best_until=candidate.best_until,
                visibility=candidate.visibility,
                reply_expected=candidate.reply_expected,
                channel_hint=candidate.channel_hint,
                related_memory_id=candidate.related_memory_id,
                target_window_id=candidate.target_window_id,
                source_consent_revision=candidate.source_consent_revision,
                source_target_fingerprint=candidate.source_target_fingerprint,
                draft_text=candidate.draft_text,
            )
            if row is None:
                skipped_duplicate += 1
            else:
                created += 1
        return {
            "collected": len(candidates),
            "created": created,
            "skipped_duplicate": skipped_duplicate,
            "skipped_not_due": skipped_not_due,
        }

    async def expire_stale(self, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        rows = list(
            (
                await self._session.execute(
                    select(ProactiveOpportunity).where(
                        ProactiveOpportunity.state.in_(("candidate", "drafting", "bound_candidate")),
                        ProactiveOpportunity.expires_at <= now,
                    )
                )
            ).scalars()
        )
        for row in rows:
            row.state = "expired"
            row.rejected_reason = "机会已过期（时效性）"
        await self._session.flush()
        return len(rows)

    async def pending(
        self, subject_id: str | None = None,
        *, source_visible: Callable[[ProactiveOpportunity], Awaitable[bool]] | None = None,
        operator: bool = False,
    ) -> list[OpportunityView]:
        from ling.domains.proactive.sources import REASON_SCHEDULE_CONTACT, private_followup

        # The private schedule is shown only in the owner timeline. Neither its
        # rationale nor an unsent message belongs in the recipient's dashboard.
        stmt = select(ProactiveOpportunity, ProactiveDraftBinding.state).outerjoin(
            ProactiveDraftBinding, ProactiveDraftBinding.opportunity_id == ProactiveOpportunity.id
        ).where(
            ProactiveOpportunity.actor_id == self._actor_id,
            ProactiveOpportunity.state.in_(("candidate", "drafting", "bound_candidate")),
            ProactiveOpportunity.reason_code.is_distinct_from(REASON_SCHEDULE_CONTACT),
        )
        if subject_id:
            stmt = stmt.where(ProactiveOpportunity.subject_id == subject_id)
        if not operator:
            stmt = stmt.where(ProactiveOpportunity.visibility.in_(("subject_private", "public")))
        rows = (await self._session.execute(stmt)).all()
        pending = []
        for row, state in rows:
            if (row.related_memory_id or private_followup(row)) and (
                row.expires_at <= utcnow() or source_visible is None or not await source_visible(row)
            ):
                continue
            pending.append(self._view(row, draft_state=state))
        return pending

    @staticmethod
    def _view(row: ProactiveOpportunity, *, draft_state: str | None = None) -> OpportunityView:
        from ling.domains.proactive.sources import CONTACT_DEFERRED, private_followup

        expires = row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        # not_before also schedules retries, holds and the initial handoff.
        reconsider_at = None
        if (
            row.state == "candidate" and draft_state is None and row.draft_text is None
            and not row.delivery_operation_id and private_followup(row)
            and row.last_gate_allowed is False and row.last_gate_reasons == [CONTACT_DEFERRED]
            and row.last_gate_at and row.not_before and row.last_gate_at < row.not_before < expires
        ):
            reconsider_at = row.not_before
        return OpportunityView(
            opportunity_id=row.id,
            subject_id=row.subject_id,
            kind=row.kind,
            reason=row.reason,
            state="candidate" if row.state in {"drafting", "bound_candidate"} else row.state,
            expires_at=expires,
            draft_text=row.draft_text,
            output_modality=row.output_modality,
            visibility=row.visibility,
            draft_state=draft_state,
            reconsider_at=reconsider_at,
            draft_origin=("bound" if draft_state == "ready" else "unknown")
            if row.draft_text is not None else None,
        )


def _in_quiet_hours(now: time, start: time, end: time) -> bool:
    if start <= end:
        return start <= now < end
    # 跨午夜，例如 23:00 → 08:00
    return now >= start or now < end


def record_hesitated_unsent_draft(
    *,
    data_dir: object,
    subject_id: str,
    is_group: bool,
    text: str,
    reason_unsent: str,
    purge_open: bool,
    now: datetime | None = None,
    ttl_hours: int = 12,
):  # noqa: ANN201 - 返回 UnsentDraft | None
    """主动消息放弃发送时记录私聊未发草稿（群聊或 purge_open=True 严禁写入，fail-safe）。"""
    import logging
    from pathlib import Path
    from uuid import uuid4

    from ling.domains.proactive.unsent_drafts import (
        UNSENT_DRAFTS_FILENAME,
        UnsentDraft,
        UnsentDraftStore,
    )
    from ling.infra.json_store import as_utc

    if is_group or purge_open:
        return None
    clean_subject = (subject_id or "").strip()
    clean_text = (text or "").strip()
    if not clean_subject or not clean_text:
        return None

    try:
        current = as_utc(now or datetime.now(UTC))
        hours = max(1, min(int(ttl_hours), 24))
        draft = UnsentDraft(
            draft_id=f"draft_{uuid4().hex[:12]}",
            subject_id=clean_subject,
            text=clean_text[:300],
            reason_unsent=(reason_unsent or "暂时没发出去").strip()[:120],
            created_at=current,
            expires_at=current + timedelta(hours=hours),
        )
        store = UnsentDraftStore(Path(str(data_dir)) / UNSENT_DRAFTS_FILENAME)
        store.add_draft(draft, now=current)
        return draft
    except Exception as exc:  # noqa: BLE001 - 草稿落盘失败不阻断主动消息调度
        logging.getLogger("ling.domains.proactive.service").debug(
            "未发草稿记录失败 subject=%s type=%s",
            clean_subject,
            type(exc).__name__,
        )
        return None
