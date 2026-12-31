"""实际处理输入前结束实睡。轻唤只观察外界刺激，不把任何窗口的内容带入身体。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.agenda.timeline import boundary_view
from ling.domains.delivery_keys import digest
from ling.domains.presence.availability import rest
from ling.domains.presence.body import Body
from ling.domains.work.service import serialize
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, OutboxEvent, utcnow
from ling.infra.security import new_id
from ling.kernel.behavior import request_behavior
from ling.kernel.solitude import config
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig

Reaction = Literal["awake", "asleep", "stirred", "unknown", "stale"]
_STIMULUS = "sleep.stimulus"


@dataclass(frozen=True)
class Wake:
    bedtime: str | None

    async def finish_choice(self, db: AsyncSession) -> None:
        """选话完毕后随轮次一同提交。已开始的轮次继续占用注意力。"""
        if self.bedtime:
            await db.execute(update(OutboxEvent).where(
                OutboxEvent.id == self.bedtime, OutboxEvent.state == "pending",
            ).values(available_at=utcnow()))


async def interrupt_sleep(
    db: AsyncSession, *, actor: str, cfg: EffectiveConfig, now: datetime, generation: int,
    reason: Literal["immediate", "call", "gentle"], is_group: bool = False,
) -> Wake | None:
    """调用方在角色锁内核对来源和接收资格。只结束这一次实睡，不访问其他消息。"""
    from ling.kernel.simulated_life import offer_bedtime

    state = await rest(db, actor, now)
    if state.mode != "sleep" or state.generation != generation:
        return None
    if not await Body(db, actor, cfg.persona_id, cfg.life).interrupt(now, generation, wake_reason=reason):
        return None
    plan = await boundary_view(db, actor_id=actor, now=now)
    if not plan.sleep:
        return Wake(None)
    available_at = now
    if reason == "immediate":
        from ling.kernel.autonomy import GROUP_PROFILE, PRIVATE_PROFILE

        # 选话前尚无 Turn。按既有模型租期留出这次选择，进程异常退出也不丢续睡机会。
        available_at += cfg.model_lease(GROUP_PROFILE if is_group else PRIVATE_PROFILE)
    return Wake(await offer_bedtime(
        db, actor, plan.sleep, now, after=generation + 1, available_at=available_at,
    ))


async def gentle_wake(
    settings: Settings, router: ModelRouter, *, actor: str, generation: int, stimulus: str,
    reason: Literal["call", "gentle"], stimulus_id: str | None = None,
    recheck: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> Reaction:
    """同一刺激只观察一次。推理期间没有数据库锁，落地前重验来源与身体。"""
    key = digest([actor, reason, generation, stimulus_id])
    async with session_scope() as db:
        await serialize(db, actor)
        if recheck:
            await recheck(db)
        record = await db.scalar(select(IdempotencyKey).where(
            IdempotencyKey.scope == _STIMULUS, IdempotencyKey.key == key,
        ))
        if record:
            return cast(Reaction, record.result_ref or "unknown")
        now = utcnow()
        before = await rest(db, actor, now)
        if before.mode != "sleep" or generation != before.generation:
            return "stale"
        cfg = await config(db, settings)
        stage = await Body(db, actor, cfg.persona_id, cfg.life).sleep_stage(now)
        record = IdempotencyKey(id=new_id("idem"), scope=_STIMULUS, key=key)
        db.add(record)

    observed = await request_behavior(
        router, cfg, require_stop=True,
        prompt=(
            "作为模拟世界的观察者，判断睡着的人对这一次实际到达的刺激有什么反应。"
            "睡眠阶段只是线索，不决定能否醒来。只描述身体反应，不决定她是否查看消息、接听或开口。"
            '只返回一个 JSON 对象 {"reaction":"awake"}。reaction 可选 awake（醒来）、'
            "asleep（没有察觉）、stirred（短暂受扰但仍睡着）、unknown（无法判断）。"
        ),
        observation={"刺激": stimulus, "刺激前的睡眠阶段": stage or "未知"},
    )
    value = observed.get("reaction")
    reaction: Reaction = cast(Reaction, value) if value in ("awake", "asleep", "stirred") else "unknown"
    async with session_scope() as db:
        await serialize(db, actor)
        if recheck:
            await recheck(db)
        current = await config(db, settings)
        now = utcnow()
        after = await rest(db, actor, now)
        stale = after != before or current.persona_id != cfg.persona_id or current.revision != cfg.revision
        if stale or (reaction == "awake" and not await interrupt_sleep(
            db, actor=actor, cfg=current, now=now, generation=generation, reason=reason,
        )):
            reaction = "stale"
        saved = await db.get_one(IdempotencyKey, record.id)
        saved.result_ref = reaction
        return reaction
