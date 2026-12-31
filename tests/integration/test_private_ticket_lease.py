"""在隔离入口暂停选择、生成与发送，核对长请求和过期接管。"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from ling.domains.attention import tickets
from ling.domains.conversation.service import ConversationService, ReplyReceiptTarget
from ling.infra import coordination
from ling.infra.coordination import SpeakLeaseStore, TurnControlStore
from ling.infra.db import independent_session_scope
from ling.infra.models import AttentionTicketRow, Message, Turn, utcnow
from ling.kernel import attention_tickets_runtime as runtime
from ling.kernel import bridge
from ling.kernel import turn as turn_runtime
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.kernel.autonomy import CHOICE_PROMPT
from ling.kernel.bridge import WindowSendGate
from ling.kernel.self_recall import RECALL_PROMPT
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_attention_tickets import TicketRouter, _say, _sends, _setup
from tests.integration.test_onebot_loop import FakeOneBot
from tests.integration.test_tools_turn_wiring import _draft, _publish
from tests.integration.test_turn_lifecycle_logs import _events


async def _pause(logged_in, monkeypatch, at, *, burst=False, replacement=None):
    fake = await _setup(logged_in)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def pause(stage):
        calls.append(stage)
        if replacement and stage == "generate" and calls.count("generate") == 2:
            replacement[0].set()
            await asyncio.wait_for(replacement[1].wait(), 15)
        if at == stage and not entered.is_set():
            entered.set()
            await asyncio.wait_for(release.wait(), 12)

    async def stream(config, *, profile, messages, **kwargs):
        system = messages[0].content or ""
        if system.startswith("有人直接找你"):
            assert profile == "life.action" and "直接提醒" in messages[-1].content
            answer = '{"action":"look","index":1,"device":"phone"}'
        elif system == RECALL_PROMPT:
            answer = '{"action":"continue"}'
        elif CHOICE_PROMPT in system:
            await pause("choose")
            answer = json.dumps({"respond": True, "reason": "想接话", "length": "brief"})
        else:
            await pause("generate")
            answer = "收到。\n晚点一起聊。" if at == "after_receipt" else "晚点一起聊。"
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer, finish_reason="stop")

    async def pace(self, *, first: bool, typing_seconds: float = 0) -> float:
        await pause("send" if first else "after_receipt")
        return 0.0

    monkeypatch.setattr(logged_in.app.state.router, "stream", stream)
    monkeypatch.setattr(WindowSendGate, "pace", pace)
    if burst:
        assert (await _say(logged_in, "第一条和后面一起看", 83200))["accepted"]
    assert (await _say(logged_in, "我刚回来", 83201))["decision"] == "deferred_attention"
    now = utcnow() + timedelta(seconds=5)
    task = asyncio.create_task(process_due_tickets(logged_in.app, now=now))
    try:
        await asyncio.wait_for(entered.wait(), timeout=8)
    except BaseException:
        release.set()
        await task
        raise
    return fake, calls, release, task, now


@pytest.mark.parametrize("at", ["choose", "generate", "send", "after_receipt"])
async def test_replaced_ticket_cannot_continue_to_delivery(logged_in, monkeypatch, caplog, at):
    caplog.set_level(logging.INFO, logger="ling.kernel.bridge")
    followups = []
    record = bridge.InboundBridge._record_followup

    async def capture(self, decision, **kwargs):
        followups.append(kwargs["message_id"])
        await record(self, decision, **kwargs)

    monkeypatch.setattr(bridge.InboundBridge, "_record_followup", capture)
    fake, calls, release, task, now = await _pause(logged_in, monkeypatch, at)
    try:
        async with independent_session_scope() as other:
            [new] = await tickets.claim_due(other, now=now + tickets.LEASE)
        assert new.generation == 2
    finally:
        release.set()
        result = await asyncio.wait_for(task, timeout=10)
    async with independent_session_scope() as db:
        row = await db.scalar(select(AttentionTicketRow))
        assert row.state == "claimed" and row.claim_generation == new.generation
        assert not await tickets.ClaimedTicket(row.id, 1).renew(db)
    assert len(_sends(fake)) == int(at == "after_receipt")
    assert result == ["lost"]
    if at == "choose":
        assert "generate" not in calls

    assert await runtime._flush(logged_in.app, new, now=now + tickets.LEASE) == "done"
    async with independent_session_scope() as db:
        [turn] = (await db.scalars(select(Turn))).all()
        assert turn.state == "completed" and turn.attempt == 1 + int(at == "generate")
        [user, reply] = (await db.scalars(select(Message).order_by(Message.sequence))).all()
        assert user.handled_as == "replied" and user.attention_state == "seen"
        assert reply.delivery_confirmed_at and reply.attempt == turn.attempt
        assert reply.text == ("收到。\n" if at == "after_receipt" else "") + "晚点一起聊。"
    assert calls.count("choose") == 1 + int(at == "choose")
    assert len(_events(caplog, "reply_decision_made")) == len(followups) == 1
    assert len(_events(caplog, "turn_started")) == 1 + int(at == "generate")
    assert calls.count("generate") == 1 + int(at == "generate")
    sent = [str(call["body"]["message"]) for call in _sends(fake)]
    assert "晚点一起聊。" in sent[-1]
    if at == "after_receipt":
        assert "收到。" in sent[0] and "收到。" not in sent[-1]
    assert await process_due_tickets(logged_in.app, now=now + 2 * tickets.LEASE) == []
    assert len(_sends(fake)) == 1 + int(at == "after_receipt")


async def test_long_model_request_renews_only_its_own_ticket(logged_in, monkeypatch):
    monkeypatch.setattr(runtime, "_RENEW_INTERVAL", 0.025, raising=False)
    fake, calls, release, task, now = await _pause(logged_in, monkeypatch, "generate")
    try:
        halfway = now + tickets.LEASE / 2
        monkeypatch.setattr(tickets, "utcnow", lambda: halfway)
        async with asyncio.timeout(2):
            while True:
                async with independent_session_scope() as other:
                    row = await other.scalar(select(AttentionTicketRow))
                    if row.lease_until >= halfway + tickets.LEASE:
                        assert row.attempts == row.claim_generation == 1
                        assert await tickets.claim_due(other, now=now + tickets.LEASE) == []
                        break
                await asyncio.sleep(0.015)
    finally:
        release.set()
        result = await asyncio.wait_for(task, timeout=10)
    assert result == ["done"] and calls.count("generate") == len(_sends(fake)) == 1
    async with independent_session_scope() as db:
        row = await db.scalar(select(AttentionTicketRow))
        assert row.state == "done" and row.lease_until is None
        assert not await tickets.ClaimedTicket(row.id, 1).renew(db)


async def test_expired_owner_cannot_resurrect_or_finish(logged_in):
    await _setup(logged_in)
    assert (await _say(logged_in, "等一会儿", 83202))["accepted"]
    now = utcnow() + timedelta(seconds=5)
    expired = now + tickets.LEASE
    async with independent_session_scope() as db:
        [claim] = await tickets.claim_due(db, now=now)
        assert await claim.current(db, now=now)
        assert not await claim.current(db, now=expired)
        assert not await claim.renew(db, now=expired)
        assert not await tickets.finish(db, claim.ticket_id, claim.generation, now=expired)
        assert not await tickets.retry_later(db, claim.ticket_id, claim.generation, now=expired, error="late")
        [replacement] = await tickets.claim_due(db, now=expired)
        assert replacement.generation == 2


async def test_unavailable_connector_exhaustion_reports_cancellation(logged_in, monkeypatch):
    await _setup(logged_in)
    assert (await _say(logged_in, "忙完再看", 83203))["accepted"]
    monkeypatch.setattr(runtime, "_connector_for", lambda *args: (None, None))
    now = utcnow() + timedelta(seconds=5)
    for attempt in range(1, tickets.MAX_ATTEMPTS + 1):
        outcome = await process_due_tickets(logged_in.app, now=now)
        async with independent_session_scope() as db:
            row = await db.scalar(select(AttentionTicketRow))
            assert row.attempts == attempt
            assert row.last_error == "connector_unavailable"
            if attempt < tickets.MAX_ATTEMPTS:
                assert outcome == ["retry"] and row.state == "pending"
                now = row.due_at
            else:
                assert outcome == ["cancelled"] and row.state == "cancelled"


@pytest.mark.parametrize("at", ["choose", "generate", "send", "after_receipt"])
async def test_new_owner_can_complete_before_old_process_returns(logged_in, monkeypatch, at):
    fake, _, release, task, now = await _pause(logged_in, monkeypatch, at)
    try:
        # 另一个进程有自己的窗口节奏锁，两边只共享 PostgreSQL 和平台。
        monkeypatch.setattr(bridge, "_SEND_GATES", {})
        result = await asyncio.wait_for(
            process_due_tickets(logged_in.app, now=now + tickets.LEASE), 6,
        )
        assert result == ["done"]
        assert len(_sends(fake)) == 1 + int(at == "after_receipt")
    finally:
        release.set()
        old = await asyncio.wait_for(task, timeout=10)
    assert old == ["lost"]
    assert len(_sends(fake)) == 1 + int(at == "after_receipt")
    async with independent_session_scope() as db:
        [turn] = (await db.scalars(select(Turn))).all()
        assert turn.state == "completed" and turn.attempt == 1 + int(at == "generate")
        [reply] = (await db.scalars(select(Message).where(Message.role == "actor"))).all()
        assert reply.attempt == turn.attempt and reply.delivery_confirmed_at


@pytest.mark.parametrize("reason", ["stop", "external", "withdraw", "withdraw_first"])
async def test_takeover_cannot_override_stop_withdrawal_or_unconfirmed_effect(logged_in, monkeypatch, reason):
    stage = "send" if reason.startswith("withdraw") else "generate"
    fake, calls, release, task, now = await _pause(logged_in, monkeypatch, stage, burst=reason == "withdraw_first")
    try:
        async with independent_session_scope() as other:
            [turn] = (await other.scalars(select(Turn))).all()
            [new] = await tickets.claim_due(other, now=now + tickets.LEASE)
            if reason == "external":
                conversation = ConversationService(other)
                target = ReplyReceiptTarget(turn.window_id, turn.id, turn.attempt, None)
                key = await conversation.reserve_external_action(target)
                await conversation.begin_command(target, key)
            if reason.startswith("withdraw"):
                user = await other.scalar(select(Message).where(Message.role == "user").order_by(Message.sequence))
                user.retracted_at = utcnow()
        if reason == "stop":
            await TurnControlStore().request_stop(turn.id, turn.attempt)
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=10)

    await runtime._flush(logged_in.app, new, now=now + tickets.LEASE)
    assert not _sends(fake)
    assert calls.count("generate") == 1
    async with independent_session_scope() as db:
        saved = await db.get(Turn, turn.id)
        assert saved.attempt == 1
        if reason == "stop":
            assert saved.state == "stopped"


async def test_old_attempt_finishing_during_new_generation_cannot_release_its_floor(logged_in, monkeypatch):
    started, finish = asyncio.Event(), asyncio.Event()
    fake, calls, release, task, now = await _pause(
        logged_in, monkeypatch, "generate", replacement=(started, finish),
    )
    replacement = asyncio.create_task(process_due_tickets(logged_in.app, now=now + tickets.LEASE))
    try:
        await asyncio.wait_for(started.wait(), 4)
        release.set()
        assert await asyncio.wait_for(task, 5) == ["lost"]
        lease = await logged_in.app.state.speak_lease.snapshot(logged_in.settings.actor_id)
        assert lease["holder_window_id"]
    finally:
        release.set()
        finish.set()
        await asyncio.gather(task, replacement)
    assert replacement.result() == ["done"]
    assert calls.count("choose") == len(_sends(fake)) == 1


@pytest.mark.parametrize("other_finished", [True, False])
async def test_slow_first_response_can_only_use_a_free_floor(logged_in, monkeypatch, other_finished):
    monkeypatch.setattr(turn_runtime, "ARBITER_WAIT_STEPS", 2)
    monkeypatch.setattr(turn_runtime, "ARBITER_WAIT_SECONDS", 0)
    fake, calls, release, task, now = await _pause(logged_in, monkeypatch, "generate")
    try:
        late = now + timedelta(seconds=coordination.DEFAULT_LEASE_SECONDS + 1)
        assert late < now + tickets.LEASE

        class Clock(datetime):
            @classmethod
            def now(cls, tz=UTC):
                return late.astimezone(tz)

        monkeypatch.setattr(coordination, "datetime", Clock)
        other = SpeakLeaseStore()
        actor = logged_in.settings.actor_id
        args = dict(actor_id=actor, window_id="other_window", turn_id="other_turn")
        assert (await other.acquire(**args)).acquired
        if other_finished:
            assert await other.release(**args)
            assert not (await other.snapshot(actor))["holder_window_id"]
        else:
            # 已结算发言冲突，进程在结束票据前退出。下一副本不能重新发出被拦下的草稿。
            async def crash_before_finish(*args, **kwargs):
                return False

            monkeypatch.setattr(runtime, "finish", crash_before_finish)
    finally:
        release.set()
        result = await asyncio.wait_for(task, timeout=10)

    assert result == (["done"] if other_finished else ["lost"])
    assert calls.count("generate") == 1
    assert len(_sends(fake)) == int(other_finished)
    if not other_finished:
        assert (await other.snapshot(actor))["holder_window_id"] == "other_window"
        assert await other.release(**args)
        monkeypatch.setattr(runtime, "finish", tickets.finish)
        assert await process_due_tickets(logged_in.app, now=now + tickets.LEASE) == ["done"]
        assert not _sends(fake) and calls.count("choose") == calls.count("generate") == 1
    assert not (await other.snapshot(actor))["holder_window_id"]


@pytest.mark.parametrize("when", ["send", "after_receipt"])
async def test_rejected_part_retries_without_asking_the_role_again(logged_in, monkeypatch, when):
    fake, calls, release, task, now = await _pause(logged_in, monkeypatch, when)
    prefix = int(when == "after_receipt")
    fake._fail_after = len(fake.sent) + 1
    release.set()
    assert await asyncio.wait_for(task, 10) == ["retry"]
    first = _sends(fake)
    assert len(first) == 1 + prefix
    assert await process_due_tickets(logged_in.app, now=now + timedelta(seconds=20)) == ["done"]
    sent = _sends(fake)
    assert len(sent) == 2 + prefix
    assert sent[-1]["body"]["message"] == first[-1]["body"]["message"]
    assert calls.count("choose") == calls.count("generate") == 1
    async with independent_session_scope() as db:
        [reply] = (await db.scalars(select(Message).where(Message.role == "actor"))).all()
        assert reply.delivery_confirmed_at
        assert reply.text == ("收到。\n" if prefix else "") + "晚点一起聊。"


@pytest.mark.parametrize("when", ["send", "after_receipt"])
async def test_lost_platform_receipt_never_sends_the_same_part_again(logged_in, monkeypatch, when):
    handler = FakeOneBot.handler
    lose_reply = False

    async def lose_after_submit(self, request):
        nonlocal lose_reply
        result = await handler(self, request)
        if lose_reply and request.url.path.endswith("send_private_msg"):
            lose_reply = False
            raise httpx.ReadTimeout("未收到回执", request=request)
        return result

    monkeypatch.setattr(FakeOneBot, "handler", lose_after_submit)
    fake, calls, release, task, now = await _pause(logged_in, monkeypatch, when)
    lose_reply = True
    release.set()
    await asyncio.wait_for(task, timeout=10)
    assert not lose_reply and len(_sends(fake)) == 1 + int(when == "after_receipt")
    for delay in [20, 60]:
        await process_due_tickets(logged_in.app, now=now + timedelta(seconds=delay))
    assert len(_sends(fake)) == 1 + int(when == "after_receipt")
    assert calls.count("choose") == calls.count("generate") == 1
    async with independent_session_scope() as db:
        reply = await db.scalar(select(Message).where(Message.role == "actor"))
        if when == "after_receipt":
            assert reply.delivery_confirmed_at and reply.text == "收到。"
        else:
            assert not reply.delivery_confirmed_at


async def test_cancelled_processing_stops_renewal_and_remains_reclaimable(logged_in, monkeypatch):
    fake, _, release, task, now = await _pause(logged_in, monkeypatch, "choose")
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    finally:
        release.set()
    async with independent_session_scope() as db:
        row = await db.scalar(select(AttentionTicketRow))
        assert all(t.get_name() != f"ticket-renew:{row.id}" for t in asyncio.all_tasks())
        assert row.state == "claimed" and await tickets.claim_due(db, now=now) == []
    assert await process_due_tickets(logged_in.app, now=now + tickets.LEASE) == ["done"]
    assert len(_sends(fake)) == 1


async def test_reclaim_after_committed_silence_does_not_ask_for_another_choice(logged_in, monkeypatch):
    fake = await _setup(logged_in)
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"private_may_stay_silent": True}}))
    router = TicketRouter(reply='{"respond":false,"reason":"先不回","length":"brief"}')
    monkeypatch.setattr(logged_in.app.state, "router", router)
    for index, text in enumerate(["发过来了", "有空再看"]):
        assert (await _say(logged_in, text, 83204 + index))["decision"] == "deferred_attention"
    now = utcnow() + timedelta(seconds=5)

    async def interrupted_finish(*args, **kwargs):
        return False

    monkeypatch.setattr(runtime, "finish", interrupted_finish)
    assert await process_due_tickets(logged_in.app, now=now) == ["lost"]
    assert len(router.calls) == 2 and router.calls[0]["profile"] == "life.action"
    monkeypatch.setattr(runtime, "finish", tickets.finish)
    await process_due_tickets(logged_in.app, now=now + tickets.LEASE)
    assert len(router.calls) == 2 and not _sends(fake)
    async with independent_session_scope() as db:
        rows = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        assert len(rows) == 2 and all(r.seen_at and r.handled_as == "ignored" for r in rows)
        assert (await db.scalar(select(AttentionTicketRow))).state == "done"
