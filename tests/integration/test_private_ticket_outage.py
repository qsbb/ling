"""模型在任何输出之前不可用，和已经做出选择、产生内容或动作的情形分开。"""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.attention import tickets
from ling.inbound_diagnostics import recent_inbound
from ling.infra.db import independent_session_scope
from ling.infra.models import ActorEvent, AttentionTicketRow, Message, Turn, utcnow
from ling.kernel import attention_tickets_runtime as runtime
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.kernel.autonomy import CHOICE_PROMPT
from ling.kernel.bridge import WindowSendGate
from ling.kernel.self_recall import RECALL_PROMPT
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk, ModelError, ModelErrorKind
from tests.integration.test_attention_tickets import _say, _sends, _setup
from tests.integration.test_tools_turn_wiring import _draft, _publish


async def _outage(env, monkeypatch, *, choice_ok=False, mode="unavailable"):
    fake = await _setup(env)
    if mode == "silent":
        await _publish(env, await _draft(env, {"dialogue": {"private_may_stay_silent": True}}))
    failed = True
    calls = []

    async def stream(config, *, profile, messages, **kwargs):
        system = messages[0].content or ""
        if system.startswith("有人直接找你"):
            assert profile == "life.action" and "直接提醒" in messages[-1].content
            answer = '{"action":"look","index":1,"device":"phone"}'
        elif system == RECALL_PROMPT:
            answer = '{"action":"continue"}'
        elif CHOICE_PROMPT in system:
            calls.append("choose")
            if failed and not choice_ok:
                if mode == "choice_timeout":
                    raise ModelError(ModelErrorKind.timeout, "判断超时")
                if mode == "choice_chunk":
                    yield ModelChunk(delta="{"), StreamOutcome(delivered_any=True)
                raise ModelError(ModelErrorKind.unavailable, "临时离线")
            answer = json.dumps({"respond": failed or mode != "silent", "reason": "想接话", "length": "brief"})
        else:
            calls.append("generate")
            if failed:
                if mode in {"text", "stopped"}:
                    yield ModelChunk(delta="还在"), StreamOutcome(delivered_any=True)
                    if mode == "stopped":
                        async with independent_session_scope() as session:
                            tid = await session.scalar(select(Turn.id))
                        assert env.app.state.cancels.stop(tid)
                        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text="还在")
                        return
                if mode == "tool":
                    yield ModelChunk(), StreamOutcome(tool_call_proposed=True)
                kind = {
                    "auth": ModelErrorKind.auth, "quota": ModelErrorKind.quota_exhausted,
                    "timeout": ModelErrorKind.timeout, "config": ModelErrorKind.unsupported,
                }.get(mode, ModelErrorKind.unavailable)
                raise ModelError(
                    kind, "模拟离线", retriable=mode != "permanent", http_status=429 if mode == "rate" else None,
                    diagnostic_code="quota_unavailable" if mode == "unknown_quota" else "",
                )
            answer = "我回来啦。"
        yield ModelChunk(delta=answer), StreamOutcome(delivered_any=True)
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer, finish_reason="stop")

    def restore():
        nonlocal failed
        failed = False

    async def pace(self, **kwargs):
        return 0.0

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    monkeypatch.setattr(WindowSendGate, "pace", pace)
    for index, text in enumerate(["有空吗", "想和你说个事"]):
        assert (await _say(env, text, 84101 + index))["decision"] == "deferred_attention"
    now = utcnow() + timedelta(seconds=5)
    result = await process_due_tickets(env.app, now=now)
    return fake, result, calls, restore, now


