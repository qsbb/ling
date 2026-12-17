"""One dispatch per verified result. Recovery can inspect a receipt, never replay a send."""

from datetime import timedelta

from sqlalchemy import select

from ling.capabilities.channels import load_window_connector
from ling.capabilities.delivery import PART_SCOPE, DeliveryService
from ling.contracts.v1 import OperationState, Origin
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import ConversationService
from ling.domains.proactive.service import ProactivityService
from ling.domains.work import grants
from ling.domains.work.jobs import proof
from ling.domains.work.plan import sufficient
from ling.domains.work.service import artifact, current, policy, record, route, satisfies
from ling.infra.db import session_scope
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Operation,
    Window,
    WorkAttempt,
    WorkRow,
    utcnow,
)
from ling.kernel.work.boundaries import permit
from ling.ports.channel import OutboundMessage, delivery_text_digest
from ling.settings.service import published_dialogue_policy
from ling.settings.user_preferences import effective_user_timezone


async def settle(db, w, a, state, now, **receipt):
    if w.state == "forgotten":
        return
    a.state = state
    a.receipt = {**a.receipt, **receipt}
    a.expires_at = now + timedelta(minutes=5)
    if w.delivery.get("attempt") != a.id:
        return
    changed = w.delivery["state"] != state or w.delivery.get("inspect")
    w.delivery = {**w.delivery, "state": state, **receipt, "inspect": False}
    if changed:
        record(db, w, "delivery", {"state": state, "attempt": a.id})
    if w.state in {"delivering", "receipt"}:
        w.state = "completed" if state == "delivered" else "receipt"
    if state == "delivered":
        from ling.domains.result_notices import acknowledge
        from ling.domains.work.plan import repeat

        await acknowledge(db, w, a)
        if repeat(w, now):
            record(db, w, "next_cycle", {"due": w.wake_at.isoformat()})


async def allowed(db, w, a, settings, now):
    if (
        a.work_id != w.id
        or w.delivery.get("attempt") != a.id
        or not await grants.permission(db, w)
        or not await current(db, w)
        or a.package.get("permit") is None
        or permit(settings, w) != a.package["permit"]
        or (w.deadline and now >= w.deadline)
    ):
        return False
    if not (await policy(db, w.actor_id))[1].enabled:
        return False
    ev = await artifact(db, w, w.delivery["ref"])
    if (
        not ev
        or a.revision != w.revision
        or ev.seq != w.progress.get("latest")
        or ev.seq != w.progress.get("verified")
        or not sufficient(w.progress)
        or a.package.get("ref") != ev.seq
        or a.package.get("digest") != ev.data["digest"]
        or not satisfies(w, ev)
    ):
        return False
    if w.source.get("require_job"):
        receipt = await proof(db, w, ev)
        return bool(receipt and receipt == a.package.get("job"))
    return True


def message_body(w, ev):
    return ev.data["body"] if w.delivery["mode"] == "deliver" else "已完成「" + w.objective + "」"


def part_key(attempt_id):
    return (IdempotencyKey.scope == PART_SCOPE) & (IdempotencyKey.key == attempt_id + ":0")


async def recover_receipt(db, w, a):
    """The channel transaction can commit before the work transaction records its ID."""
    operation = await db.scalar(
        select(Operation)
        .join(IdempotencyKey, IdempotencyKey.result_ref == Operation.id)
        .where(
            part_key(a.id),
            Operation.actor_id == w.actor_id,
            Operation.subject_id == w.subject_id,
            Operation.kind == "delivery",
        )
    )
    if not operation or a.receipt.get("operation") not in {None, operation.id}:
        return None, None
    win = await db.get(Window, w.window_id)
    ev = await artifact(db, w, a.package.get("ref"))
    data = operation.payload
    if (
        not win
        or route(win) != w.source.get("route")
        or not ev
        or ev.seq != w.delivery.get("ref")
        or ev.data["digest"] != a.package.get("digest")
        or data.get("reply_plan") != a.id
        or data.get("part_ordinal") != 0
        or data.get("source") != "work"
        or data.get("is_group") is not False
        or data.get("channel") != win.channel
        or data.get("window_ref") != win.platform_reference
        or not win.trusted_instance_key
        or data.get("target_instance_id") != win.trusted_instance_key[1]
        or data.get("text_digest") != delivery_text_digest(message_body(w, ev))
    ):
        return None, None
    last = await db.scalar(
        select(DeliveryReceiptRow)
        .where(
            DeliveryReceiptRow.operation_id == operation.id,
            DeliveryReceiptRow.channel == win.channel,
        )
        .order_by(DeliveryReceiptRow.observed_at.desc(), DeliveryReceiptRow.id.desc())
        .limit(1)
    )
    return operation.id, last


