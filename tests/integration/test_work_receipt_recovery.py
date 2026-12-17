"""Recovery faults at the boundary between native delivery and Work."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.capabilities.delivery import PART_SCOPE
from ling.domains.consent.service import ConsentService
from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, IdempotencyKey, Operation, Window, utcnow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_work import command, get, post
from tests.integration.test_work import endpoint as endpoint
from tests.integration.test_work_branches import decide as step


@pytest.mark.parametrize(
    "lost", ["normal", "crash", "wrong_plan", "wrong_payload", "wrong_subject"]
)
async def test_native_receipt_before_work_settlement(logged_in, endpoint, monkeypatch, lost):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    peer = wiring.FakeOneBot()
    connector = wiring._install(e, peer)
    await wiring._bind(e)
    await wiring._post(e, wiring._event_body())
    async with session_scope() as db:
        win = await db.scalar(select(Window.id).where(Window.channel == "onebot"))
        await ConsentService(db).grant(subject_id=e.subject_id, scope="proactive_contact")

    async def connect(*args, **kwargs):
        return connector

    monkeypatch.setattr(delivery, "load_window_connector", connect)
    wid = (await post(e, dict(objective="只交一次", window_id=win, delivery="deliver")))["id"]
    await step(e, action="write", text="末班电车")
    await step(e, action="submit", ref=(await get(e, wid))["latest"], note="核过了")
    attempt = (await get(e, wid))["delivery"]["attempt"]
    baseline = len(peer.sent)
    if lost != "normal":

        def fail(*args, **kwargs):
            raise RuntimeError("after-receipt")

        with monkeypatch.context() as patch:
            patch.setattr(delivery, "settle", fail)
            with pytest.raises(RuntimeError, match="after-receipt"):
                await delivery.dispatch(e.settings)
    else:
        assert await delivery.dispatch(e.settings)
    before = await get(e, wid)
    assert before["delivery"]["state"] == ("sending" if lost != "normal" else "delivered")
    assert len(peer.sent) - baseline == 1 and "末班电车" in str(peer.sent[-1])
    async with session_scope() as db:
        op = await db.scalar(
            select(IdempotencyKey.result_ref).where(
                IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == attempt + ":0"
            )
        )
        assert op
        row = await db.scalar(
            select(DeliveryReceiptRow)
            .where(DeliveryReceiptRow.operation_id == op)
            .order_by(DeliveryReceiptRow.observed_at.desc())
        )
        assert row and row.state == "delivered"
        tx = await db.get(Operation, op)
        if lost == "wrong_plan":
            tx.payload = {**tx.payload, "reply_plan": "another"}
        elif lost == "wrong_payload":
            tx.payload = {**tx.payload, "text_digest": "different"}
        elif lost == "wrong_subject":
            tx.subject_id = "other"
    later = utcnow() + timedelta(minutes=8)
    await delivery.dispatch(e.settings, clock=lambda: later)
    interim = await get(e, wid)
    if interim["delivery"]["state"] in ("unknown", "sent"):
        await command(e, wid, "reconcile")
        await delivery.dispatch(e.settings, clock=lambda: later)
    after = await get(e, wid)
    assert len(peer.sent) - baseline == 1
    if lost.startswith("wrong"):
        assert after["state"] == "receipt" and after["delivery"]["state"] == "unknown"
    else:
        assert after["state"] == "completed" and after["delivery"]["state"] == "delivered"
        assert after["delivery"]["operation"] == op
        assert interim["state"] == "completed"
