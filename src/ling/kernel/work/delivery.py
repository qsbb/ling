"""One dispatch per verified result. Recovery can inspect a receipt, never replay a send."""

from datetime import timedelta

from sqlalchemy import select

from ling.capabilities.channels import load_window_connector
from ling.capabilities.delivery import DeliveryService
from ling.contracts.v1 import Origin
from ling.domains.consent.service import ConsentService
from ling.domains.conversation.service import ConversationService
from ling.domains.proactive.service import ProactivityService
from ling.domains.work.service import artifact, current, ensure, policy, record
from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Window, WorkAttempt, WorkRow, utcnow
from ling.infra.security import new_id
from ling.kernel.private_practice import emergency_stopped
from ling.ports.channel import OutboundMessage
from ling.settings.service import published_dialogue_policy
from ling.settings.user_preferences import effective_user_timezone


def queue(db, w, ev, now):
    ensure(
        w.delivery["mode"] != "deliver" or w.delivery["state"] == "pending",
        "交付约定尚待核实，不能收尾",
    )
    if w.delivery["state"] != "pending":
        return
    if w.delivery["mode"] == "deliver":
        w.state = "delivering"
    a = WorkAttempt(
        id=new_id("wd"),
        work_id=w.id,
        revision=w.revision,
        epoch=w.epoch,
        runner="delivery",
        state="prepared",
        expires_at=now,
        package={"ref": ev.seq, "digest": ev.data["digest"]},
    )
    db.add(a)
    w.delivery = {**w.delivery, "state": "queued", "attempt": a.id, "ref": ev.seq}


def settle(db, w, a, state, now, **receipt):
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
        from ling.domains.work.plan import repeat

        if repeat(w, now):
            record(db, w, "next_cycle", {"due": w.wake_at.isoformat()})


async def allowed(db, w, settings, now):
    if (
        not await current(db, w)
        or emergency_stopped(settings)
        or (w.deadline and now >= w.deadline)
    ):
        return False
    if not (await policy(db, w.actor_id))[1].enabled:
        return False
    ev = await artifact(db, w, w.delivery["ref"])
    return bool(ev and ev.seq == w.progress.get("latest"))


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
            .where(
                (
                    (WorkAttempt.expires_at <= now)
                    & (
                        (WorkRow.delivery["state"].astext != "unknown")
                        | (WorkAttempt.receipt["operation"].astext.is_not(None))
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
            op = a.receipt.get("operation")
            last = (
                await db.scalar(
                    select(DeliveryReceiptRow)
                    .where(DeliveryReceiptRow.operation_id == op)
                    .order_by(DeliveryReceiptRow.observed_at.desc())
                    .limit(1)
                )
                if op
                else None
            )
            if last and last.state == "delivered":
                settle(db, w, a, "delivered", now, receipt=last.id)
            elif last and last.state in {"failed", "unsupported"}:
                settle(db, w, a, "failed", now)
            else:
                settle(db, w, a, "sent" if a.state == "sent" else "unknown", now)
            return True
        if a.epoch != w.epoch or a.state != "prepared" or not await allowed(db, w, settings, now):
            settle(db, w, a, "blocked", now)
            return True
        win = await db.get(Window, w.window_id)
        zone = await effective_user_timezone(
            db, subject_id=w.subject_id, env=settings.user_timezone
        )
        gate = await ProactivityService(
            db, actor_id=w.actor_id, policy=await published_dialogue_policy(db)
        ).gate(subject_id=w.subject_id, now=now, subject_timezone=zone, channel_can_proactive=True)
        if not gate.allowed:
            a.expires_at = now + timedelta(minutes=5)
            return True
        ev = await artifact(db, w, a.package["ref"])
        if ev.data["digest"] != a.package["digest"]:
            settle(db, w, a, "blocked", now)
            return True
        body = (
            ev.data["body"] if w.delivery["mode"] == "deliver" else "已完成「" + w.objective + "」"
        )
        if win.channel == "web":
            msg = await ConversationService(db, actor_id=w.actor_id).add_message(
                win.id, role="actor", text=body, origin=Origin.tool_receipt
            )
            settle(db, w, a, "delivered", now, message=msg.message_id)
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
            and await allowed(db, w, settings, clock())
            and await ConsentService(db).is_active(w.subject_id, "proactive_contact")
        ):
            outcome = await DeliveryService(db).deliver(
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
            if state not in {"delivered", "sent", "failed", "unsupported"}:
                state = "unknown"
    async with session_scope() as db:
        w = await db.get(WorkRow, wid, with_for_update=True)
        a = await db.get(WorkAttempt, aid)
        settle(db, w, a, state, clock(), **receipt)
    return True