@pytest.mark.parametrize("choice_ok", [False, True])
async def test_retry_only_missing_step_after_unavailable_provider(logged_in, monkeypatch, choice_ok):
    fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, choice_ok=choice_ok)
    assert result == ["retry"] and not _sends(fake)
    assert calls == ["choose", "generate"]
    async with independent_session_scope() as db:
        ticket = await db.scalar(select(AttentionTicketRow))
        assert ticket.state == "pending" and ticket.attempts == 1
        rows = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        assert len(rows) == 2 and all(bool(r.seen_at) == choice_ok for r in rows)
        assert {r.handled_as for r in rows} == {"failed"}
        [turn] = (await db.scalars(select(Turn))).all()
        assert turn.state == "failed" and turn.attempt == 1
        due = ticket.due_at
        items = (await recent_inbound(db, 10))["items"]
        assert len(items) == 2
        assert all(item["current"]["reason"] == "ticket_retry" and item["current"]["next_check_at"]
                   and item["history"][-1]["status"] == "provider_failed" for item in items)
    restore()
    assert await process_due_tickets(logged_in.app, now=due - timedelta(milliseconds=1)) == []
    assert await process_due_tickets(logged_in.app, now=due) == ["done"]
    assert await process_due_tickets(logged_in.app, now=now + timedelta(hours=1)) == []
    assert calls.count("choose") == (1 if choice_ok else 2)
    assert calls.count("generate") == 2 and len(_sends(fake)) == 1
    async with independent_session_scope() as db:
        [saved] = (await db.scalars(select(Turn))).all()
        assert saved.id == turn.id and saved.attempt == 2 and saved.state == "completed"
        [a, b, reply] = (await db.scalars(select(Message).order_by(Message.sequence))).all()
        assert a.seen_at and b.seen_at and a.handled_as == b.handled_as == "replied"
        assert all(item["current"]["status"] == "delivered" for item in (await recent_inbound(db, 10))["items"])
        assert reply.attempt == 2 and reply.text == "我回来啦。" and reply.delivery_confirmed_at


@pytest.mark.parametrize("mode", [
    "auth", "quota", "unknown_quota", "permanent", "config", "timeout", "text", "tool",
    "rate", "choice_timeout", "choice_chunk", "stopped",
])
async def test_other_failures_do_not_buy_another_generation(logged_in, monkeypatch, mode):
    fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, mode=mode)
    assert result != ["retry"]
    restore()
    assert await process_due_tickets(logged_in.app, now=now + timedelta(hours=1)) == []
    assert not _sends(fake) and calls.count("generate") == 1
    if mode == "stopped":
        async with independent_session_scope() as db:
            assert await db.scalar(select(Turn.state)) == "stopped"
            assert set(await db.scalars(select(Message.handled_as).where(Message.role == "user"))) == {"stopped"}


@pytest.mark.parametrize("mode", ["text", "tool", "auth", "timeout", "permanent"])
async def test_crash_after_failure_does_not_make_it_retryable(logged_in, monkeypatch, mode):
    async def crash_before_close(*args, **kwargs):
        return False

    monkeypatch.setattr(runtime, "finish", crash_before_close)
    fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, mode=mode, choice_ok=True)
    assert result == ["lost"]
    monkeypatch.setattr(runtime, "finish", tickets.finish)
    restore()
    assert await process_due_tickets(logged_in.app, now=now + tickets.LEASE) == ["done"]
    assert calls == ["choose", "generate"] and not _sends(fake)


@pytest.mark.parametrize("old", [True, False])
async def test_retraction_stops_retries_for_the_original_set(logged_in, monkeypatch, old):
    fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, choice_ok=True)
    assert result == ["retry"]
    async with independent_session_scope() as db:
        rows = (await db.scalars(select(Message).where(Message.role == "user").order_by(Message.sequence))).all()
        rows[0 if old else -1].retracted_at = utcnow()
    restore()
    assert await process_due_tickets(logged_in.app, now=now + timedelta(minutes=1)) == ["cancelled"]
    assert calls == ["choose", "generate"] and not _sends(fake)


