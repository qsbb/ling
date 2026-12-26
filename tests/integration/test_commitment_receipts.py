"""A late receipt records what happened without reinstating a withdrawn reservation."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from ling import worker
from ling.contracts.v1 import DeliveryState
from ling.domains.goals.service import GoalsService
from ling.domains.proactive.sources import REASON_COMMITMENT_DUE
from ling.infra.db import session_scope
from ling.infra.models import Operation, ProactiveOpportunity, utcnow
from tests.integration.test_commitment_clock import _reminder, _tasks
from tests.integration.test_commitment_dispatch_end_to_end import _connector, _private_window, _view
from tests.integration.test_delivery import FakeConnector

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("result", [DeliveryState.delivered, DeliveryState.failed])
async def test_uncertain_reminder_updated_exactly_once_after_platform_confirmation(
    logged_in, monkeypatch, prior, cancelled, result,
):
    env = logged_in
    now = utcnow()
    cid = await _reminder(env, now - timedelta(minutes=2), minutes=30)
    connector = FakeConnector(receipt_state=result)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    async with session_scope() as db:
        data = {"channel": "fake", "window_ref": "fake:private:123"}
        if prior:
            data.update(source="proactive", opportunity_id="old")
            db.add(ProactiveOpportunity(
                id="old", actor_id=env.settings.actor_id, subject_id=env.subject_id, kind="reminder",
                reason_code=REASON_COMMITMENT_DUE, source_event_id=f"commitment:{cid}",
                state="uncertain", expires_at=now + timedelta(hours=1), reason="先前已排入",
                delivery_operation_id="existing",
            ))
        else:
            data.update(source="commitment", commitment_id=cid)
            await GoalsService(db).mark_delivery(cid, operation_id="existing", delivery_state="uncertain")
        db.add(Operation(
            id="existing", actor_id=env.settings.actor_id, subject_id=env.subject_id,
            kind="delivery", state="uncertain", payload=data,
        ))
    if prior:
        await worker.drain_outbox(only_topic="commitment.dispatch")
    assert (await _view(cid)).delivery_state == "uncertain"
    if cancelled:
        async with session_scope() as db:
            await GoalsService(db).cancel(cid)
    await worker._reconcile_phase("receipts")
    await worker._reconcile_phase("receipts")
    assert connector.queried == ["existing"] and not connector.sent
    row = await _view(cid)
    assert row.delivery_state == result.value and row.delivery_operation_id == "existing"
    assert row.state == ("cancelled" if cancelled else "delivered" if result == DeliveryState.delivered else "missed")
    async with session_scope() as db:
        db.add(Operation(
            id="obsolete", actor_id=env.settings.actor_id, subject_id=env.subject_id,
            kind="delivery", state="uncertain", payload=data,
        ))
    other = FakeConnector(receipt_state=DeliveryState.failed if result == DeliveryState.delivered else DeliveryState.delivered)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=other))
    await worker._reconcile_phase("receipts")
    assert other.queried == ["obsolete"] and (await _view(cid)) == row


async def test_cancellation_after_handoff_keeps_the_result_of_the_single_send(logged_in, monkeypatch):
    wid = await _private_window(logged_in, ref="e2e-test:private:28003")
    cid = await _reminder(logged_in, utcnow() - timedelta(minutes=2), window_id=wid, minutes=30)
    [event] = await _tasks(cid)
    sends = []
    connector = _connector(sends)
    original = connector.send

    async def cancel(*args, **kwargs):
        result = await original(*args, **kwargs)
        async with session_scope() as db:
            await GoalsService(db).cancel(cid)
        return result

    monkeypatch.setattr(connector, "send", cancel)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    await asyncio.wait_for(worker.handle_commitment_dispatch(event.payload), timeout=10)
    await worker.handle_commitment_dispatch(event.payload)
    assert len(sends) == 1
    row = await _view(cid)
    assert row.state == "cancelled" and row.delivery_state == "sent"
