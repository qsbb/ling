"""Link a spoken completion promise to its authorized work dispatch, never by title."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.conversation.service import notices, visible_to_model
from ling.domains.delivery_keys import target_fingerprint
from ling.domains.work import grants, service
from ling.infra.models import (
    IdempotencyKey,
    Message,
    Turn,
    Window,
    WorkAttempt,
    WorkEvent,
    WorkRow,
)
from ling.infra.security import new_id

TOPIC = notices.WORK_TOPIC
SCOPE = notices.WORK_SCOPE
offer = notices.offer_work
source = notices.work_source


async def mention(db, w, incoming):
    """Only a work explicitly operated on in this private turn can be the referent."""
    if (
        not incoming.turn_id
        or incoming.window_id != w.window_id
        or not w.subject_id
        or w.delivery.get("mode") not in {"deliver", "notify"}
        or w.delivery["state"] not in {"pending", "queued", "permission"}
    ):
        return
    turn = await db.get(Turn, incoming.turn_id)
    if not turn or turn.window_id != w.window_id:
        return
    key = f"{turn.id}:{turn.attempt}:{w.id}:{w.revision}"
    await db.execute(
        insert(IdempotencyKey)
        .values(
            id=new_id("idem"),
            scope=SCOPE,
            key=key,
            result_ref=incoming.id,
        )
        .on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key])
    )


async def web_reply(db, window_id, turn_id, attempt, message_id):
    prefix = f"{turn_id}:{attempt}:"
    if not await db.scalar(
        select(IdempotencyKey.id)
        .where(
            IdempotencyKey.scope == SCOPE,
            IdempotencyKey.key.startswith(prefix, autoescape=True),
        )
        .limit(1)
    ):
        return
    window = await db.get(Window, window_id)
    if window and window.channel == "web":
        message = await db.get(Message, message_id)
        if message and message.window_id == window.id:
            await offer(db, message)


async def evidence(db, w, data):
    if (
        not w
        or data["work"] != w.id
        or w.revision != data["revision"]
        or data["mode"] != w.delivery.get("mode")
        or not await service.current(db, w)
    ):
        return None
    pair = await source(db, data["message"], w.actor_id)
    if not pair:
        return None
    message, window = pair
    if (
        window.id != w.window_id
        or window.subject_id != w.subject_id
        or data["target"] != target_fingerprint(window)
        or service.digest(message.text) != data["digest"]
    ):
        return None
    origin = await db.scalar(
        select(Message.id)
        .join(IdempotencyKey, IdempotencyKey.result_ref == Message.id)
        .where(
            IdempotencyKey.scope == SCOPE,
            IdempotencyKey.key == f"{message.turn_id}:{message.attempt}:{w.id}:{w.revision}",
            Message.id == data["original"],
            Message.role == "user",
            Message.window_id == w.window_id,
            Message.turn_id == message.turn_id,
            Message.retracted_at.is_(None),
            Message.recalled_at.is_(None),
            visible_to_model(),
        )
    )
    return message if origin else None


async def acknowledge(db, w, attempt):
    """The two records reference the same exact delivery. 'Sent' is still unresolved."""
    if (
        not attempt
        or w.delivery.get("state") != "delivered"
        or attempt.state != "delivered"
        or w.delivery.get("attempt") != attempt.id
        or attempt.work_id != w.id
        or attempt.runner != "delivery"
        or attempt.revision != w.revision
        or not await grants.permission(db, w)
    ):
        return
    key = "covered:" + attempt.id
    if await db.scalar(
        select(WorkEvent.seq).where(WorkEvent.work_id == w.id, WorkEvent.command == key)
    ):
        return
    ref = attempt.package.get("ref")
    if (
        not ref
        or ref != w.delivery.get("ref")
        or ref != w.progress.get("verified")
        or ref != w.progress.get("latest")
    ):
        return
    promised = await db.scalar(
        select(WorkEvent)
        .where(
            WorkEvent.work_id == w.id,
            WorkEvent.revision == w.revision,
            WorkEvent.kind == "notice_promised",
        )
        .order_by(WorkEvent.seq.desc())
        .limit(1)
    )
    if not promised or not await evidence(db, w, promised.data):
        return
    ev = await service.artifact(db, w, ref)
    if not ev or ev.data["digest"] != attempt.package.get("digest") or not service.satisfies(w, ev):
        return
    receipt = attempt.receipt
    if receipt.get("message"):
        msg = await db.get(Message, receipt["message"])
        expected = (
            ev.data["body"] if w.delivery["mode"] == "deliver" else "已完成「" + w.objective + "」"
        )
        if not msg or msg.window_id != w.window_id or msg.role != "actor" or msg.text != expected:
            return
    elif not receipt.get("operation"):
        return
    service.record(
        db,
        w,
        "notice_fulfilled",
        {
            "promise": promised.seq,
            "attempt": attempt.id,
            "ref": ref,
            "digest": ev.data["digest"],
            "mode": w.delivery["mode"],
            "message": receipt.get("message"),
            "operation": receipt.get("operation"),
        },
        command=key,
    )


async def recognize(settings, router, data, *, decide):
    from ling.infra.db import session_scope

    key = "promise:" + data["message"]
    async with session_scope() as db:
        w = await db.get(WorkRow, data["work"])
        if not w or w.actor_id != settings.actor_id:
            return
        if await db.scalar(
            select(WorkEvent.seq).where(WorkEvent.work_id == w.id, WorkEvent.command == key)
        ):
            return
        msg = await evidence(db, w, data)
        if not msg:
            return
        observation = {"这项委托": w.objective, "已传达的原话": msg.text}
    verdict = await decide(
        settings,
        router,
        "只判断这句原话是否明确答应在这项委托完成时告知委托人，包括约好交付成品。"
        '兴趣、询问、仅保存、取消和指代不清都不算。只返回 {"promised":true} 或 {"promised":false}。',
        observation,
        profile="dialogue.fast", persona_purpose=None,
    )
    if not isinstance(verdict.get("promised"), bool):
        raise RuntimeError("委托承诺识别未返回选择")
    if not verdict["promised"]:
        return
    async with session_scope() as db:
        w = await db.get(WorkRow, data["work"], with_for_update=True)
        if not w or w.actor_id != settings.actor_id or not await evidence(db, w, data):
            return
        if await db.scalar(
            select(WorkEvent.seq).where(WorkEvent.work_id == w.id, WorkEvent.command == key)
        ):
            return
        service.record(db, w, "notice_promised", data, command=key)
        await db.flush()
        if w.delivery.get("state") == "delivered":
            await acknowledge(db, w, await db.get(WorkAttempt, w.delivery.get("attempt")))


async def work_contact(db, opportunity):
    """Independent sharing can never assume responsibility for a specific work result."""
    ref = opportunity.source_event_id or ""
    if not ref.startswith("activity:"):
        return None
    row = (
        await db.execute(
            select(WorkRow, WorkEvent)
            .join(WorkEvent, WorkEvent.work_id == WorkRow.id)
            .where(
                WorkRow.actor_id == opportunity.actor_id,
                WorkEvent.activity_id == ref.removeprefix("activity:"),
            )
        )
    ).one_or_none()
    if not row:
        return None
    w, event = row
    window = await db.get(Window, w.window_id) if w.window_id else None
    if (
        window
        and w.window_id == opportunity.target_window_id
        and w.subject_id == opportunity.subject_id
        and opportunity.source_target_fingerprint == target_fingerprint(window)
        and w.revision == event.revision
        and w.delivery.get("ref") == event.seq
        and w.delivery.get("state") == "delivered"
        and w.delivery.get("mode") == "deliver"
        and event.data.get("digest") == service.digest(opportunity.draft_text or "")
        and await service.current(db, w)
    ):
        return "这版作品已按原约定送达"
    return "作品只按原事项的约定、授权和回执处理"
