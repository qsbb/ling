"""Scheduled contact can use only read messages and responses to the actual request."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    IdempotencyKey,
    MemorySourceForgetMarker,
    Message,
    ProactiveOpportunity,
    Window,
)
from ling.kernel.agenda_contact_feedback import (
    record_native_contact_feedback,
    verified_contact_feedback,
)
from ling.kernel.bridge import PLATFORM_MESSAGE_ID_SCOPE, InboundBridge
from tests.integration import test_agenda_contact_feedback as feedback
from tests.integration.test_autonomous_agenda_contact import ContactRouter, _window
from tests.integration.test_scheduled_contact import START, _clock, _sent

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("attention", ["unseen", "missed"])
async def test_default_window_waits_for_read_before_either_prompt(logged_in, monkeypatch, attention):
    action = await _window(logged_in, monkeypatch)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    async with session_scope() as db:
        source = await db.scalar(select(Message).where(Message.window_id == "b", Message.role == "user"))
        source.attention_state, source.seen_at = attention, None
        message_id, text = source.id, source.text

    await worker.handle_scheduled_contact({})
    assert not router.requests and not await _sent()
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, action)
        assert row.state == "candidate" and row.draft_text is None
        source = await db.get_one(Message, message_id)
        assert source.attention_state == attention and source.seen_at is None
        source.attention_state, source.seen_at = "seen", START + timedelta(minutes=1)

    _clock(monkeypatch, START + timedelta(minutes=10))
    await worker.handle_scheduled_contact({})
    internal, recipient = router.requests
    assert text in str(internal) and text in str(recipient)
    assert len(await _sent()) == 1


async def test_default_window_rechecks_unread_before_sending_bound_draft(logged_in, monkeypatch):
    action = await _window(logged_in, monkeypatch)
    router = ContactRouter()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    _clock(monkeypatch, START)
    await worker.handle_proactive_draft({})
    internal, recipient = router.requests
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, action)
        assert row.state == "bound_candidate" and row.draft_text
        old = await db.scalar(select(Message).where(Message.window_id == "b", Message.role == "user"))
        assert old.text in str(internal) and old.text in str(recipient)
        # A delayed event with identical text leaves the rendered context unchanged.
        # Only the unread metadata should stop delivery.
        db.add(Message(
            id="late-message", window_id="b", role="user", state="completed",
            sequence=old.sequence + 1, text=old.text, sender_subject_id=old.sender_subject_id,
            created_at=old.created_at + timedelta(minutes=1), attention_state="unseen",
        ))
    await worker.handle_proactive_dispatch({})
    assert not await _sent()
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, action)
        assert row.state == "candidate" and row.draft_text is None and row.delivery_operation_id is None


@pytest.mark.parametrize(("reply", "expected"), [
    ("我已经把雨伞交给你了。", "fulfilled"),
    ("我已经把卡交给你了。", "unrelated"),
    ("我明早给你带一把。", "promised"),
    ("我明早给你带雨伞是不可能的。", "unrelated"),
])
async def test_quoted_reply_must_match_sent_words_over_private_plan(web_env, reply, expected):
    now = await feedback._seed(web_env)
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, "ask-card")
        assert "卡" in row.reason
        row.draft_text = "我可以借一把雨伞吗？"
    await feedback._reply(now, reply, via_bridge=True)
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, "ask-card")
        assert row.acknowledged_message_id == (None if expected == "unrelated" else "reply")
        assert await verified_contact_feedback(db, row, now=now + timedelta(days=1)) == expected


async def test_reply_requires_read_and_still_valid_original(web_env):
    now = await feedback._seed(web_env)
    tomorrow = now + timedelta(days=1)
    async with session_scope() as db:
        window = await db.get_one(Window, feedback.IDS[0])
        row = await db.get_one(ProactiveOpportunity, "ask-card")
        source = Message(
            id="quote", window_id=window.id, sender_subject_id=feedback.SUBJECT, role="user",
            state="completed", sequence=2, text="我已经把卡交给你了。", attention_state="unseen", created_at=now,
        )
        db.add(source)
        await db.flush()

        async def bind():
            return await record_native_contact_feedback(
                db, window=window, subject_id=feedback.SUBJECT, source=source,
                quoted_platform_id=feedback.QUOTE, now=now,
            )

        assert await bind() == "unrelated"
        assert row.acknowledged_message_id is None
        source.attention_state, source.seen_at = "seen", now
        await db.flush()
        assert await bind() == "fulfilled"
        assert await verified_contact_feedback(db, row, now=tomorrow) == "fulfilled"
        source.text = "我已经把雨伞交给你了。"
        await db.flush()
        assert await verified_contact_feedback(db, row, now=tomorrow) == "unrelated"
        source.text = "我已经把卡交给你了。"
        await db.flush()
        assert await verified_contact_feedback(db, row, now=tomorrow) == "fulfilled"
        db.add(MemorySourceForgetMarker(
            message_id=source.id, subject_id=feedback.SUBJECT, window_id=window.id,
            turn_id="synthetic-feedback", forgotten_at=now,
        ))
        await db.flush()
        assert await verified_contact_feedback(db, row, now=tomorrow) == "unrelated"


@pytest.mark.parametrize("case", ["read", "rebound", "no_model_output"])
async def test_private_quote_waits_for_real_turn_read(web_env, case):
    now = await feedback._seed(web_env)
    text = "我已经把卡交给你了。"
    connector = OneBotV11Connector(OneBotConfig(instance_id="qa", self_id="2000"))
    envelope = connector.normalize_inbound({
        "post_type": "message", "message_type": "private", "sub_type": "friend",
        "time": int(now.timestamp()), "message_id": 70001, "self_id": 2000, "user_id": 8000,
        "message": [
            {"type": "reply", "data": {"id": feedback.QUOTE}}, {"type": "text", "data": {"text": text}},
        ],
    })

    async def run_turn(**kwargs):
        queue = asyncio.Queue()
        if case != "no_model_output":
            queue.put_nowait(SimpleNamespace(event="delta", data={"text": "知道了"}))
            queue.put_nowait(SimpleNamespace(event="turn.completed", data={"state": "completed"}))
        queue.put_nowait(None)
        return queue

    async with session_scope() as db:
        window = await db.get_one(Window, feedback.IDS[0])
        source = Message(
            id="pending", window_id=window.id, sender_subject_id=feedback.SUBJECT, role="user",
            state="completed", sequence=2, text=text, attention_state="unseen", created_at=now,
        )
        mapping = IdempotencyKey(id="native", scope=PLATFORM_MESSAGE_ID_SCOPE, key=source.id, result_ref="70001")
        db.add_all([source, mapping])
        await db.flush()
        owner = SimpleNamespace(
            _session=db, _actor_id=window.actor_id, _connector=connector, _current_capabilities=lambda: None,
            _coordinator=SimpleNamespace(run_turn=run_turn), direct_inbound_debug=False,
        )
        owner._platform_message_id = lambda env: InboundBridge._platform_message_id(owner, env)
        pending_quote = await InboundBridge._note_continuity_input(
            owner, window, SimpleNamespace(message_id=source.id), envelope, feedback.SUBJECT, text,
        )
        assert pending_quote is not None
        assert (await db.get_one(ProactiveOpportunity, "ask-card")).acknowledgement is None
        if case == "rebound":
            mapping.result_ref = "another-message"
        await db.commit()
        await InboundBridge._run_turn(
            owner, window_id=window.id, subject_id=feedback.SUBJECT, turn_id="read-turn", text=text,
            effective=None, pending_read_ids=(source.id,), pending_quote=pending_quote,
        )
    async with session_scope() as db:
        row = await db.get_one(ProactiveOpportunity, "ask-card")
        source = await db.get_one(Message, "pending")
        assert (source.seen_at is not None) == (case != "no_model_output")
        assert row.acknowledged_message_id == ("pending" if case == "read" else None)
