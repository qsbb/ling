"""真实投递表与两个并行入口。平台只记录查询，绝不连接外部。"""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling.capabilities.delivery import DeliveryService
from ling.domains.goals.delivery_reconcile import reconcile_deliveries
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import DeliveryReceiptRow, Operation, utcnow
from tests.integration.test_delivery import FakeConnector

pytestmark = pytest.mark.w0_web


async def _seed(env, key):
    async with session_scope() as db:
        db.add(Operation(
            id=key, actor_id=env.settings.actor_id, subject_id=env.subject_id, kind="delivery",
            state="uncertain", payload={"channel": "fake", "window_ref": "fake:private:123"},
        ))


async def _read(key):
    async with independent_session_scope() as db:
        op = await db.get(Operation, key)
        rows = list(await db.scalars(select(DeliveryReceiptRow).where(DeliveryReceiptRow.operation_id == key)))
        return op, rows


async def _direct(connector, key):
    async with session_scope() as db:
        return await DeliveryService(db).reconcile(connector, key)


async def _scan(connector, settle):
    return await reconcile_deliveries(
        connector_for=lambda _: connector, settle_outcome=settle, pause=lambda _: asyncio.sleep(0),
    )


@pytest.mark.parametrize("leader", ["direct", "scheduled"])
async def test_same_operation_single_query_other_operation_can_finish(logged_in, monkeypatch, leader):
    await _seed(logged_in, "busy")
    blocked, release = asyncio.Event(), asyncio.Event()
    connector = FakeConnector()
    settled = []

    async def settle(db, operation, receipt):
        settled.append((operation.id, receipt.state))

    async def pause_first(query):
        receipt = await FakeConnector.query_receipt(connector, query)
        if connector.queried == ["busy"]:
            blocked.set()
            await release.wait()
        return receipt

    monkeypatch.setattr(connector, "query_receipt", pause_first)
    owner = asyncio.create_task(_direct(connector, "busy") if leader == "direct" else _scan(connector, settle))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=3)
        await _seed(logged_in, "other")
        # 单条查询尚未返回，第二个核对者必须能跳过它，独立提交另一条回执。
        await asyncio.wait_for(_scan(connector, settle), timeout=3)
        duplicate = await asyncio.wait_for(_direct(connector, "busy"), timeout=3)
        waiting, before = await _read("busy")
        other, confirmed = await _read("other")
        print("while owner paused", leader, connector.queried, waiting.state, other.state, settled)
    finally:
        release.set()
        await asyncio.wait_for(owner, timeout=3)

    assert connector.queried == ["busy", "other"]
    assert duplicate.skipped and not duplicate.delivered and duplicate.receipt is None
    assert waiting.state == "uncertain" and before == [] and "reconcile_attempts" not in waiting.payload
    assert other.state == "succeeded" and [r.state for r in confirmed] == ["delivered"]
    done, receipts = await _read("busy")
    assert done.state == "succeeded" and done.payload["reconcile_attempts"] == 1
    assert [r.state for r in receipts] == ["delivered"]
    again = await _direct(connector, "busy")
    assert again.skipped and again.delivered and again.receipt.id == receipts[0].id
    assert connector.queried == ["busy", "other"]
    assert settled == [("other", "delivered")] + ([("busy", "delivered")] if leader == "scheduled" else [])
    assert not connector.sent


