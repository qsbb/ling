"""时点、占用、投递和履约分别取证，使用测试库与本地渠道替身。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.agenda.timeline import load_commitment_anchors
from ling.domains.goals.service import GoalsService, commitment_memory_state
from ling.domains.proactive.sources import CausalSource
from ling.infra.db import session_scope
from ling.infra.models import CommitmentRow, OutboxEvent, utcnow
from tests.integration.test_commitment_dispatch_end_to_end import _connector, _private_window, _view

pytestmark = pytest.mark.w0_web


async def _tasks(cid):
    async with session_scope() as db:
        return list(await db.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == "commitment.dispatch",
            OutboxEvent.payload["commitment_id"].as_string() == cid,
        ).order_by(OutboxEvent.created_at)))


async def _reminder(env, at, *, window_id=None, minutes=0):
    async with session_scope() as db:
        record = await GoalsService(db).create_commitment(
            subject_id=env.subject_id, text="折纸船的小约定", due_at=at, timezone="Asia/Shanghai",
            window_id=window_id, duration_minutes=minutes,
        )
        return record.commitment_id


async def test_a_two_minute_reminder_has_its_own_clock_and_no_occupied_hour(logged_in):
    due = utcnow() + timedelta(minutes=2)
    answer = await logged_in.client.post("/v1/commitments", json={
        "text": "还书", "due_at": due.isoformat(), "duration_minutes": 0,
    })
    assert answer.status_code == 200, answer.text
    cid = answer.json()["commitment_id"]
    [task] = await _tasks(cid)
    assert task.available_at == due and task.state == "pending" and "还书" not in str(task.payload)
    async with session_scope() as db:
        assert not await load_commitment_anchors(
            db, actor_id=logged_in.settings.actor_id, window_start=utcnow(), window_end=due+timedelta(hours=1),
        )
    assert await worker.drain_outbox(only_topic="commitment.dispatch") == 0
    await worker.handle_commitment_dispatch(task.payload)
    assert (await _view(cid)).state == "active"


async def test_across_midnight_manual_duration_and_old_commitments_keep_distinct_lengths(logged_in):
    start = datetime(2032, 5, 3, 15, 49, tzinfo=UTC)
    actor = logged_in.settings.actor_id
    old = await _reminder(logged_in, start, minutes=None)
    point = await _reminder(logged_in, start)
    call = await _reminder(logged_in, start, minutes=30)
    long = await _reminder(logged_in, start - timedelta(hours=2), minutes=180)
    until = start + timedelta(hours=2)

    async def current():
        async with session_scope() as db:
            rows = await load_commitment_anchors(
                db, actor_id=actor, window_start=start+timedelta(minutes=11), window_end=until,
            )
            return {r.source_id.split(":")[1]: r.end_at for r in rows}

    assert await current() == {old: start+timedelta(hours=1), call: start+timedelta(minutes=30),
                               long: start+timedelta(hours=1)}
    async with session_scope() as db:
        goals = GoalsService(db)
        await goals.mark_delivery(call, operation_id="notice-1", delivery_state="sent")
        assert commitment_memory_state(await db.get_one(CommitmentRow, call), start) == "reminder_delivered"
        await goals.reschedule(long, until+timedelta(hours=2))
        await goals.cancel(point)
    assert await current() == {old: start+timedelta(hours=1), call: start+timedelta(minutes=30)}
    assert (await _view(long)).duration_minutes == 180


@pytest.mark.parametrize("invalid", [-1, 1.5, True, 10 ** 12])
async def test_invalid_duration_never_becomes_a_reminder_or_an_old_style_reservation(logged_in, invalid):
    result = await logged_in.client.post("/v1/commitments", json={
        "text": "通话", "due_at": utcnow().isoformat(), "duration_minutes": invalid,
    })
    assert result.status_code == 422
    async with session_scope() as db:
        assert not await db.scalar(select(CommitmentRow.id))


async def test_moved_and_cancelled_clocks_do_not_fire_even_when_the_new_time_is_also_due(logged_in, monkeypatch):
    sent = []
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=_connector(sent)))
    wid = await _private_window(logged_in, ref="e2e-test:private:28001")
    original = utcnow() - timedelta(minutes=10)
    cid = await _reminder(logged_in, original, window_id=wid)
    cancel = await _reminder(logged_in, original, window_id=wid)
    revised = original + timedelta(minutes=2)
    async with session_scope() as db:
        goals = GoalsService(db)
        await goals.reschedule(cid, revised)
        await goals.cancel(cancel)
        assert not await CausalSource(db, actor_id=logged_in.settings.actor_id).collect()
    [old, new] = await _tasks(cid)
    [dropped] = await _tasks(cancel)
    assert new.available_at == revised
    for event in (old, dropped):
        await worker.handle_commitment_dispatch(event.payload)
    assert sent == []
    await asyncio.gather(
        worker.handle_commitment_dispatch(new.payload), worker.handle_commitment_dispatch({}),
        worker.handle_commitment_dispatch(new.payload),
    )
    await worker.drain_outbox(only_topic="commitment.dispatch")
    assert len(sent) == 1 and str(sent[0]["user_id"]) == "28001"
    assert (await _view(cid)).state == "delivered" and (await _view(cancel)).state == "cancelled"


async def test_after_a_crash_at_the_connector_boundary_a_second_worker_cannot_blindly_resend(logged_in, monkeypatch):
    wid = await _private_window(logged_in, ref="e2e-test:private:28002")
    cid = await _reminder(logged_in, utcnow()-timedelta(minutes=3), window_id=wid)
    [event] = await _tasks(cid)
    sends = []
    connector = _connector(sends)
    original = connector.send

    async def interrupted(*args, **kwargs):
        await original(*args, **kwargs)
        raise asyncio.CancelledError

    monkeypatch.setattr(connector, "send", interrupted)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    with pytest.raises(asyncio.CancelledError):
        await worker.handle_commitment_dispatch(event.payload)
    monkeypatch.setattr(connector, "send", original)
    await worker.handle_commitment_dispatch(event.payload)
    await worker.handle_commitment_dispatch({})
    row = await _view(cid)
    assert row.state == "uncertain" and row.delivery_operation_id
    assert len(sends) == 1
