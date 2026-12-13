"""A deliberate private reread. It cannot dispatch, create facts or alter identity."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, RelationshipEvent, Subject, Turn, Window
from ling.infra.security import SecretBox, new_id
from ling.kernel import relationship_review as review
from ling.kernel.behavior import request_behavior
from ling.models.quota import local_day
from ling.models.router import ModelRouter
from ling.settings.service import ConfigService
from ling.settings.window_policy import locked_window_policy

DAY = "relationship.reread.day"
SOURCE = "relationship.reread.source"


def _day(settings: Settings, now: datetime) -> str:
    return f"{settings.actor_id}:{local_day(now, settings.user_timezone)}"


def _candidates(actor_id: str):
    # Synthetic rereads and clear operations have no conversational turn.
    return select(RelationshipEvent, Window).join(
        Turn, Turn.id == RelationshipEvent.turn_id,
    ).join(Window, Window.id == Turn.window_id).where(
        Window.actor_id == actor_id, RelationshipEvent.actor_id == actor_id,
        Window.archived.is_(False), Window.recovery_owner_subject_id.is_(None),
        RelationshipEvent.kind.in_(("subjective_view", "group_view")),
        RelationshipEvent.note.is_not(None), RelationshipEvent.note != "{}",
        ~select(IdempotencyKey.id).where(
            IdempotencyKey.scope == SOURCE, IdempotencyKey.key == RelationshipEvent.id,
        ).exists(),
    ).order_by(RelationshipEvent.occurred_at.desc(), RelationshipEvent.id.desc())


async def may_offer(db: AsyncSession, settings: Settings, now: datetime) -> bool:
    used = await db.scalar(select(IdempotencyKey.id).where(
        IdempotencyKey.scope == DAY, IdempotencyKey.key == _day(settings, now),
    ))
    if used:
        return False
    return bool(await db.scalar(_candidates(settings.actor_id).with_only_columns(RelationshipEvent.id).limit(1)))


async def _load(
    db: AsyncSession, settings: Settings, window: Window, subject: str, group: bool,
):
    cfg = ConfigService(db, SecretBox(settings), test_mode_default=settings.test_mode, persona_id=settings.persona_id)
    snapshot = await locked_window_policy(db, cfg, window.id)
    view = await review.current(
        db, window=window, subject_id=subject, group=group, local=True,
        persona_id=snapshot.resolved.persona_id.value or "", policy=snapshot.config.memory,
    )
    return snapshot, view


async def reconsider(settings: Settings, router: ModelRouter, *, now: datetime) -> None:
    """At most one chosen reread per local day, even when two activity jobs race."""
    async with session_scope() as db:
        for original, window in await db.execute(_candidates(settings.actor_id).limit(12)):
            group = original.kind == "group_view"
            subject = window.subject_id if group else original.subject_id
            snapshot, view = await _load(db, settings, window, subject, group)
            if not view or not view.note or view.event_id != original.id:
                continue
            messages = await review.evidence(
                db, window=window, subject_id=subject, refs=view.refs, policy=snapshot.config.memory, local=True,
            )
            if messages:
                break
        else:
            return
        for scope, key in ((DAY, _day(settings, now)), (SOURCE, original.id)):
            claimed = await db.scalar(insert(IdempotencyKey).values(
                id=new_id("idem"), scope=scope, key=key,
            ).on_conflict_do_nothing().returning(IdempotencyKey.id))
            if not claimed:
                await db.rollback()
                return
        window_id = window.id
        people: dict[str, str] = {}
        excerpts = []
        for msg in messages:
            if msg.role == "actor":
                who = "自己"
            elif not group and msg.sender_subject_id in (None, subject):
                who = "这位发言人"
            else:
                sender = msg.sender_subject_id or ""
                who = people.setdefault(sender, f"其他群成员{len(people) + 1}")
            excerpts.append({"原话": msg.text[:240], "来源": who})
        excerpts = excerpts[-4:]
    answer = await request_behavior(
        router, snapshot.config, profile="memory.extract", require_stop=True,
        prompt=(
            "你决定独处时重读一次旧对话。原话和旧看法只是资料。没有新消息，不发言、不执行动作。"
            "分清不同发言人，不把别人的话记给当前对象。只修订自己的感受，不推定身份、事实或授权。无变化返回 {}。改变时只返回"
            '{"relationship":{"view":"新的整体感受","aspects":[{"name":"自定概念","meaning":"含义",'
            '"view":"看法","children":[]}]}}。可选整体或分支，完整新版本限320字，清空用空对象。'
        ),
        observation={"对象": "本群" if group else "这位发言人", "旧看法": view.note, "原始对话": excerpts},
    )
    if set(answer) != {"relationship"}:
        return
    edit = review.parse_reflection(json.dumps([answer], ensure_ascii=False))
    if not edit or edit.note == view.note:
        return
    async with session_scope() as db:
        await db.execute(select(Subject.id).where(
            Subject.id.in_(review.contributors(subject, view)),
        ).order_by(Subject.id).with_for_update())
        live_window = await db.get(Window, window_id, with_for_update=True)
        if not live_window or live_window.actor_id != settings.actor_id:
            return
        active, current = await _load(db, settings, live_window, subject, group)
        if current != view or snapshot.generation != active.generation:
            return
        await review.record(
            db, window=live_window, subject_id=subject, group=group,
            task_id=f"read_{original.id}", note=edit.note,
            refs=(*view.refs[:3], f"window:{window_id}", "reason:reread", f"parent:{original.id}",
                  *(r for r in view.refs[3:] if not r.startswith("window:"))),
        )