async def dispatch(settings, *, clock=utcnow):
    now = clock()
    async with session_scope() as db:
        q = (
            select(WorkRow)
            .where(
                WorkRow.actor_id == settings.actor_id,
                WorkRow.delivery["state"].astext.in_(("queued", "sending", "unknown", "sent")),
            )
            .join(WorkAttempt, WorkAttempt.id == WorkRow.delivery["attempt"].astext)
            .where(WorkAttempt.work_id == WorkRow.id, WorkAttempt.runner == "delivery")
            .where(
                (
                    (WorkAttempt.expires_at <= now)
                    & (
                        (WorkRow.delivery["state"].astext != "unknown")
                        | (WorkAttempt.receipt["operation"].astext.is_not(None))
                        | select(IdempotencyKey.id).where(part_key(WorkAttempt.id)).exists()
                    )
                )
                | (WorkRow.delivery["inspect"].astext == "true")
            )
            .order_by(WorkAttempt.expires_at)
            .limit(1)
            .with_for_update(of=WorkRow, skip_locked=True)
        )
        w = await db.scalar(q)
        if not w:
            return False
        a = await db.get(WorkAttempt, w.delivery["attempt"])
        if w.delivery["state"] != "queued":
            op, last = await recover_receipt(db, w, a)
            evidence = {"operation": op} if op else {}
            if last and last.state in {"delivered", "sent", "failed", "unsupported"}:
                await settle(db, w, a, last.state, now, receipt=last.id, **evidence)
            else:
                await settle(db, w, a, "unknown", now, **evidence)
            return True
        if (
            a.epoch != w.epoch
            or a.state != "prepared"
            or not await allowed(db, w, a, settings, now)
        ):
            await settle(db, w, a, "blocked", now)
            return True
        win = await db.get(Window, w.window_id)
        zone = await effective_user_timezone(
            db, subject_id=w.subject_id, env=settings.user_timezone
        )
        gate = await ProactivityService(
            db, actor_id=w.actor_id, policy=await published_dialogue_policy(db)
        ).gate(
            subject_id=w.subject_id,
            now=now,
            subject_timezone=zone,
            channel_can_proactive=True,
            authorized_delivery=True,
        )
        if not gate.allowed:
            a.expires_at = now + timedelta(minutes=5)
            return True
        ev = await artifact(db, w, a.package["ref"])
        if ev.data["digest"] != a.package["digest"] or permit(settings, w) != a.package["permit"]:
            await settle(db, w, a, "blocked", now)
            return True
        body = message_body(w, ev)
        if win.channel == "web":
            # The work row is locked, the authorizing account is independent.
            if not await grants.permission(db, w):
                await settle(db, w, a, "blocked", now)
                return True
            msg = await ConversationService(db, actor_id=w.actor_id).add_message(
                win.id, role="actor", text=body, origin=Origin.tool_receipt
            )
            await settle(db, w, a, "delivered", now, message=msg.message_id)
            return True
        wid, aid = w.id, a.id
        a.state = "active"
        a.expires_at = now + timedelta(minutes=3)
        w.delivery = {**w.delivery, "state": "sending"}
        record(db, w, "dispatch", {"attempt": aid})
    # No parent lock during network I/O. The durable sending marker fences crash replay.
    connector = await load_window_connector(
        win.channel, win.platform_reference, instance_key=win.trusted_instance_key
    )
    state = "blocked"
    receipt = {}
    async with session_scope() as db:
        w = await db.get(WorkRow, wid)
        if (
            connector
            and w.delivery.get("state") == "sending"
            and w.epoch == a.epoch
            and await allowed(db, w, a, settings, clock())
            and await ConsentService(db).is_active(w.subject_id, "proactive_contact")
        ):

            async def still_authorized():
                # A channel can take time to prepare the operation. Re-read the
                # grant after preparation, without holding a lock across send().
                live = await db.get(WorkRow, wid, populate_existing=True)
                return bool(
                    live
                    and live.delivery.get("state") == "sending"
                    and live.epoch == a.epoch
                    and await allowed(db, live, a, settings, clock())
                    and await ConsentService(db).is_active(live.subject_id, "proactive_contact")
                )

            outcome = await DeliveryService(db, before_send=still_authorized).deliver(
                connector=connector,
                message=OutboundMessage(
                    operation_id=aid, window_ref=win.platform_reference, text=body, is_group=False
                ),
                actor_id=w.actor_id,
                subject_id=w.subject_id,
                require_proactive=True,
                plan_id=aid,
                part_ordinal=0,
                payload_extra={"source": "work", "target_instance_id": win.trusted_instance_key[1]},
            )
            native = outcome.receipt
            receipt = {"operation": outcome.operation_id}
            state = str(native.state) if native else "unknown"
            if outcome.state == OperationState.cancelled and not outcome.skipped:
                state = "blocked"
            elif state not in {"delivered", "sent", "failed", "unsupported"}:
                state = "unknown"
    async with session_scope() as db:
        w = await db.get(WorkRow, wid, with_for_update=True)
        a = await db.get(WorkAttempt, aid)
        await settle(db, w, a, state, clock(), **receipt)
    return True
