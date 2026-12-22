"""Transactional completion promises shared by delivery, activity, and memory.
No model or network calls: the caller owns the transaction. When completion and
recognition race, both paths settle the same unique (activity, window) promise.
"""
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.activity_sources import source_current
from ling.domains.conversation.service import notices
from ling.domains.delivery_keys import target_fingerprint
from ling.domains.evidence import EvidenceKind, activity_evidence_kind
from ling.domains.intent.self_source import source_visibility
from ling.domains.intent.service import IntentService
from ling.infra.models import ActivityCompletionNotice as Notice
from ling.infra.models import ActivityRow, IntentRow, Message
from ling.infra.security import new_id

RECOGNIZE = notices.RECOGNIZE
offer = notices.offer
delivered_source = notices.delivered_source


async def candidates_for(db, actor, window, ids, *, lock=False):
    query = (
        notices.visible_activities(actor, window)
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
            goal=(
                f"当时你说：{message.text[:500]}。实际记录：{(row.completion_evidence or '')[:320]}。"
                "按约向原来的人说明实际进展。检索返回条目不能证明找到了所需内容。"
            ),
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
