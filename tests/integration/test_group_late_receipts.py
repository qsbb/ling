"""Group admission and history must converge on actual receipts after the request has ended."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.capabilities import chunking
from ling.contracts.v1 import DeliveryState
from ling.infra.db import session_scope
from ling.infra.group_budget import (
    expire_reservations,
    participation_counts,
    reserve_turn,
)
from ling.infra.models import DeliveryReceiptRow, IdempotencyKey, Message, Operation, utcnow
from ling.kernel import group_receipts
from ling.kernel.group_receipts import settle_reconciled_turn
from tests.integration.test_attention_polling import _group_window
from tests.integration.test_group_entry import _group, _setup
from tests.integration.test_outbound_delivery_hardening import (
    _FakeOneBot,
    _FakeReconcileConnector,
    _post,
    _TextRouter,
)

_REPLY = "第一句。\n\n第二句。"


async def _unknown(env, monkeypatch, failed):
    fake = await _setup(env, required=True, fake=_FakeOneBot(fail_sends={failed}, retcode=1200))
    monkeypatch.setattr(env.app.state, "router", _TextRouter(env.app.state.router, _REPLY))
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(group_receipts, "get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.domains.goals.delivery_reconcile.RECONCILE_PAUSE_SECONDS", 0)
    body = await _post(env, _group("[CQ:at,qq=10001]请分两条说"))
    assert body["parts_sent"] == failed - 1 and body["parts_total"] == 2 and not body["delivered"]
    async with session_scope() as db:
        op = (await db.scalars(select(Operation).where(
            Operation.kind == "delivery", Operation.state == "uncertain",
        ))).one()
        op.payload = {**op.payload, "reconcile_next_at": None}
        row = (await db.scalars(select(Message).where(
            Message.role == "actor", Message.turn_id == body["turn_id"],
        ))).one()
        assert row.text == ("" if failed == 1 else "第一句。") and row.pending_group_delivery
        assert "第二句" not in row.pending_group_delivery
        counts = await participation_counts(db, row.window_id)
        assert (counts.turns, counts.parts, counts.pending) == (failed - 1, failed - 1, 2 - failed)
        return fake, op.id, row.id, row.window_id


async def _reconcile(monkeypatch, target, state):
    connector = _FakeReconcileConnector(state)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    await worker.handle_delivery_reconcile({})
    assert [item.operation_id for item in connector.queried] == [target]


@pytest.mark.parametrize("failed", [1, 2])
@pytest.mark.parametrize("late", [DeliveryState.failed, DeliveryState.delivered])
async def test_group_worker_updates_original_slot_once(logged_in, monkeypatch, failed, late):
    fake, op_id, row_id, window = await _unknown(logged_in, monkeypatch, failed)
    async with session_scope() as db:
        stored = await db.get_one(Operation, op_id)
        assert stored.payload["reply_message_id"] == row_id
        assert stored.payload["reply_attempt"] == (await db.get_one(Message, row_id)).attempt
    await _reconcile(monkeypatch, op_id, late)
    sent = failed - 1 + int(late == DeliveryState.delivered)
    async with session_scope() as db:
        row = await db.get(Message, row_id)
        assert row.text == ("", "第一句。", _REPLY)[sent]
        assert bool(row.delivery_confirmed_at) == bool(sent)
        assert bool(row.pending_group_delivery) == (sent < 2)
        stats = await participation_counts(db, window)
        assert (stats.turns, stats.parts, stats.pending) == (int(bool(sent)), sent, 0)
        marker_query = select(IdempotencyKey).where(IdempotencyKey.scope == "group_turn_reservation")
        marker = await db.scalar(marker_query)
        if sent:
            assert marker and marker.result_ref == str(sent)
            when = marker.created_at
            op = await db.get(Operation, op_id)
            repeated = DeliveryReceiptRow(
                id="repeated", operation_id=op_id, state=late.value, channel="onebot",
            )
            db.add(repeated)
            await db.flush()
            await settle_reconciled_turn(db, op, repeated)
            assert (await db.scalar(marker_query)).created_at == when
            assert await participation_counts(db, window) == stats
        else:
            assert marker is None
        assert await reserve_turn(db, window, "next", limit=1) is (sent == 0)
    assert len(fake.sent) == failed


@pytest.mark.parametrize("invalid", ["digest", "key", "source", "layout", "disabled", "attempt", "draft"])
async def test_late_receipt_preserves_budget_but_does_not_publish_unverified_text(logged_in, monkeypatch, invalid):
    fake, op_id, row_id, window = await _unknown(logged_in, monkeypatch, 2)
    async with session_scope() as db:
        op = await db.get(Operation, op_id)
        if invalid == "attempt":
            op.payload = {**op.payload, "reply_attempt": 2}
        elif invalid == "draft":
            op.payload = {**op.payload, "reply_message_id": "different"}
        elif invalid == "digest":
            op.payload = {**op.payload, "text_digest": "wrong"}
        elif invalid == "layout":
            op.payload = {k: v for k, v in op.payload.items() if k != "group_part_max_chars"}
        elif invalid == "key":
            row = await db.get(Message, row_id)
            row.pending_group_delivery = "not-ciphertext"
        elif invalid == "source":
            source = (await db.scalars(select(Message).where(Message.role == "user"))).one()
            source.retracted_at = utcnow()
        else:
            draft = await logged_in.client.put("/v1/settings/draft", json={"dialogue": {
                "group_reply_delivery_enabled": False,
            }})
            published = await logged_in.client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})
            assert published.status_code == 200
    await _reconcile(monkeypatch, op_id, DeliveryState.delivered)
    async with session_scope() as db:
        assert (await db.get(Message, row_id)).text == "第一句。"
        stats = await participation_counts(db, window)
        assert (stats.turns, stats.parts, stats.pending) == (1, 2, 0)
    assert len(fake.sent) == 2


async def test_expired_admission_stays_expired_after_confirmation(logged_in, monkeypatch):
    fake, op_id, row_id, window = await _unknown(logged_in, monkeypatch, 1)
    async with session_scope() as db:
        marker = await db.scalar(select(IdempotencyKey).where(IdempotencyKey.scope == "group_turn_reservation"))
        marker.created_at = (await db.get(Operation, op_id)).created_at = utcnow() - timedelta(minutes=6)
        await db.flush()
        await expire_reservations(db)
    await _reconcile(monkeypatch, op_id, DeliveryState.delivered)
    async with session_scope() as db:
        assert (await db.get(Message, row_id)).text == "第一句。"
        assert (await participation_counts(db, window)).occupied == 0
        assert await reserve_turn(db, window, "next", limit=1)
    assert len(fake.sent) == 1


async def test_resume_reuses_only_its_existing_slot_and_rechecks_budget(logged_in):
    window = await _group_window(logged_in)
    async with session_scope() as db:
        assert await reserve_turn(db, window, "old", limit=1)
        assert not await reserve_turn(db, window, "old", limit=1)
        assert await reserve_turn(db, window, "old", limit=1, resume_plan=True)
        assert not await reserve_turn(db, window, "other", limit=1, resume_plan=True)
        marker = await db.scalar(select(IdempotencyKey).where(IdempotencyKey.scope == "group_turn_reservation"))
        marker.created_at = utcnow() - timedelta(minutes=6)
        await db.flush()
        assert await reserve_turn(db, window, "other", limit=1)
        assert not await reserve_turn(db, window, "old", limit=1, resume_plan=True)
