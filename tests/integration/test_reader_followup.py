"""An intention to follow up is the author's wish. The reader may have other plans."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.intent import service
from ling.infra.db import session_scope
from ling.infra.models import (
    IntentRow,
    Message,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Window,
)
from ling.kernel.proactive import dispatch
from ling.kernel.work import invitation_context
from ling.models.router import StreamOutcome
from ling.ports.config import MemoryPolicy
from ling.ports.model import ModelChunk
from tests.integration.test_reply_failure_diagnosis import _is_choice_call
from tests.integration.test_work_invitation import (
    EXCERPT,
    FIRST,
    IDEA,
    LAST,
    NOTE,
    Choices,
    _clock,
    _incoming,
    _revoke,
    allow,
    listings,
)
from tests.integration.test_work_invitation import edition as edition
from tests.integration.test_work_invitation import motive_gap as motive_gap
from tests.integration.test_work_invitation import private_days as private_days
from tests.integration.test_work_invitation import route as route
from tests.integration.test_work_invitation import yesterday as yesterday
from tests.integration.test_work_invitation_feedback import _web

pytestmark = pytest.mark.w0_web
ASK = "我得出门了。一个小时以后你能再来问我对结尾的看法吗？"
WAIT = "这篇我只看了一半。想谈时我会先来找你，先不用问我了。"
LATER = "临时有事，今晚就不用再问我啦。"
GOAL = "问问读者对结尾的看法。"
OTHER = "只有另一窗口出现的黄色摆钟。"
WORDS = "现在愿意聊聊你刚才说的结尾吗？"


class Due:
    def __init__(self, choice="skip", hook=None):
        self.choice = choice
        self.hook = hook
        self.calls = []
        self.checks = []

    async def stream(self, config, *, messages, **kwargs):
        prompt = "\n".join(m.content for m in messages)
        deciding = all(word in prompt for word in ("draft", "wait", "skip"))
        if deciding:
            assert not kwargs.get("tools") and not kwargs["allow_fallback"]
            if self.hook:
                await self.hook()
        if guard := kwargs.get("recheck_authorization"):
            self.checks.append(deciding)
            await guard()
        self.calls.append(prompt)
        answer = self.choice if deciding else WORDS
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()


async def _due(env, route, edition, monkeypatch, *, initial=ASK, later=None, quote_again=False):
    await _incoming(env, route, "elsewhere", OTHER)
    approval = await allow(env, edition, expires_at=(route.now + timedelta(days=1)).isoformat(), excerpt="")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [link] = await listings(env)
    route.now += timedelta(hours=2)
    _clock(monkeypatch, route.now)
    monkeypatch.setattr(service, "utcnow", lambda: route.now)
    monkeypatch.setattr(invitation_context, "get_settings", worker.get_settings)
    original = env.app.state.router.stream
    first = True

    async def think(config, *, profile, messages, **kwargs):
        nonlocal first
        if _is_choice_call(messages):
            decision = {"respond": True, "reason": "想说两句"}
            if first:
                decision["followup"] = {"after_minutes": 60, "goal": GOAL}
            first = False
            answer = json.dumps(decision, ensure_ascii=False)
        elif profile.startswith("dialogue."):
            answer = "好呀。"
        else:
            async for item in original(config, profile=profile, messages=messages, **kwargs):
                yield item
            return
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(env.app.state.router, "stream", think)
    mid = await _web(env, route, initial, quote=link["message_id"])
    async with session_scope() as db:
        (await db.get_one(Message, mid)).created_at = route.now
        intent = (await db.scalars(select(IntentRow).where(IntentRow.source_ref == "msg:" + mid))).one()
        assert intent.kind == "reach_out" and intent.goal == GOAL
    if later:
        route.now += timedelta(minutes=33)
        _clock(monkeypatch, route.now)
        update_id = await _web(env, route, later, key="update", quote=link["message_id"] if quote_again else None)
        async with session_scope() as db:
            (await db.get_one(Message, update_id)).created_at = route.now
    route.now = intent.not_before + timedelta(minutes=3)
    _clock(monkeypatch, route.now)
    await worker.handle_intent_tick({})
    async with session_scope() as db:
        found = await db.get_one(IntentRow, intent.id)
        return found.handoff_ref.removeprefix("opportunity:"), mid, approval


@pytest.mark.parametrize(("initial", "later"), [(ASK, None), (WAIT, None), (ASK, LATER), (WAIT, "改主意啦，来聊吧。")])
async def test_same_wish_sees_the_actual_exchange(logged_in, route, edition, monkeypatch, initial, later):
    oid, _, _ = await _due(logged_in, route, edition, monkeypatch, initial=initial, later=later)
    model = Due()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [prompt] = model.calls
    assert GOAL in prompt and initial in prompt
    assert not later or later in prompt
    assert model.checks == [True]
    assert all(secret not in prompt for secret in (OTHER, FIRST, LAST, NOTE, IDEA, EXCERPT))
    async with session_scope() as db:
        op = await db.get_one(ProactiveOpportunity, oid)
        assert op.state == "rejected" and not op.draft_text
        assert initial not in str((await db.get_one(ProactiveDraftBinding, oid)).snapshot)


@pytest.mark.parametrize("change", ["none", "close", "source", "recent", "policy", "new_input", "at_write"])
async def test_reader_decision_stays_current_until_actual_delivery(logged_in, route, edition, monkeypatch, change):
    later = "回到家了，我正好有空。"
    oid, mid, approval = await _due(logged_in, route, edition, monkeypatch, initial=f"「{EXCERPT}」\n{ASK}", later=later)
    model = Due("draft")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [decision, words] = model.calls
    assert ASK in decision and later in decision and EXCERPT not in decision
    assert "当初对方回复邀请" not in words and "后来对方说" not in words
    assert all(secret not in str(model.calls) for secret in (OTHER, LAST, FIRST, IDEA, NOTE))
    async with session_scope() as db:
        binding = await db.get_one(ProactiveDraftBinding, oid)
        snapshot = binding.snapshot
        assert snapshot["reader_revision"] and ASK not in str(snapshot) and later not in str(snapshot)
        assert (await db.get_one(ProactiveOpportunity, oid)).draft_text == WORDS
        if change == "source":
            (await db.get_one(Message, mid)).text = "我现在改主意了。"
        if change == "recent":
            row = await db.scalar(select(Message).where(Message.text == later, Message.role == "user"))
            row.memory_hidden_at = route.now
    if change == "close":
        assert (await _revoke(logged_in, edition, approval)).status_code == 200
    if change == "policy":
        async def restrict(_):
            return MemoryPolicy(max_injected_memories=0)

        monkeypatch.setattr(invitation_context, "published_memory_policy", restrict)
    if change == "new_input":
        await _web(logged_in, route, "等等，我正出门。", key="changed")
    revoked = []
    if change == "at_write":
        original = dispatch.bound_delivery_target_allowed

        async def revoke_after_check(*args, **kwargs):
            allowed = await original(*args, **kwargs)
            if allowed and kwargs["opportunity_id"] == oid and not revoked:
                revoked.append((await _revoke(logged_in, edition, approval)).status_code)
            return allowed

        monkeypatch.setattr(dispatch, "bound_delivery_target_allowed", revoke_after_check)
    await worker.handle_proactive_dispatch({})
    await worker.handle_proactive_dispatch({})
    if change == "at_write":
        assert revoked == [200]
    async with session_scope() as db:
        op = await db.get_one(ProactiveOpportunity, oid)
        outputs = (await db.scalars(select(Message).where(Message.text == WORDS))).all()
        if change == "none":
            assert op.state == "sent" and len(outputs) == 1 and outputs[0].window_id == "here"
        else:
            assert op.state != "sent" and not outputs
            assert not op.draft_text and op.state == "candidate"
            assert await db.get(ProactiveDraftBinding, oid) is None


async def test_each_quote_is_distinct_from_the_readers_own_words(logged_in, route, edition, monkeypatch):
    oid, _, _ = await _due(logged_in, route, edition, monkeypatch, initial=f"「{EXCERPT}」",
                           later=f"「{EXCERPT}」\n{LATER}", quote_again=True)
    model = Due("wait")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [decision] = model.calls
    assert "仅引用了原文" in decision and LATER in decision
    assert EXCERPT not in decision and "引用作品后写道" in decision
    async with session_scope() as db:
        op = await db.get_one(ProactiveOpportunity, oid)
        assert op.state == "candidate" and op.not_before > route.now and not op.draft_text


async def test_when_she_waits_a_new_reply_can_change_her_mind(logged_in, route, edition, monkeypatch):
    oid, _, _ = await _due(logged_in, route, edition, monkeypatch, initial=WAIT)
    model = Due("wait")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [before] = model.calls
    async with session_scope() as db:
        op = await db.get_one(ProactiveOpportunity, oid)
        assert op.state == "candidate" and route.now < op.not_before < op.expires_at
        assert "十分钟" in before and op.not_before == route.now + timedelta(minutes=10)
        when = op.not_before
    route.now += timedelta(minutes=1)
    _clock(monkeypatch, route.now)
    welcome = "文章我看完啦。现在我想聊聊这一句了。"
    later = await _web(logged_in, route, welcome, key="ready")
    async with session_scope() as db:
        (await db.get_one(Message, later)).created_at = route.now
    route.now = when + timedelta(seconds=1)
    _clock(monkeypatch, route.now)
    model.choice = "draft"
    await worker.handle_proactive_draft({})
    _, after, words = model.calls
    assert WAIT in before and welcome not in before
    assert WAIT in after and welcome in after and OTHER not in after
    assert "当初对方回复邀请" not in words and "后来对方说" not in words
    await worker.handle_proactive_dispatch({})
    async with session_scope() as db:
        assert (await db.get_one(ProactiveOpportunity, oid)).state == "sent"
        sent = (await db.scalars(select(Message).where(Message.text == WORDS))).one()
        assert sent.window_id == "here"


async def test_only_the_latest_words_fit_a_single_recall_and_closed_work_adds_nothing(
    logged_in, route, edition, monkeypatch,
):
    oid, mid, approval = await _due(logged_in, route, edition, monkeypatch, later=LATER)
    policy = MemoryPolicy(max_injected_memories=1)

    async def memory(_):
        return policy

    monkeypatch.setattr(invitation_context, "published_memory_policy", memory)

    async def visible():
        async with session_scope() as db:
            op = await db.get_one(ProactiveOpportunity, oid)
            window = await db.get_one(Window, "here")
            return await invitation_context.reader_followup(db, op, window, worker.get_settings().persona_id, route.now)

    fresh = await visible()
    assert fresh and LATER in str(fresh.context) and ASK not in str(fresh.context)
    for restricted in (MemoryPolicy(max_injected_memories=0), MemoryPolicy(gist_mode="records"),
                       MemoryPolicy(gist_mode="active")):
        policy = restricted
        assert await visible() is None
    policy = MemoryPolicy()
    async with session_scope() as db:
        (await db.get_one(Message, mid)).context_sources = ["private"]
    assert await visible() is None
    async with session_scope() as db:
        (await db.get_one(Message, mid)).context_sources = []
    assert await visible()
    assert (await _revoke(logged_in, edition, approval)).status_code == 200
    assert await visible() is None
    model = Due()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [prompt] = model.calls
    assert GOAL in prompt and ASK not in prompt and LATER not in prompt


async def test_queued_reader_choice_rechecks_before_sending_words_to_the_model(logged_in, route, edition, monkeypatch):
    oid, _, approval = await _due(logged_in, route, edition, monkeypatch)

    async def close():
        assert (await _revoke(logged_in, edition, approval)).status_code == 200

    model = Due("draft", hook=close)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    assert model.checks == [True] and not model.calls
    async with session_scope() as db:
        op = await db.get_one(ProactiveOpportunity, oid)
        assert not op.draft_text and op.state != "sent"
