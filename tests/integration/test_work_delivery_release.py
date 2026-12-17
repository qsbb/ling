"""The last approval check must be after preparation, before releasing the draft."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.capabilities.delivery import DeliveryService
from ling.domains.consent.service import ConsentService
from ling.domains.proactive.service import ProactivityService
from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Operation, Window, WorkAttempt, WorkRow, utcnow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import command, get, post
from tests.integration.test_work_approval_access import alter
from tests.integration.test_work_branches import decide
from tests.integration.test_work_terms import create, messages, submit


@pytest.mark.parametrize("action", ["ok", "logout", "back"])
async def test_before_web_append(logged_in, monkeypatch, action):
    e = logged_in
    win, wid = await create(e, "deliver")
    await decide(e, "write", text="窗口前的铃声")
    await submit(e, wid)
    gate = ProactivityService.gate
    visits = []

    async def check(*args, **kwargs):
        result = await gate(*args, **kwargs)
        assert result.allowed
        await alter(e, action)
        visits.append(action)
        return result

    monkeypatch.setattr(ProactivityService, "gate", check)
    async with asyncio.timeout(15):
        assert await delivery.dispatch(e.settings)
    assert visits == [action]
    assert not await delivery.dispatch(e.settings)
    assert await messages(win) == ([] if action == "back" else ["窗口前的铃声"])
    async with session_scope() as db:
        row = await db.get_one(WorkRow, wid)
        assert row.delivery["state"] == ("blocked" if action == "back" else "delivered")


@pytest.mark.parametrize(
    "action", ["ok", "logout", "back", "revoke", "consent", "after_accept", "lost_settlement"]
)
async def test_after_preparing_the_channel_operation(logged_in, endpoint, monkeypatch, action):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    emitted = []
    prepared = []

    class Peer(wiring.FakeOneBot):
        async def handler(self, request):
            response = await super().handler(request)
            if "交稿时分" in str(self.sent[-1]):
                emitted.append(self.sent[-1])
                if action in {"after_accept", "lost_settlement"}:
                    await command(e, wid, "revoke_delivery")
            return response

    peer = Peer()
    connector = wiring._install(e, peer)
    await wiring._bind(e)
    await wiring._post(e, wiring._event_body())
    async with session_scope() as db:
        win = await db.scalar(select(Window.id).where(Window.channel == "onebot"))
        await ConsentService(db).grant(subject_id=e.subject_id, scope="proactive_contact")

    async def connect(*args, **kwargs):
        return connector

    monkeypatch.setattr(delivery, "load_window_connector", connect)
    wid = (
        await post(
            e,
            dict(
                objective="连载",
                window_id=win,
                delivery="deliver",
                interval_days=1,
                due=utcnow().isoformat(),
            ),
        )
    )["id"]
    await decide(e, "write", text="交稿时分")
    await submit(e, wid)
    item = await get(e, wid)
    attempt = item["delivery"]["attempt"]
    baseline = len(peer.sent)
    create_operation = DeliveryService.create_operation

    async def intervene(*args, **kwargs):
        op = await create_operation(*args, **kwargs)
        prepared.append(op.id)
        if action in {"back", "logout"}:
            await alter(e, action)
        elif action == "consent":
            async with session_scope() as db:
                await ConsentService(db).revoke(subject_id=e.subject_id, scope="proactive_contact")
        elif action == "revoke":
            await command(e, wid, "revoke_delivery")
        return op

    monkeypatch.setattr(DeliveryService, "create_operation", intervene)
    async with asyncio.timeout(15):
        if action == "lost_settlement":

            def crash(*args, **kwargs):
                raise RuntimeError("lost settlement")

            with monkeypatch.context() as patch:
                patch.setattr(delivery, "settle", crash)
                with pytest.raises(RuntimeError, match="lost settlement"):
                    await delivery.dispatch(e.settings)
            later = utcnow() + timedelta(minutes=8)
            assert await delivery.dispatch(e.settings, clock=lambda: later)
        else:
            assert await delivery.dispatch(e.settings)
    assert not await delivery.dispatch(e.settings)
    assert len(prepared) == 1
    allowed = action in {"ok", "logout", "after_accept", "lost_settlement"}
    assert len(emitted) == len(peer.sent) - baseline == int(allowed)

    async with session_scope() as db:
        op = await db.get_one(Operation, prepared[0])
        receipt = await db.scalar(
            select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == op.id)
        )
        a = await db.get_one(WorkAttempt, attempt)
        w = await db.get_one(WorkRow, wid)
        assert w.revision == (2 if allowed else 1)
        if allowed:
            assert op.state == "succeeded" and receipt and receipt.state == a.state == "delivered"
            assert w.delivery["state"] == (
                "pending" if action in {"ok", "logout"} else "permission"
            )
        else:
            assert op.state == "cancelled" and not receipt
            assert w.state == "receipt" and w.delivery["state"] == a.state == "blocked"
