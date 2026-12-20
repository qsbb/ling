"""Queue loss must not decide whether a platform reply was delivered."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorEvent,
    AttentionPollLogRow,
    DeferredReply,
    Message,
    Operation,
    Turn,
    utcnow,
)
from ling.kernel import turn_settlement
from ling.kernel.turn import ActorSequencer
from ling.kernel.turn_settlement import TurnSettlement, TurnStreamEvent
from tests.integration import test_attention_reply_delivery as groups
from tests.integration import test_deferred_reply_flow as deferred
from tests.integration import test_onebot_loop as onebot

pytestmark = pytest.mark.w0_web


def _lose_completion(monkeypatch, mode):
    """Drop the post-commit notification at the real queue boundary."""
    monkeypatch.setattr("ling.capabilities.chunking.PART_DELAY_SECONDS", 0)
    original = TurnSettlement._publish
    candidates = {}
    commit = ActorSequencer.commit_event

    async def save(self, **kwargs):
        if kwargs["type"] == "turn.completed":
            payload = kwargs["payload"]
            if mode == "unverified":
                for key in ("suppressed", "staged", "message_id"):
                    payload.pop(key, None)
            else:
                payload.setdefault("suppressed", False)
                payload.setdefault("staged", mode == "private")
                if "message_id" not in payload:
                    payload["message_id"] = await self._session.scalar(select(Message.id).filter_by(
                        turn_id=payload["turn_id"], role="actor", attempt=payload["attempt"],
                    ))
        return await commit(self, **kwargs)

    monkeypatch.setattr(ActorSequencer, "commit_event", save)

    def publish(self, result):
        if result.event != "turn.completed":
            return original(self, result)
        identity = dict(turn_id=self.target.turn_id, attempt=self.target.attempt)
        result.data.update(identity)
        candidates[self.target.turn_id] = result
        if mode in {"stale", "unbound", "missing_turn"}:
            wrong = {"attempt": 2, "turn_id": self.target.turn_id}
            if mode == "unbound":
                wrong = {"turn_id": self.target.turn_id}
            elif mode == "missing_turn":
                wrong = {"attempt": 1}
            self.queue.put_nowait(TurnStreamEvent("turn.completed", {
                **wrong, "state": "completed", "message": {"text": "错误尝试"},
            }))
        elif mode != "eof":
            self.queue.put_nowait(TurnStreamEvent("turn.checking", identity))

    async def recheck(item):
        if mode == "private":
            return candidates[item.data["turn_id"]]
        return None

    monkeypatch.setattr(TurnSettlement, "_publish", publish)
    monkeypatch.setattr(turn_settlement, "recheck_private_result", recheck, raising=False)
    return candidates


@pytest.mark.parametrize("mode", ["checking", "eof", "stale", "unbound", "missing_turn"])
async def test_inbound_uses_only_committed_attempt_after_queue_loss(logged_in, monkeypatch, mode):
    platform = onebot.FakeOneBot()
    onebot._install(logged_in, platform)
    await onebot._bind(logged_in)
    candidates = _lose_completion(monkeypatch, mode)
    response = (await onebot._post(logged_in, onebot._event_body())).json()
    turn_id, = candidates
    assert response["delivered"], response
    async with session_scope() as db:
        actor = (await db.scalars(select(Message).filter_by(turn_id=turn_id, role="actor"))).one()
        assert actor.attempt == 1 and actor.text and actor.text != "错误尝试"
        parts = [part["data"]["text"] for call in platform.sent for part in call["body"]["message"]]
        assert parts and "".join("".join(parts).split()) == "".join(actor.text.split())
        assert (await db.scalars(select(Message.handled_as).filter_by(turn_id=turn_id, role="user"))).one() == "replied"


@pytest.mark.parametrize("mode", ["private", "checking"])
async def test_staged_group_needs_original_confirmed_candidate(logged_in, monkeypatch, mode):
    router, connector = groups._install(monkeypatch)
    window = await groups._group_window(logged_in)
    target, = await groups._seed_unseen(window, ["资料看到了吗"])
    candidates = _lose_completion(monkeypatch, mode)
    await worker.handle_attention_tick({})
    turn_id, = candidates
    draft = candidates[turn_id].data["staged_reply"]
    async with session_scope() as db:
        source = await db.get_one(Message, target)
        log = (await db.scalars(select(AttentionPollLogRow).filter_by(window_id=window))).one()
        messages = list(await db.scalars(select(Message).filter_by(turn_id=turn_id, role="actor")))
        if mode == "private":
            assert [item.text for item in connector.sent] == [draft.text]
            assert [item.id for item in messages] == [draft.message_id]
            assert (source.handled_as, log.decision) == ("replied", "replied")
        else:
            assert (source.handled_as, log.decision) == ("pending", "checking")
            marker = (await db.scalars(select(Operation).filter_by(kind="turn.checking"))).one()
            assert marker.payload["turn_id"] == turn_id and draft.text not in str(marker.payload)
            assert not messages and not connector.sent
    await worker.handle_delivery_reconcile({})
    assert router.reply_calls == 1 and len(connector.sent) == int(mode == "private")


async def test_deferred_missing_confirmation_will_recheck_without_fallback(web_env, monkeypatch):
    router = deferred._CountingRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    await deferred._web_window()
    await deferred._user_message("win_def", sequence=1)
    job = await deferred._schedule(delay_ms=1000, now=utcnow() - timedelta(seconds=2))
    candidates = _lose_completion(monkeypatch, "unverified")
    await worker.handle_deferred_reply_sweep({})
    turn_id, = candidates
    async with session_scope() as db:
        row = await db.get_one(DeferredReply, job.id)
        assert not row.fallback_used and row.state in {"claimed", "uncertain"}
        event = (await db.scalars(select(ActorEvent).filter_by(causation_id=turn_id, type="turn.completed"))).one()
        actor = (await db.scalars(select(Message).filter_by(turn_id=turn_id, role="actor"))).one()
        event.payload = {**event.payload, "suppressed": False, "staged": False, "message_id": actor.id}
    await worker.handle_deferred_reply_sweep({})
    await worker.handle_deferred_reply_sweep({})
    assert router.calls == 1 and await deferred._actor_messages("win_def") == [router.reply]
    async with session_scope() as db:
        row = await db.get_one(DeferredReply, job.id)
        assert row.state == "delivered" and row.delivered_turn_id == turn_id and not row.fallback_used
        assert (await db.get_one(Turn, turn_id)).state == "completed"


@pytest.mark.parametrize("withdraw", [False, True])
async def test_worker_can_finish_unverified_inbound_after_restart(logged_in, monkeypatch, withdraw):
    from unittest.mock import AsyncMock

    platform = onebot.FakeOneBot()
    connector = onebot._install(logged_in, platform)
    await onebot._bind(logged_in)
    candidates = _lose_completion(monkeypatch, "unverified")
    event = onebot._event_body()
    response = (await onebot._post(logged_in, event)).json()
    turn_id, = candidates
    assert response["handled_as"] == "pending" and not response["delivered"] and not platform.sent
    await onebot._post(logged_in, event)
    assert not platform.sent and len(candidates) == 1
    await worker.handle_delivery_reconcile({})
    async with session_scope() as db:
        marker = (await db.scalars(select(Operation).filter_by(kind="turn.checking"))).one()
        actor = (await db.scalars(select(Message).filter_by(turn_id=turn_id, role="actor"))).one()
        source = (await db.scalars(select(Message).filter_by(turn_id=turn_id, role="user"))).one()
        assert source.handled_as == "pending" and actor.text not in str(marker.payload)
        saved = (await db.scalars(select(ActorEvent).filter_by(causation_id=turn_id, type="turn.completed"))).one()
        saved.payload = {**saved.payload, "suppressed": False, "staged": False, "message_id": actor.id}
        if withdraw:
            source.retracted_at = utcnow()
        window = await db.get_one(groups.Window, actor.window_id)
        connector._ling_instance_key = window.trusted_instance_key
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    await worker.handle_delivery_reconcile({})
    sent = list(platform.sent)
    await worker.handle_delivery_reconcile({})
    assert platform.sent == sent and bool(sent) != withdraw
    async with session_scope() as db:
        restored = await db.get_one(Operation, marker.id)
        assert restored.state == ("cancelled" if withdraw else "succeeded")
        if not withdraw:
            assert (await db.get_one(Message, source.id)).handled_as == "replied"


async def test_checking_decisions_attempts_and_contiguous_receipts(web_env):
    from ling.domains.conversation.service import ReplyReceiptTarget
    from ling.infra.models import DeliveryReceiptRow, Window
    from ling.kernel.platform_turn import saved_result

    await deferred._web_window()
    async with session_scope() as db:
        turn = Turn(id="attempts", window_id="win_def", state="completed", client_turn_id="test", attempt=2)
        event = ActorEvent(
            id="e", actor_id="actor_ling", window_id="win_def", persona_id="persona_ling", revision=1,
            type="turn.completed", origin="model_inference", causation_id=turn.id, visibility="subject_private",
        )
        db.add_all([turn, event])
        target = ReplyReceiptTarget("win_def", turn.id, 2, None)

        async def read(**payload):
            event.payload = dict(turn_id=turn.id, attempt=2, window_id=turn.window_id) | payload
            result = await saved_result(db, target, "actor_ling")
            return result.event, result.data

        old = ReplyReceiptTarget("win_def", turn.id, 1, None)
        assert (await saved_result(db, old, "actor_ling")).event == "turn.superseded"
        assert (await read(attempt=1, decision="silence"))[0] == "turn.checking"
        assert (await read(decision="silence"))[1]["decision"] == "silence"
        assert (await read(recall_result={"state": "recalled"}))[1]["decision"] == "recall"
        assert (await read(deferred={"delay_id": "later"}))[1]["deferred"] == {"delay_id": "later"}
        assert (await read(suppressed=True))[1]["decision"] == "deferred_by_floor"
        assert (await read(chars=15, staged=True))[0] == "turn.checking"
        window = await db.get_one(Window, "win_def")
        for ordinal in (2, 1):
            op = Operation(id=f"op{ordinal}", kind="delivery", state="succeeded", actor_id="actor_ling", subject_id="subj_a", payload={
                "reply_attempt": 2, "reply_plan": "plan_attempts", "part_ordinal": ordinal,
                "parts_total": 2, "window_ref": window.platform_reference, "channel": window.channel,
            })
            db.add_all([op, DeliveryReceiptRow(id=f"rcpt{ordinal}", operation_id=op.id,
                                              channel=window.channel, state="delivered")])
            assert (await read())[1]["parts_sent"] == (0 if ordinal == 2 else 2)
        db.add(DeliveryReceiptRow(id="late", operation_id=op.id, channel=window.channel, state="failed"))
        assert (await read())[1]["parts_sent"] == 2
        op.payload = {**op.payload, "reply_attempt": 1}
        assert (await read())[0] == "turn.checking"


@pytest.mark.parametrize("invalid", ["expired", "recalled", "subject"])
async def test_checked_inbound_requires_live_event_and_reply(logged_in, monkeypatch, invalid):
    from unittest.mock import AsyncMock

    platform = onebot.FakeOneBot()
    connector = onebot._install(logged_in, platform)
    await onebot._bind(logged_in)
    candidates = _lose_completion(monkeypatch, "unverified")
    response = (await onebot._post(logged_in, onebot._event_body())).json()
    assert response["handled_as"] == "pending"
    turn_id, = candidates
    async with session_scope() as db:
        actor = (await db.scalars(select(Message).filter_by(turn_id=turn_id, role="actor"))).one()
        event = (await db.scalars(select(ActorEvent).filter_by(causation_id=turn_id, type="turn.completed"))).one()
        event.payload = {**event.payload, "suppressed": False, "staged": False, "message_id": actor.id}
        if invalid == "expired":
            event.valid_until = utcnow() - timedelta(seconds=1)
        elif invalid == "recalled":
            actor.recall_attempted_at = utcnow()
        else:
            event.subject_id = "different"
        window = await db.get_one(groups.Window, actor.window_id)
        connector._ling_instance_key = window.trusted_instance_key
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    await worker.handle_delivery_reconcile({})
    assert not platform.sent
    async with session_scope() as db:
        marker = (await db.scalars(select(Operation).filter_by(kind="turn.checking"))).one()
        assert marker.state in {"cancelled", "proposed"}


async def test_expired_checking_jobs_outside_batch_never_fail_or_regenerate(web_env, monkeypatch):
    from ling.domains.goals import delivery_reconcile

    monkeypatch.setattr(delivery_reconcile, "RECONCILE_BATCH", 1)
    now = utcnow()
    async with session_scope() as db:
        for i, reason in enumerate(("turn_checking", "turn_dispatching")):
            db.add(DeferredReply(
                id=f"waiting-{i}", actor_id="actor_ling", window_id="window", source_turn_id=f"source-{i}",
                state="claimed", reason=reason, chosen_due_at=now - timedelta(minutes=10),
                hard_deadline_at=now - timedelta(minutes=5), lease_until=now - timedelta(seconds=30),
                model_started_at=now - timedelta(minutes=9),
            ))
    await worker.handle_deferred_reply_sweep({})
    async with session_scope() as db:
        rows = list(await db.scalars(select(DeferredReply).order_by(DeferredReply.id)))
        assert [(row.state, row.reason) for row in rows] == [
            ("uncertain", "turn_checking"), ("uncertain", "turn_dispatching"),
        ]
