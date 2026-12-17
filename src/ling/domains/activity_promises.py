"""Transactional completion promises shared by delivery, activity, and memory.
No model or network calls: the caller owns the transaction. When completion and
recognition race, both paths settle the same unique (activity, window) promise.
"""
from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.activity_sources import source_current
from ling.domains.conversation.service import completed_actor_message
from ling.domains.evidence import EvidenceKind, activity_evidence_kind
from ling.domains.intent.self_source import source_visibility
from ling.domains.intent.service import IntentService
from ling.domains.proactive.binding import target_fingerprint
from ling.infra.models import ActivityCompletionNotice as Notice
from ling.infra.models import ActivityRow, IntentRow, Message, OutboxEvent, Window
from ling.infra.security import new_id

RECOGNIZE = "activity.notice.recognize"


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


async def delivered_source(db, *, message_id, actor):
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
    source = await delivered_source(db, message_id=message_id, actor=actor)
    if not source:
        return
    from ling.domains import result_notices

    message, window = source
    if await result_notices.offer(db, message):
        # Do not also attach the same utterance to an unrelated foreground activity.
        return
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


async def candidates_for(db, actor, window, ids, *, lock=False):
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


def _observed(row):
    return (
        row.state == "completed"
        and row.origin == "tool_receipt"
        and activity_evidence_kind(row) == EvidenceKind.observed
    )


async def available(db, *, notice, actor, window_id, subject_id):
    if not notice or notice.cancelled_at or (notice.window_id, notice.subject_id) != (window_id, subject_id):
        return False
    source = await delivered_source(db, message_id=notice.message_id, actor=actor)
    if not source or (source[1].id, source[1].subject_id) != (window_id, subject_id):
        return False
    if target_fingerprint(source[1]) != notice.target_fingerprint:
        return False
    rows = await candidates_for(db, actor, source[1], [notice.activity_id])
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


async def register(db, row, window, message, recipient):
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