@pytest.mark.parametrize("new_input", [True, False])
async def test_recovered_choice_may_still_decline_to_speak(logged_in, monkeypatch, new_input):
    fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, choice_ok=new_input, mode="silent")
    assert result == ["retry"]
    if new_input:
        assert (await _say(logged_in, "不用回了", 84103))["decision"] == "deferred_attention"
    restore()
    assert await process_due_tickets(logged_in.app, now=now + timedelta(minutes=1)) == ["done"]
    assert calls == ["choose", "generate", "choose"] and not _sends(fake)
    async with independent_session_scope() as db:
        rows = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        assert len(rows) == 2 + int(new_input)
        assert all(r.seen_at and r.handled_as == "ignored" for r in rows)


async def test_outage_uses_ticket_backoff_and_stops_on_exhaustion(logged_in, monkeypatch):
    fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, choice_ok=True)
    assert result == ["retry"]
    for attempt in range(2, tickets.MAX_ATTEMPTS + 1):
        async with independent_session_scope() as db:
            row = await db.scalar(select(AttentionTicketRow))
            assert row.state == "pending" and row.attempts == attempt - 1
            assert row.due_at - row.updated_at == timedelta(seconds=5 * (2 ** (attempt - 2)))
        status = await process_due_tickets(logged_in.app, now=row.due_at)
        assert status == (["retry"] if attempt < tickets.MAX_ATTEMPTS else ["cancelled"])
    restore()
    assert await process_due_tickets(logged_in.app, now=now + timedelta(hours=1)) == []
    assert calls == ["choose", *(["generate"] * tickets.MAX_ATTEMPTS)] and not _sends(fake)
    async with independent_session_scope() as db:
        assert await db.scalar(select(Turn.attempt)) == tickets.MAX_ATTEMPTS
        assert all(item["current"]["status"] == "provider_failed"
                   for item in (await recent_inbound(db, 10))["items"])


@pytest.mark.parametrize("choice_ok", [False, True])
@pytest.mark.parametrize("interruption", ["connector", "crash"])
async def test_retry_step_survives_non_model_interruption(logged_in, monkeypatch, choice_ok, interruption):
    async def crash_before_retry(*args, **kwargs):
        return None

    with monkeypatch.context() as pause:
        if interruption == "crash":
            pause.setattr(runtime, "retry_later", crash_before_retry)
        fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, choice_ok=choice_ok)
        if interruption == "crash":
            assert result == ["lost"]
        else:
            assert result == ["retry"]
            pause.setattr(runtime, "_connector_for", lambda *_: (None, None))
            assert await process_due_tickets(logged_in.app, now=now + timedelta(minutes=1)) == ["retry"]
    restore()
    assert await process_due_tickets(logged_in.app, now=now + tickets.LEASE) == ["done"]
    assert calls.count("choose") == (1 if choice_ok else 2)
    assert calls.count("generate") == 2 and len(_sends(fake)) == 1
    async with independent_session_scope() as db:
        [saved] = (await db.scalars(select(Turn))).all()
        assert saved.state == "completed" and saved.attempt == 2


@pytest.mark.parametrize("change", ["actor", "window", "malformed", "expired", "attempt", "stop"])
async def test_retry_needs_the_original_failed_attempt(logged_in, monkeypatch, change):
    fake, result, calls, restore, now = await _outage(logged_in, monkeypatch, choice_ok=True)
    assert result == ["retry"]
    async with independent_session_scope() as db:
        [event] = (await db.scalars(select(ActorEvent).where(ActorEvent.type == "turn.failed"))).all()
        assert event.payload["ticket_retry"] == "generation"
        if change == "actor":
            event.actor_id = "actor_elsewhere"
        elif change == "window":
            event.payload = {**event.payload, "window_id": "win_elsewhere"}
        elif change == "expired":
            event.valid_until = utcnow() - timedelta(minutes=1)
        elif change == "stop":
            from ling.infra.coordination import TurnControlStore

            await TurnControlStore().request_stop(event.causation_id, 1)
        else:
            event.payload = {**event.payload, "attempt": 2 if change == "attempt" else "1"}
    restore()
    assert await process_due_tickets(logged_in.app, now=now + tickets.LEASE) == ["done"]
    assert calls == ["choose", "generate"] and not _sends(fake)
