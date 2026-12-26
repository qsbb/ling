"""意图队列：她自己产生的「想做什么」。

## 它解决什么

「回不回」已经是选择了（`kernel/autonomy.py`），但那只覆盖**当下这一轮**。
真人还会有跨轮的念头：「等她上线要问那个事」「回头再提一句」。

没有这一层，她每轮都从零开始想，记不住自己刚才决定"稍后再说"。

到期后由 intent.tick 唯一分流；意向只记录交接，执行结果归接手方。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.intent import followup_fields
from ling.infra.models import IntentRow, utcnow
from ling.infra.security import new_id

logger = logging.getLogger(__name__)

KINDS = ("reply", "note", "act", "reach_out")
SOURCE_KINDS = ("message", "activity", "event", "self")

STATE_OPEN = "open"
STATE_CONSUMED = "consumed"
STATE_DROPPED = "dropped"
STATE_EXPIRED = "expired"

# 默认寿命：想说的话过一天还没说出口，通常就不必再说了。
DEFAULT_TTL_HOURS = 24


class IntentError(Exception):
    """意图不合法。都是**编码错误**，不是运行期故障。"""


@dataclass(frozen=True)
class IntentView:
    intent_id: str
    kind: str
    goal: str
    rationale: str | None
    source_kind: str
    source_ref: str | None
    subject_id: str | None
    window_id: str | None
    visibility: str
    not_before: datetime | None
    expires_at: datetime | None
    followup_sources: tuple[str, ...] | None = None


class IntentService:
    """意图的唯一写入方。"""

    def __init__(self, session: AsyncSession, *, actor_id: str) -> None:
        self._session = session
        self._actor_id = actor_id

    async def propose(
        self,
        *,
        goal: str,
        source_kind: str,
        source_ref: str,
        rationale: str | None = None,
        subject_id: str | None = None,
        window_id: str | None = None,
        kind: str = "reach_out",
        not_before: datetime | None = None,
        expires_at: datetime | None = None,
        confidence: float = 0.5,
        visibility: str = "subject_private",
        origin: str = "model_inference",
        dedupe_key: str | None = None,
        followup_sources: tuple[str, ...] = (),
    ) -> IntentView | None:
        """登记一个念头。重复（同 dedupe_key）返回 ``None``，不报错。

        **没有 source_ref 直接拒绝**——这条不是风格要求，是防假自主的
        最后一道闸：说不出"为什么会想到这个"的意图不允许存在。
        """
        if not (source_ref or "").strip():
            raise IntentError(
                "意图必须引用具体来源（source_ref）；没有来源的念头是凭空打扰"
            )
        if source_kind not in SOURCE_KINDS:
            raise IntentError(f"未知来源类型: {source_kind}")
        if kind not in KINDS:
            raise IntentError(f"未知意图类型: {kind}")
        if not goal.strip():
            raise IntentError("意图必须有目标（goal）")

        if source_kind == "self":
            from ling.domains.intent.self_source import source_visibility

            bound = await source_visibility(self._session, actor=self._actor_id, ref=source_ref,
                                            window_id=window_id, subject_id=subject_id, kind=kind)
            if bound is None:
                raise IntentError("自己的念头缺少当前可用的来源")
            if bound != "public":
                visibility = bound if visibility != "actor_private" else visibility

        key = dedupe_key or f"{source_kind}:{source_ref}:{kind}"
        existing = (
            await self._session.execute(
                select(IntentRow).where(IntentRow.dedupe_key == key)
            )
        ).scalar_one_or_none()
        if existing is not None:
            return None

        now = utcnow()
        row = IntentRow(
            id=new_id("intent"),
            actor_id=self._actor_id,
            subject_id=subject_id,
            window_id=window_id,
            kind=kind,
            goal=goal.strip()[:2000],
            rationale=(rationale or "").strip()[:2000] or None,
            source_kind=source_kind,
            source_ref=source_ref.strip()[:128],
            followup_sources=list(followup_sources) if source_kind == "message" and kind == "reach_out" else None,
            origin=origin,
            visibility=visibility,
            state=STATE_OPEN,
            not_before=not_before or now,
            explicit_deadline=expires_at is not None,
            expires_at=expires_at or (max(now, not_before or now) + timedelta(hours=DEFAULT_TTL_HOURS)),
            confidence=max(0.0, min(1.0, confidence)),
            dedupe_key=key,
        )
        self._session.add(row)
        await self._session.flush()
        return _view(row)

    async def due(self, *, now: datetime | None = None, limit: int = 20) -> list[IntentView]:
        """到点该兑现的念头。**过期的不会出现在这里**——过期是放弃，不是延后。"""
        moment = now or utcnow()
        rows = (
            (
                await self._session.execute(
                    select(IntentRow)
                    .where(
                        IntentRow.actor_id == self._actor_id,
                        IntentRow.state == STATE_OPEN,
                        IntentRow.not_before <= moment,
                        IntentRow.expires_at > moment,
                    )
                    .order_by(IntentRow.not_before)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [_view(row) for row in rows]

    async def claim_handoffs(self, *, now: datetime, limit: int = 20) -> list[IntentView]:
        rows = await self._session.scalars(select(IntentRow).where(
            IntentRow.actor_id == self._actor_id, IntentRow.state == STATE_OPEN,
            (IntentRow.not_before <= now) | (IntentRow.expires_at <= now),
        ).order_by(IntentRow.not_before, IntentRow.id).limit(limit).with_for_update(skip_locked=True))
        return [_view(row) for row in rows]

    async def handed_off(self, intent_id: str, owner_ref: str) -> None:
        row = await self._session.get(IntentRow, intent_id)
        if row is None or row.actor_id != self._actor_id or row.state != STATE_OPEN:
            raise IntentError("意向已不在待交接状态")
        row.state, row.handoff_ref = "handed_off", owner_ref
        await self._session.flush()

    async def retire_followup_topic(self, intent_id: str) -> None:
        """An obsolete private inference is not a missing handoff or a new request."""
        row = await self._session.get(IntentRow, intent_id)
        if (row and row.actor_id == self._actor_id and row.followup_sources
                and row.kind == "reach_out" and row.source_kind == "message"):
            row.goal, row.rationale = "", None


async def record_followup(
    session: AsyncSession,
    *,
    actor_id: str,
    followup: object,
    subject_id: str | None,
    window_id: str | None,
    source_ref: str,
    sources: tuple[str, ...] = (),
) -> IntentView | None:
    """把「她刚才说想稍后再提」落成一条意图。

    ``source_ref`` 必须是**具体**来源（如 ``msg:<message_id>``）。
    说不出为什么会有这个念头的，一律不产生——这是防假自主的最后一道闸。
    """
    fields = followup_fields(getattr(followup, "after_minutes", None), getattr(followup, "goal", None))
    if fields is None:
        return None
    after, goal = fields
    now = utcnow()
    result = await IntentService(session, actor_id=actor_id).propose(
        goal=goal,
        source_kind="message",
        source_ref=source_ref,
        rationale="对话中选择稍后再提" if sources else f"对话中选择稍后再提：{goal[:80]}",
        followup_sources=sources,
        subject_id=subject_id,
        window_id=window_id,
        kind="reach_out",
        not_before=now + timedelta(minutes=after),
        expires_at=now + timedelta(minutes=max(after * 4, 120)),
    )
    # 当前事务只做过 flush，外层提交和后续实际投递各有自己的结果。
    logger.info("对话跟进登记 status=%s", "flushed" if result is not None else "duplicate")
    return result


def _view(row: IntentRow) -> IntentView:
    return IntentView(
        intent_id=row.id,
        kind=row.kind,
        goal=row.goal,
        rationale=row.rationale,
        source_kind=row.source_kind,
        source_ref=row.source_ref,
        followup_sources=tuple(row.followup_sources) if row.followup_sources is not None else None,
        subject_id=row.subject_id,
        window_id=row.window_id,
        visibility=row.visibility,
        not_before=row.not_before,
        expires_at=row.expires_at,
    )


__all__ = [
    "DEFAULT_TTL_HOURS",
    "record_followup",
    "KINDS",
    "SOURCE_KINDS",
    "STATE_CONSUMED",
    "STATE_DROPPED",
    "STATE_EXPIRED",
    "STATE_OPEN",
    "IntentError",
    "IntentService",
    "IntentView",
]
