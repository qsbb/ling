"""因果候选：只从**可追溯的事件**产生主动机会。

**为什么必须有来源**：没有来源的"关心"就是随机打扰。路线图的原话是
「单纯『到八点了』只触发检查，不能生成问候内容」。

所以这个模块的产出规则很窄——只认三类可追溯事件：

1. **承诺将到期**：用户明确说过的时间点（有 commitment id）
2. **刚完成有证据的活动，且与某人相关**（有 activity id + 完成证据）
3. **用户说过"改天告诉我"类的话**（有待关心线索）

其余一律不产生候选。天气变化、整点、随机想念都**不在这里**——
它们要么没有来源，要么没有"值得此刻说"的理由。

## 影子模式

`SHADOW` 下只记录候选、不发消息。先验证候选质量，
再决定要不要开真发送。一上来就发会立刻变成定时骚扰。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, or_
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import ProactiveOpportunity
from ling.ports.agenda import REASON_SCHEDULE_CONTACT as REASON_SCHEDULE_CONTACT

# 结构化原因码。与给用户看的文案分开：
# 文案可以变，原因码要能统计"哪类主动最常被忽略"。
REASON_COMMITMENT_DUE = "commitment_due"
REASON_ACTIVITY_DONE = "activity_done"
REASON_USER_ASKED_LATER = "user_asked_later"
# 意图队列到期。她之前决定"稍后再提"的事到点了。
# 与 user_asked_later 分开：那个是**用户**要求的稍后，这个是**她自己**的念头。
REASON_INTENT_DUE = "intent_due"
RECONSIDER_AT_DUE = (REASON_ACTIVITY_DONE, REASON_SCHEDULE_CONTACT)
# Existing opportunities persist this exact outcome in last_gate_reasons.
# A delivery pause or an unavailable model must never be mistaken for a choice.
CONTACT_DEFERRED = "角色选择稍后再考虑联系"
CONTACT_DECLINED = "角色选择这次不联系"
CONTACT_TOPIC_BLOCKED = "用户已设定话题边界"


def private_followup(row: ProactiveOpportunity) -> bool:
    """A personal wish from chat or its activity. Excludes notices and pre-authorized links."""
    return bool(
        row.reason_code == REASON_INTENT_DUE and row.kind == "reach_out"
        and row.target_window_id and row.source_consent_revision is not None
        and (row.source_event_id or "").startswith("intent:")
    )


REASON_CODES = (
    REASON_COMMITMENT_DUE,
    REASON_ACTIVITY_DONE,
    REASON_USER_ASKED_LATER,
    REASON_INTENT_DUE,
    REASON_SCHEDULE_CONTACT,
)

# 生活分享默认expect不期待回应：不能因为没人回就追问
REPLY_EXPECTED_BY_REASON = {
    REASON_COMMITMENT_DUE: True,
    REASON_ACTIVITY_DONE: False,
    REASON_USER_ASKED_LATER: True,
    # 自己的念头到期不等于要求对方回信——问了没回不该追问。
    REASON_INTENT_DUE: False,
    REASON_SCHEDULE_CONTACT: False,
}


@dataclass(frozen=True)
class Candidate:
    """一个待裁决的主动机会。"""

    subject_id: str
    reason_code: str
    source_event_id: str
    # 给用户看的文案（只有过了社交裁决才会用到）
    reason: str
    not_before: datetime
    best_until: datetime
    visibility: str = "subject_private"
    channel_hint: str | None = None
    # 是否期待对方回应。默认按原因码推导：
    # 用户要求的提醒期待回应，生活分享不期待（不能因为没人回就追问）
    reply_expected: bool = False
    related_memory_id: str | None = None
    target_window_id: str | None = None
    source_consent_revision: int | None = None
    source_target_fingerprint: str | None = None
    draft_text: str | None = None


def dedupe_key_for(candidate: Candidate) -> str:
    """同源同类型只允许一条。

    不带时间戳——带上的话每次扫描都会生成新键，去重就形同虚设。
    """
    return f"{candidate.subject_id}:{candidate.reason_code}:{candidate.source_event_id}"


def optional_contact() -> ColumnElement[bool]:
    """旧承诺的候选仍可供查询，只有约定时钟能真正投递它。"""
    return or_(
        ProactiveOpportunity.reason_code.is_distinct_from(REASON_COMMITMENT_DUE),
        ProactiveOpportunity.source_event_id.is_(None),
        ~ProactiveOpportunity.source_event_id.startswith("commitment:"),
    )


class CausalSource:
    """从可追溯事件收集候选。**只读**，不写库。"""

    def __init__(self, session: AsyncSession, *, actor_id: str) -> None:
        self._session = session
        self._actor_id = actor_id

    async def collect(self, *, now: datetime | None = None) -> list[Candidate]:
        now = now or datetime.now(UTC)
        out: list[Candidate] = []
        out.extend(await self._commitments_due(now))
        return out

    async def _commitments_due(self, now: datetime) -> list[Candidate]:
        """承诺将到期：用户明确说过的时间点。

        这是唯一一类**用户主动要求过**的主动联系，
        所以优先级最高、且确实期待回应。
        """
        from ling.domains.goals.service import GoalsService

        goals = GoalsService(self._session, actor_id=self._actor_id)
        due = await goals.due_commitments(now=now)
        out: list[Candidate] = []
        for commitment in due:
            if commitment.conversation_source or commitment.duration_minutes is not None:
                # Explicit events and reminders have a dedicated due task.
                continue
            out.append(
                Candidate(
                    subject_id=commitment.subject_id,
                    reason_code=REASON_COMMITMENT_DUE,
                    source_event_id=f"commitment:{commitment.commitment_id}",
                    reason=f"你之前让我提醒：{commitment.text}",
                    not_before=now,
                    best_until=now + timedelta(hours=6),
                    reply_expected=REPLY_EXPECTED_BY_REASON[REASON_COMMITMENT_DUE],
                )
            )
        return out

__all__ = [
    "REASON_ACTIVITY_DONE",
    "REASON_CODES",
    "REASON_COMMITMENT_DUE",
    "REASON_SCHEDULE_CONTACT",
    "RECONSIDER_AT_DUE",
    "REASON_USER_ASKED_LATER",
    "REPLY_EXPECTED_BY_REASON",
    "Candidate",
    "CausalSource",
    "dedupe_key_for",
]
