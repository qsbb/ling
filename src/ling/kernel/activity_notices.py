"""完成通知只带原会话里已经说过的承诺。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.activity.service import InvalidTransition
from ling.domains.activity_sources import source_current
from ling.domains.conversation.service import completed_actor_message
from ling.domains.evidence import EvidenceKind, activity_evidence_kind
from ling.domains.intent.self_source import source_visibility
from ling.domains.intent.service import IntentService
from ling.domains.proactive.binding import target_fingerprint
from ling.infra.models import ActivityCompletionNotice as Notice
from ling.infra.models import ActivityRow, IdempotencyKey, IntentRow, Message, OutboxEvent, Window
from ling.infra.security import new_id

RECOGNIZE = "activity.notice.recognize"
QUESTION = (
    "这是你已送达的发言。你在这句话里明确答应过哪件事做完会通知对方？"
    "从活动里选出原本指的 ID；仅感兴趣、没有答应或指向不清时留空。"
    '返回 {"activity_ids": [...]}。'
)


def _visible(actor, window):
    return (
        select(ActivityRow)
        .join(IntentRow, IntentRow.id == ActivityRow.intent_id)
        .where(
            ActivityRow.actor_id == actor,
            IntentRow.actor_id == actor,
            or_(
                and_(
                    ActivityRow.visibility.in_(("subject_private", "window_private", "public")),
                    IntentRow.window_id == window.id,
                    IntentRow.subject_id == window.subject_id,
                ),
                and_(
                    ActivityRow.visibility == "public",
                    IntentRow.visibility == "public",
                    IntentRow.window_id.is_(None),
                    IntentRow.subject_id.is_(None),
                ),
            ),
        )
    )


async def _source(db, *, message_id, actor):
    pair = (
        await db.execute(
            select(Message, Window)
            .join(Window, Window.id == Message.window_id)
            .where(
                Message.id == message_id,
                Message.delivery_confirmed_at.is_not(None),
                Message.recovery_record_only.is_(False),
                completed_actor_message(),
                Window.actor_id == actor,
                Window.archived.is_(False),
                Window.visibility.in_(("subject_private", "window_private")),
            )
        )
    ).one_or_none()
    return pair if pair and pair[0].text.strip() else None


async def offer(db, *, actor, message_id):
    source = await _source(db, message_id=message_id, actor=actor)
    if not source:
        return
    _, window = source
    ids = list(
        await db.scalars(
            _visible(actor, window)
            .with_only_columns(ActivityRow.id)
            .where(
                ActivityRow.state.in_(("proposed", "running", "paused")),
            )
        )
    )
    if ids:
        db.add(
            OutboxEvent(
                id=new_id("out"),
                topic=RECOGNIZE,
                subject_id=window.subject_id,
                payload={
                    "message_id": message_id,
                    "activity_ids": ids,
                    "recipient": target_fingerprint(window),
                },
            )
        )


async def _candidates(db, actor, window, ids, *, lock=False):
    query = (
        _visible(actor, window)
        .add_columns(IntentRow)
        .where(ActivityRow.id.in_(ids))
        .order_by(ActivityRow.id)
    )
    if lock:
        query = query.with_for_update(of=ActivityRow)
    found = {}
    for activity, intent in await db.execute(query):
        if not await source_current(db, activity):
            continue
        if intent.source_kind == "self" and not await source_visibility(
            db,
            actor=actor,
            ref=intent.source_ref or "",
            window_id=window.id,
            subject_id=window.subject_id,
            kind="reach_out",
        ):
            continue
        found[activity.id] = (activity, intent.goal)
    return found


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
        source = await _source(db, message_id=message_id, actor=actor)
        if not source or target_fingerprint(source[1]) != recipient:
            return
        message, window = source
        candidates = await _candidates(db, actor, window, activity_ids)
        if not candidates:
            return
        data = {
            "已送达的发言": message.text,
            "活动": [{"id": k, "目标": v} for k, (_, v) in candidates.items()],
        }
        existing = {n.id: n.activity_id for n in await db.scalars(select(Notice).where(
            Notice.activity_id.in_(candidates), Notice.window_id == window.id, Notice.subject_id == window.subject_id,
            Notice.target_fingerprint == recipient, Notice.cancelled_at.is_(None),
        )) if await _source(db, message_id=n.message_id, actor=actor)}
        prompt = QUESTION
        if existing:
            data["本会话已有完成通知"] = existing
            data["发言送达时间"] = message.delivery_confirmed_at.isoformat()
            prompt += ('仅当这条已送达发言本身明确取消或改期已有通知时，另填 changes 数组：'
                       '每项用 notice_id 和 cancel:true 或 not_before（带时区的 ISO 时间）；'
                       '没有明确变更就留空。改变通知不改变工作。')
    verdict = await _decision(settings, router, prompt, data)
    if not isinstance(verdict.get("activity_ids"), list):
        raise RuntimeError("活动承诺识别未返回选择")
    selected = sorted(
        {i for i in verdict["activity_ids"] if isinstance(i, str) and i in candidates}
    )
    async with session_scope() as db:
        source = await _source(db, message_id=message_id, actor=actor)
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
                approved = await _candidates(db, actor, window, [existing[nid]], lock=True)
                if existing[nid] not in approved:
                    continue
                n = await db.get(Notice, nid, with_for_update=True)
                if (not n or n.window_id != window.id or n.target_fingerprint != recipient
                        or not await _source(db, message_id=n.message_id, actor=actor)):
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
        rows = await _candidates(db, actor, window, selected, lock=True)
        for row, _ in rows.values():
            await db.execute(
                insert(Notice)
                .values(
                    id=new_id("notice"),
                    message_id=message.id,
                    target_fingerprint=recipient,
                    activity_id=row.id,
                    window_id=window.id,
                    subject_id=window.subject_id,
                )
                .on_conflict_do_nothing(index_elements=[Notice.activity_id, Notice.window_id])
            )
            await on_completion(db, row)


def _observed(row):
    return (
        row.state == "completed"
        and row.origin == "tool_receipt"
        and activity_evidence_kind(row) == EvidenceKind.observed
    )


async def available(db, *, notice, actor, window_id, subject_id):
    if not notice or notice.cancelled_at or (notice.window_id, notice.subject_id) != (window_id, subject_id):
        return False
    source = await _source(db, message_id=notice.message_id, actor=actor)
    if not source or (source[1].id, source[1].subject_id) != (window_id, subject_id):
        return False
    if target_fingerprint(source[1]) != notice.target_fingerprint:
        return False
    rows = await _candidates(db, actor, source[1], [notice.activity_id])
    return notice.activity_id in rows and _observed(rows[notice.activity_id][0])


async def on_completion(db, row):
    """Settle the verified fact first, whether or not anyone was promised a message."""
    from ling.domains.memory.self_timeline import SelfTimelineService
    await SelfTimelineService(db, actor_id=row.actor_id).record_completed_activity(row.id)
    if not row.intent_id or not _observed(row):
        return
    for notice in await db.scalars(select(Notice).where(Notice.activity_id == row.id)):
        if not await available(
            db,
            notice=notice,
            actor=row.actor_id,
            window_id=notice.window_id,
            subject_id=notice.subject_id,
        ):
            continue
        message = await db.get(Message, notice.message_id)
        await IntentService(db, actor_id=row.actor_id).propose(
            kind="reach_out",
            source_kind="activity",
            source_ref=f"notice:{notice.id}",
            not_before=notice.not_before,
            subject_id=notice.subject_id,
            window_id=notice.window_id,
            visibility="window_private",
            goal=f"当时你说：{message.text[:500]}。你答应通知的那件事刚刚做完了，告诉原来的人。",
        )
