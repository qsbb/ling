"""Web 约定沿真实对话、时区、定时领取、结果核对和历史兼容路径验证。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.goals.service import GoalsService
from ling.domains.proactive.sources import REASON_COMMITMENT_DUE, optional_contact
from ling.infra.db import session_scope
from ling.infra.models import (
    CommitmentRow,
    Message,
    Operation,
    OutboxEvent,
    ProactiveOpportunity,
    utcnow,
)
from ling.kernel import continuity_commands
from ling.settings.user_preferences import save_user_timezone
from tests.integration.conftest import read_sse
from tests.integration.test_commitment_clock import _reminder, _tasks
from tests.integration.test_commitments import _other_subject
from tests.integration.test_memory_recall_quality import _window
from tests.integration.test_turn_settlement import _facts

pytestmark = pytest.mark.w0_web


async def _book(env, wid, text):
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=env.subject_id, raw="America/New_York")
    events = await read_sse(await env.client.post(
        f"/v1/sessions/{wid}/turns", json={"client_turn_id": "book", "text": text},
    ))
    _, user, messages, _ = await _facts(events[0][1]["turn_id"])
    return user.id, "".join(m.text for m in messages)


@pytest.mark.parametrize("text", ["请在 2035-12-18 09:02 提醒我带伞", "/提醒 2035-12-18 09:02 带伞"])
async def test_web_local_reminder_due_exactly_once_without_periodic_scan(logged_in, monkeypatch, text):
    env = logged_in
    wid, other = await _window(env), await _window(env)
    when = datetime(2035, 12, 18, 14, 2, tzinfo=UTC)
    monkeypatch.setattr(continuity_commands, "utcnow", lambda: when - timedelta(minutes=2))
    user_id, ack = await _book(env, wid, text)
    assert "已约好" in ack
    async with session_scope() as db:
        [c] = list(await db.scalars(select(CommitmentRow)))
        assert c.text == "带伞" and c.window_id == wid and f"message:{user_id}" in c.source_event_ids
        assert c.due_at == c.reserved_until == when
    [task] = await _tasks(c.id)
    assert task.available_at == when
    monkeypatch.setattr(worker, "utcnow", lambda: when - timedelta(microseconds=1))
    assert not await worker.drain_outbox(only_topic="commitment.dispatch")
    monkeypatch.setattr(worker, "utcnow", lambda: when)
    assert await worker.drain_outbox(only_topic="commitment.dispatch") == 1
    await worker.handle_commitment_dispatch(task.payload)
    await worker.handle_commitment_dispatch({})
    async with session_scope() as db:
        [message] = list(await db.scalars(select(Message).where(Message.text == "带伞")))
        assert message.window_id == wid and message.window_id != other and message.role == "actor"
        row = await db.get_one(CommitmentRow, c.id)
        receipt = await db.get_one(Operation, row.delivery_operation_id)
        assert row.state == "delivered" and receipt.payload["message_id"] == message.id
        assert receipt.kind == "delivery.local" and receipt.state == "succeeded"


@pytest.mark.parametrize(("time", "notice"), [
    ("2035-03-11 02:30", "跳过"), ("2035-11-04 01:30", "两次"),
])
async def test_command_does_not_guess_which_instant_in_clock_change(logged_in, monkeypatch, time, notice):
    monkeypatch.setattr(continuity_commands, "utcnow", lambda: datetime(2035, 1, 1, tzinfo=UTC))
    _, ack = await _book(logged_in, await _window(logged_in), f"请在 {time} 提醒我带伞")
    assert notice in ack
    async with session_scope() as db:
        assert not await db.scalar(select(CommitmentRow.id))
        assert not await db.scalar(select(OutboxEvent.id).where(OutboxEvent.topic == "commitment.dispatch"))


@pytest.mark.parametrize(("retract", "hours"), [(True, 3), (False, 3), (False, -3)])
async def test_manual_move_keeps_duration_and_target_and_rejects_stale_or_retracted_sources(
    logged_in, monkeypatch, retract, hours,
):
    env = logged_in
    wid = await _window(env)
    due = datetime(2035, 12, 18, 14, 2, tzinfo=UTC)
    if retract:
        monkeypatch.setattr(continuity_commands, "utcnow", lambda: due - timedelta(minutes=2))
        mid, _ = await _book(env, wid, "请在 2035-12-18 09:02 提醒我带伞")
        async with session_scope() as db:
            cid = await db.scalar(select(CommitmentRow.id))
            (await db.get_one(Message, mid)).retracted_at = utcnow()
    else:
        cid = await _reminder(env, due, window_id=wid, minutes=30)
    [task] = await _tasks(cid)
    url = f"/v1/commitments/{cid}/reschedule"
    moved = due + timedelta(hours=hours)
    body = {"expected_due_at": due.isoformat(), "due_at": moved.isoformat()}
    result = await env.client.post(url, json=body)
    if retract:
        assert result.status_code == 404
        hidden = await env.client.post(f"/v1/commitments/{cid}/cancel", json={})
        assert hidden.status_code == 404
        monkeypatch.setattr(worker, "utcnow", lambda: moved)
        await worker.drain_outbox(only_topic="commitment.dispatch")
        async with session_scope() as db:
            assert not await db.scalar(select(Message.id).where(Message.text == "带伞"))
        return
    assert result.status_code == 200, result.text
    assert (await env.client.post(url, json=body)).status_code == 409
    stale_cancel = await env.client.post(
        f"/v1/commitments/{cid}/cancel", json={"expected_due_at": due.isoformat()},
    )
    assert stale_cancel.status_code == 409
    assert (await env.client.post(url, json={**body, "due_at": "2035-12-18T03:00:00"})).status_code == 422
    old, new = await _tasks(cid)
    assert old.id == task.id and old.state == "cancelled" and new.available_at == moved
    async with session_scope() as db:
        row = await db.get_one(CommitmentRow, cid)
        assert row.window_id == wid and row.previous_due_at == due
        assert row.reserved_until == moved + timedelta(minutes=30)


async def test_cannot_move_other_owners_clock_or_retry_unknown_result(logged_in):
    due = utcnow() + timedelta(hours=2)
    sid = await _other_subject()
    async with session_scope() as db:
        goals = GoalsService(db)
        other = await goals.create_commitment(subject_id=sid, due_at=due, text="他人的约定", timezone="UTC")
        mine = await goals.create_commitment(
            subject_id=logged_in.subject_id, due_at=due, text="等待回执", timezone="UTC",
        )
        await goals.mark_delivery(mine.commitment_id, operation_id="op_old", delivery_state="uncertain")
    body = {"expected_due_at": due.isoformat(), "due_at": (due + timedelta(hours=1)).isoformat()}
    for item, status in [(other, 404), (mine, 409)]:
        answer = await logged_in.client.post(f"/v1/commitments/{item.commitment_id}/reschedule", json=body)
        assert answer.status_code == status
        [task] = await _tasks(item.commitment_id)
        assert task.available_at == due


@pytest.mark.parametrize("prior", ["candidate", "sent", "uncertain"])
async def test_old_opportunity_is_not_a_second_dispatch_channel(logged_in, prior):
    env = logged_in
    wid = await _window(env)
    now = utcnow()
    cid = await _reminder(env, now - timedelta(minutes=1), window_id=wid, minutes=None)
    async with session_scope() as db:
        db.add(ProactiveOpportunity(
            id="old", actor_id=env.settings.actor_id, subject_id=env.subject_id, kind="reminder",
            reason_code=REASON_COMMITMENT_DUE, source_event_id=f"commitment:{cid}",
            state=prior, expires_at=now + timedelta(hours=1), reason="先前已排入",
            draft_text="旧候选", sent_at=now if prior == "sent" else None,
            delivery_operation_id="existing" if prior != "candidate" else None,
        ))
        await db.flush()
        assert not await db.scalar(select(ProactiveOpportunity.id).where(optional_contact()))
    await worker.drain_outbox(only_topic="commitment.dispatch")
    async with session_scope() as db:
        op = await db.get_one(ProactiveOpportunity, "old")
        row = await db.get_one(CommitmentRow, cid)
        messages = list(await db.scalars(select(Message).where(Message.window_id == wid)))
        if prior == "candidate":
            assert len(messages) == 1 and op.state == "rejected" and op.draft_text is None
        else:
            assert not messages and row.delivery_operation_id == "existing"
            assert row.state == ("delivered" if prior == "sent" else "uncertain")