@pytest.mark.parametrize("stage", ["resolve", "query", "error"])
async def test_delivery_changed_during_scan_cannot_settle_or_consume_budget(logged_in, monkeypatch, stage):
    await _seed(logged_in, "changed")
    connector = FakeConnector()
    settle = AsyncMock()

    async def change():
        async with independent_session_scope() as db:
            op = await db.get(Operation, "changed")
            op.payload = {
                **op.payload, "window_ref": "fake:private:789", "reply_attempt": 2,
                **({"reconcile_next_at": (utcnow() + timedelta(hours=1)).isoformat()} if stage == "resolve" else {}),
            }

    async def resolve(_):
        if stage == "resolve":
            await change()
        return connector

    async def query(request):
        receipt = await FakeConnector.query_receipt(connector, request)
        if stage != "resolve":
            await change()
        if stage == "error":
            raise TimeoutError
        return receipt

    monkeypatch.setattr(connector, "query_receipt", query)
    await asyncio.wait_for(reconcile_deliveries(
        connector_for=resolve, settle_outcome=settle, pause=lambda _: asyncio.sleep(0),
    ), timeout=3)
    op, receipts = await _read("changed")
    assert connector.queried == ([] if stage == "resolve" else ["changed"])
    assert op.state == "uncertain" and op.payload["reply_attempt"] == 2 and not receipts
    assert "reconcile_attempts" not in op.payload and not connector.sent
    settle.assert_not_awaited()


async def test_wait_does_not_hold_connection_and_abandoned_claim_expires(logged_in, monkeypatch):
    from ling.capabilities.delivery import reconcile_due
    from tests.integration.turn_transactions import observe_wait

    await _seed(logged_in, "expired")
    await _seed(logged_in, "active")
    async with session_scope() as db:
        for key, age in (("expired", -1), ("active", 1)):
            op = await db.get(Operation, key)
            op.payload = {**op.payload, "reconcile_claim_until": (utcnow() + timedelta(minutes=age)).isoformat()}
    connector = FakeConnector()
    settle = AsyncMock()

    async def observed(request):
        await capture("claimed")
        op, rows = await _read(request.operation_id)
        assert not reconcile_due(op.payload) and op.state == "uncertain" and not rows
        receipt = await FakeConnector.query_receipt(connector, request)
        await capture("query-return")
        return receipt

    monkeypatch.setattr(connector, "query_receipt", observed)
    async with observe_wait(logged_in) as capture:
        await _scan(connector, settle)
    assert connector.queried == ["expired"] and not connector.sent
    op, receipts = await _read("expired")
    assert op.state == "succeeded" and "reconcile_claim_until" not in op.payload and len(receipts) == 1
    active, rows = await _read("active")
    assert not rows and not reconcile_due(active.payload)
    settle.assert_awaited_once()


async def test_late_owner_cannot_clear_new_claim(logged_in, monkeypatch):
    await _seed(logged_in, "reclaimed")
    connector = FakeConnector()
    settle = AsyncMock()
    other = (utcnow() + timedelta(minutes=5)).isoformat()

    async def stale(request):
        async with independent_session_scope() as db:
            op = await db.get(Operation, "reclaimed")
            op.payload = {**op.payload, "reconcile_claim_until": other}
        return await FakeConnector.query_receipt(connector, request)

    monkeypatch.setattr(connector, "query_receipt", stale)
    await _scan(connector, settle)
    op, rows = await _read("reclaimed")
    assert op.payload["reconcile_claim_until"] == other and "reconcile_attempts" not in op.payload
    assert op.state == "uncertain" and not rows and connector.queried == ["reclaimed"]
    settle.assert_not_awaited()


async def test_query_phase_never_claims_a_pending_send(logged_in):
    await _seed(logged_in, "due")
    async with session_scope() as db:
        db.add(Operation(id="plan", kind="delivery.pending", actor_id=logged_in.settings.actor_id,
                         state="proposed", payload={}))
    connector = FakeConnector()

    async def run(phase):
        return await reconcile_deliveries(connector_for=lambda _: connector, phase=phase, pause=lambda _: asyncio.sleep(0))

    result = await run("receipts")
    assert result.delivered == 1 and (await _read("plan"))[0].state == "proposed"
    await _seed(logged_in, "another")
    await run("pending")
    assert (await _read("plan"))[0].state == "failed"
    assert connector.queried == ["due"] and (await _read("another"))[0].state == "uncertain"
    assert not connector.sent
