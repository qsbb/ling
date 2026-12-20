"""Offer a delivered reply for recognition in the receipt transaction.

A work origin takes precedence over foreground activities. Only enqueue
candidates here. Consumers must recheck sources, recipient and permission.
"""

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.conversation.context_sources import (
    completed_actor_message,
    delivered_reply,
    visible_to_model,
)
from ling.domains.delivery_keys import digest, target_fingerprint
from ling.infra.models import (
    ActivityRow,
    IdempotencyKey,
    IntentRow,
    Message,
    OutboxEvent,
    Window,
    WorkRow,
)
from ling.infra.security import new_id

WORK_TOPIC = "work.notice.recognize"
WORK_SCOPE = "work.notice.origin"
RECOGNIZE = "activity.notice.recognize"


def visible_activities(actor, window):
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
    message, window = source
    if await offer_work(db, message):
        # Do not also attach the same utterance to an unrelated foreground activity.
        return
    ids = list(
        await db.scalars(
            visible_activities(actor, window)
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


async def work_source(db, message_id, actor):
    return (
        await db.execute(
            select(Message, Window)
            .join(Window, Window.id == Message.window_id)
            .where(
                Message.id == message_id,
                Message.state == "completed",
                Message.turn_id.is_not(None),
                Message.text != "",
                Message.output_modality == "text",
                Window.actor_id == actor,
                Window.visibility.in_(("subject_private", "window_private")),
                Window.archived.is_(False),
                delivered_reply(),
                visible_to_model(),
            )
        )
    ).one_or_none()


async def offer_work(db, message) -> bool:
    prefix = f"{message.turn_id}:{message.attempt}:"
    origins = await db.execute(
        select(IdempotencyKey.key, IdempotencyKey.result_ref)
        .where(
            IdempotencyKey.scope == WORK_SCOPE,
            IdempotencyKey.key.startswith(prefix, autoescape=True),
        )
        .limit(9)
    )
    rows = origins.all()
    # A single utterance about multiple open items is ambiguous. Never guess by similarity.
    if len(rows) != 1:
        return bool(rows)
    key, original = rows[0]
    wid, revision = key.removeprefix(prefix).split(":")
    w = await db.get(WorkRow, wid)
    if not w or w.window_id != message.window_id or str(w.revision) != revision:
        return True
    if not await work_source(db, message.id, w.actor_id):
        return True
    window = await db.get(Window, w.window_id)
    await db.execute(
        insert(OutboxEvent)
        .values(
            id="promise_" + digest([message.id, key])[:48],
            topic=WORK_TOPIC,
            subject_id=w.subject_id,
            payload={
                "work": wid,
                "revision": w.revision,
                "message": message.id,
                "original": original,
                "target": target_fingerprint(window),
                "mode": w.delivery["mode"],
                "digest": digest(message.text),
            },
        )
        .on_conflict_do_nothing(index_elements=[OutboxEvent.id])
    )
    return True
