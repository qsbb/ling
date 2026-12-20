"""Lose the real database acknowledgement before a platform consumer sees a turn."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra import db
from ling.infra.models import ActorEvent, Message, Operation, Window, utcnow
from ling.kernel import platform_turn, turn_settlement
from ling.kernel.turn_settlement import TurnSettlement, TurnStreamEvent
from tests.integration import test_attention_reply_delivery as groups
from tests.integration import test_onebot_loop as onebot
from tests.integration.turn_commit_fault import interrupt_completion


def _miss_first_read(monkeypatch):
    lost = []

    async def unavailable(self, session, **kwargs):
        lost.append((self.target, self.event_id, self.result))
        raise ConnectionError("independent lookup briefly unavailable")

    monkeypatch.setattr(TurnSettlement, "_resolve", unavailable)
    return lost


@pytest.mark.parametrize("shared_log", [True, False])
@pytest.mark.parametrize("background", [True, False])
@pytest.mark.parametrize("withdrawn", [True, False])
async def test_inbound_recovers_a_committed_message_only_if_still_authorized(
    logged_in, monkeypatch, shared_log, background, withdrawn,
):
    env = logged_in
    assert env.app.state.stream_log is not None
    if not shared_log:
        monkeypatch.setattr(env.app.state, "stream_log", None)
    wire = onebot.FakeOneBot()
    connector = onebot._install(env, wire)
    await onebot._bind(env)
    monkeypatch.setattr("ling.capabilities.chunking.PART_DELAY_SECONDS", 0)
    lost = _miss_first_read(monkeypatch)
    verify = turn_settlement.recheck_private_result
    saved = platform_turn.saved_result
    attempts, lookups = [], []
    waiting = background

    async def withdraw(tid):
        async with db.session_scope() as session:
            user = (await session.scalars(select(Message).filter_by(turn_id=tid, role="user"))).one()
            user.retracted_at = utcnow()

    async def observe(item):
        if withdrawn and not background:
            await withdraw(item.data["turn_id"])
        candidate = await verify(item)
        attempts.append((item, candidate, await verify(item)))
        return candidate

    async def read(session, target, actor_id, candidate=None, **kwargs):
        lookups.append((target.turn_id, waiting, kwargs.get("subject_id")))
        if waiting:
            return TurnStreamEvent("turn.checking")
        return await saved(session, target, actor_id, candidate, **kwargs)

    monkeypatch.setattr(turn_settlement, "recheck_private_result", observe)
    monkeypatch.setattr(platform_turn, "saved_result", read)
    incoming = onebot._event_body()
    with interrupt_completion(env, monkeypatch, "ack") as hits:
        response = await onebot._post(env, incoming)
    assert hits == ["ack"] and response.is_success
    (target, event_id, original), = lost
    tid = target.turn_id
    (item, candidate, second), = attempts
    assert item.event == "turn.checking" and item.data["attempt"] == target.attempt == 1 and second is None
    assert lookups == [(tid, background, env.subject_id)]
    async with db.independent_session_scope() as session:
        event = await session.get_one(ActorEvent, event_id)
        reply = await session.get_one(Message, event.payload["message_id"])
        window = await session.get_one(Window, target.window_id)
        assert event.causation_id == reply.turn_id == tid and reply.text
        assert reply.text not in str(item.data) and reply.text not in repr(item)
        assert "message" not in item.data and "staged_reply" not in item.data
        if not shared_log:
            assert candidate is (None if withdrawn and not background else original)
        if background:
            pending = (await session.scalars(select(Operation).filter_by(kind="turn.checking"))).one()
            assert pending.payload["turn_id"] == tid and reply.text not in str(pending.payload)

    if background:
        assert not wire.sent and not response.json()["delivered"]
        connector._ling_instance_key = window.trusted_instance_key
        monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
        await worker.handle_delivery_reconcile({})
        assert len(lookups) >= 2 and not wire.sent
        if withdrawn:
            await withdraw(tid)
        waiting = False
        await worker.handle_delivery_reconcile({})
        async with db.independent_session_scope() as session:
            marker = await session.get_one(Operation, pending.id)
            assert marker.state == ("cancelled" if withdrawn else "succeeded")
    else:
        assert response.json()["delivered"] is not withdrawn

    first_send = list(wire.sent)
    await worker.handle_delivery_reconcile({})
    await onebot._post(env, incoming)
    assert wire.sent == first_send and len(lost) == len(attempts) == 1
    if withdrawn:
        assert not wire.sent
    else:
        parts = [part["data"]["text"] for call in wire.sent for part in call["body"]["message"]]
        assert parts and "".join("".join(parts).split()) == "".join(reply.text.split())


@pytest.mark.parametrize("outcome", ["confirmed", "withdrawn", "unavailable"])
async def test_worker_can_only_promote_the_verified_local_draft(logged_in, monkeypatch, outcome):
    router, connector = groups._install(monkeypatch)
    window = await groups._group_window(logged_in)
    source, = await groups._seed_unseen(window, ["资料看到了吗"])
    lost = _miss_first_read(monkeypatch)
    verify = turn_settlement.recheck_private_result
    reads = []

    async def observe(item):
        if outcome == "withdrawn":
            async with db.session_scope() as session:
                (await session.get_one(Message, source)).retracted_at = utcnow()
        result = None if outcome == "unavailable" else await verify(item)
        reads.append((item, result))
        return result

    monkeypatch.setattr(turn_settlement, "recheck_private_result", observe)
    with interrupt_completion(logged_in, monkeypatch, "ack") as hits:
        await worker.handle_attention_tick({})
    assert hits == ["ack"]
    (target, event_id, original), = lost
    draft = original.data["staged_reply"]
    (checking, candidate), = reads
    assert checking.event == "turn.checking" and "staged_reply" not in checking.data
    assert draft.text not in str(checking.data) and draft.text not in repr(checking)
    assert candidate is (original if outcome == "confirmed" else None)
    await worker.handle_delivery_reconcile({})
    await worker.handle_delivery_reconcile({})
    assert router.reply_calls == 1
    async with db.independent_session_scope() as session:
        event = await session.get_one(ActorEvent, event_id)
        assert event.payload["staged"] is True and event.payload["message_id"] is None
        replies = await session.scalars(select(Message).filter_by(turn_id=target.turn_id, role="actor"))
        if outcome == "confirmed":
            assert [item.text for item in connector.sent] == [draft.text]
            assert [row.id for row in replies] == [draft.message_id]
        else:
            assert not connector.sent and not replies.all()
            if outcome == "unavailable":
                pending = (await session.scalars(select(Operation).filter_by(kind="turn.checking"))).one()
                assert pending.payload["turn_id"] == target.turn_id and draft.text not in str(pending.payload)
