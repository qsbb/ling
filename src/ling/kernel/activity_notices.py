"""Interpret the actor's already delivered words; persistence never calls the model."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.activity.service import InvalidTransition
from ling.domains.activity_promises import RECOGNIZE, candidates_for, delivered_source, register
from ling.domains.proactive.binding import target_fingerprint
from ling.infra.models import ActivityCompletionNotice as Notice
from ling.infra.models import IdempotencyKey
from ling.infra.security import new_id

QUESTION = (
    "这是你已送达的发言。你在这句话里明确答应过哪件事做完会通知对方？"
    "从活动里选出原本指的 ID；仅感兴趣、没有答应或指向不清时留空。"
    '返回 {"activity_ids": [...]}。'
)


async def recognize(settings, router, *, message_id, activity_ids, recipient):
    from ling.infra.db import session_scope
    from ling.kernel.independent_activity import _decision

    actor = settings.actor_id
    async with session_scope() as db:
        recorded = select(IdempotencyKey.id).where(
            IdempotencyKey.scope == RECOGNIZE, IdempotencyKey.key == message_id
        )
        if await db.scalar(recorded):
            return
        source = await delivered_source(db, message_id=message_id, actor=actor)
        if not source or target_fingerprint(source[1]) != recipient:
            return
        message, window = source
        candidates = await candidates_for(db, actor, window, activity_ids)
        if not candidates:
            return
        data = {
            "已送达的发言": message.text,
            "活动": [{"id": k, "目标": v} for k, (_, v) in candidates.items()],
        }
        existing = {n.id: n.activity_id for n in await db.scalars(select(Notice).where(
            Notice.activity_id.in_(candidates), Notice.window_id == window.id, Notice.subject_id == window.subject_id,
            Notice.target_fingerprint == recipient, Notice.cancelled_at.is_(None),
        )) if await delivered_source(db, message_id=n.message_id, actor=actor)}
        prompt = QUESTION
        if existing:
            data["本会话已有完成通知"] = existing
            data["发言送达时间"] = message.delivery_confirmed_at.isoformat()
            prompt += ('仅当这条已送达发言本身明确取消或改期已有通知时，另填 changes 数组：'
                       '每项用 notice_id 和 cancel:true 或 not_before（带时区的 ISO 时间）；'
                       '没有明确变更就留空。改变通知不改变工作。')
    verdict = await _decision(settings, router, prompt, data, profile="dialogue.fast", persona_purpose=None)
    if not isinstance(verdict.get("activity_ids"), list):
        raise RuntimeError("活动承诺识别未返回选择")
    selected = sorted(
        {i for i in verdict["activity_ids"] if isinstance(i, str) and i in candidates}
    )
    async with session_scope() as db:
        source = await delivered_source(db, message_id=message_id, actor=actor)
        if not source or target_fingerprint(source[1]) != recipient:
            return
        message, window = source
        # A retried recognition keeps the first committed choice, including an empty choice.
        won = await db.scalar(
            insert(IdempotencyKey)
            .values(id=new_id("idem"), scope=RECOGNIZE, key=message_id, result_ref=None)
            .on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key])
            .returning(IdempotencyKey.id)
        )
        if not won:
            return
        changes = verdict.get("changes")
        if isinstance(changes, list) and existing:
            from ling.kernel.activity_continuity import move_notice
            for change in changes:
                if not isinstance(change, dict) or not isinstance(nid := change.get("notice_id"), str) or nid not in existing:
                    continue
                # Only the exact prior promise, in its still-active original audience.
                approved = await candidates_for(db, actor, window, [existing[nid]], lock=True)
                if existing[nid] not in approved:
                    continue
                n = await db.get(Notice, nid, with_for_update=True)
                if (not n or n.window_id != window.id or n.target_fingerprint != recipient
                        or not await delivered_source(db, message_id=n.message_id, actor=actor)):
                    continue
                cancel = change.get("cancel") is True
                try:
                    due = datetime.fromisoformat(change["not_before"]) if "not_before" in change else None
                    if cancel == (due is not None) or (due and (due.tzinfo is None or due <= message.delivery_confirmed_at)):
                        continue
                    # A retried, older recognition cannot supersede a later delivered amendment.
                    if n.amended_at and n.amended_at >= message.delivery_confirmed_at:
                        continue
                    await move_notice(db, approved[existing[nid]][0], nid, now=message.delivery_confirmed_at,
                                      due=due, cancel=cancel)
                except (InvalidTransition, TypeError, ValueError):
                    continue
        if not selected:
            return
        rows = await candidates_for(db, actor, window, selected, lock=True)
        for row, _ in rows.values():
            await register(db, row, window, message, recipient)
