"""An intention to follow up is the author's wish. The reader may have other plans."""

import json
import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.intent import service
from ling.infra.db import session_scope
from ling.infra.models import (
    DeferredReply,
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
    assert "谁来开口" in decision and "后来" in decision
    assert GOAL in words and "读者" in words and "原稿" in words and "当时已经定稿" in words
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


@pytest.mark.parametrize(("choice", "minutes"), [("wait", 10), ("wait 27", 27), ("wait 1小时", 60)])
async def test_when_she_waits_a_new_reply_can_change_her_mind(
    logged_in, route, edition, monkeypatch, choice, minutes,
):
    oid, _, _ = await _due(logged_in, route, edition, monkeypatch, initial=WAIT)
    model = Due(choice)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_proactive_draft({})
    [before] = model.calls
    async with session_scope() as db:
        op = await db.get_one(ProactiveOpportunity, oid)
        assert op.state == "candidate" and route.now < op.not_before < op.expires_at
        assert op.not_before == route.now + timedelta(minutes=minutes)
        when = op.not_before
    route.now += timedelta(minutes=1)
    _clock(monkeypatch, route.now)
    welcome = "文章我看完啦。现在我想聊聊这一句了。"
    later = await _web(logged_in, route, welcome, key="ready")
    async with session_scope() as db:
        (await db.get_one(Message, later)).created_at = route.now
    route.now = when - timedelta(seconds=1)
    _clock(monkeypatch, route.now)
    await worker.handle_proactive_draft({})
    assert model.calls == [before]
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
    assert "谁来开口" not in prompt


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


@pytest.mark.parametrize("mode", ["saved", "both", "not_recorded", "no_wish", "ordinary"])
async def test_current_reply_knows_if_a_later_contact_was_recorded(
    logged_in, route, edition, monkeypatch, mode,
):
    monkeypatch.setattr(service, "utcnow", lambda: route.now)
    await allow(logged_in, edition, excerpt="")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [item] = await listings(logged_in)
    dialogue = []
    original = logged_in.app.state.router.stream

    async def respond(config, *, profile, messages, **kwargs):
        if _is_choice_call(messages):
            choice = {"respond": True, "reason": "想接眼前这句话。"}
            if mode != "no_wish":
                choice["followup"] = {"goal": "只在稍后的打算里有的蓝风筝", "after_minutes": 20}
            answer = json.dumps(choice, ensure_ascii=False)
        elif profile.startswith("dialogue."):
            dialogue.append("\n".join(m.content for m in messages))
            answer = "等你有空我们再说。"
            if mode == "both":
                code = re.search(r"<<动作 ([A-HJ-NP-Z2-9]{4}) 延后", dialogue[-1])
                assert code
                answer = f"<<动作 {code[1]} 延后 10>>"
        else:
            async for part in original(config, profile=profile, messages=messages, **kwargs):
                yield part
            return
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    async def no_record(*args, **kwargs):
        return None

    if mode == "not_recorded":
        monkeypatch.setattr(service, "record_followup", no_record)
    monkeypatch.setattr(logged_in.app.state.router, "stream", respond)
    quote = None if mode == "ordinary" else item["message_id"]
    words_from_reader = "等十秒再回这一条。二十分钟后你来问我对结尾的看法吧。" if mode == "both" else ASK
    mid = await _web(logged_in, route, words_from_reader, quote=quote)
    [words] = dialogue
    assert ("另行记下" in words) == (mode in ("saved", "both"))
    if mode in ("saved", "both"):
        assert words.index("延后 N") < words.index("另行记下") < words.index(words_from_reader)
    assert ("当时已经定稿" in words) == (mode != "ordinary")
    assert "蓝风筝" not in words and LAST not in words and EXCERPT not in words
    async with session_scope() as db:
        wish = await db.scalar(select(IntentRow).where(IntentRow.source_ref == "msg:" + mid))
        assert (wish is not None) == (mode in ("saved", "ordinary", "both"))
        if wish:
            assert "蓝风筝" in wish.goal
            assert wish.not_before == route.now + timedelta(minutes=20)
        msg = await db.get_one(Message, mid)
        delayed = await db.scalar(select(DeferredReply).where(DeferredReply.source_turn_id == msg.turn_id))
        assert (delayed is not None) == (mode == "both")
        if delayed:
            assert delayed.applied_delay_ms == 10_000 and delayed.state == "pending"
            assert not await db.scalar(select(Message.id).where(Message.turn_id == msg.turn_id, Message.role == "actor"))
    if mode == "both":
        from tests.integration.test_deferred_reply_flow import _CountingRouter, _sweep_at

        answer = _CountingRouter(reply="读到你这句啦。")
        monkeypatch.setattr(worker, "_MEMORY_ROUTER", answer)
        await _sweep_at(delayed.chosen_due_at + timedelta(seconds=1))
        [again] = answer.prompts
        assert "作品邀请" in again and "当时已经定稿" in again, again
        assert again.count(words_from_reader) == 1
        assert "延后 N" not in again and "蓝风筝" not in again and LAST not in again
        async with session_scope() as db:
            done = await db.get_one(DeferredReply, delayed.id)
            assert done.state == "delivered" and done.delivered_turn_id
            assert (await db.get_one(IntentRow, wish.id)).not_before == wish.not_before
            [sent] = (await db.scalars(select(Message).where(Message.turn_id == done.delivered_turn_id))).all()
            assert sent.role == "actor" and sent.text == answer.reply


@pytest.mark.parametrize("change", ["unchanged", "legacy", "closed", "receipt_hidden", "queued", "unrelated"])
async def test_resume_an_invitation_reply_without_a_second_user_message(
    logged_in, route, edition, monkeypatch, change,
):
    from tests.integration.test_deferred_reply_flow import _sweep_at

    approval = await allow(logged_in, edition, excerpt="")
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Choices("draft"))
    await worker.handle_scheduled_contact({})
    [invitation] = await listings(logged_in)
    parent = invitation["message_id"]
    original = logged_in.app.state.router.stream
    user = "等十秒钟，再回答我前一句的问题。"

    async def defer(config, *, profile, messages, **kwargs):
        if _is_choice_call(messages):
            text = '{"respond":true,"reason":"想回答这个问题。"}'
        elif profile.startswith("dialogue."):
            code = re.search(r"<<动作 ([A-HJ-NP-Z2-9]{4}) 延后", "\n".join(m.content for m in messages))
            assert code
            text = f"<<动作 {code[1]} 延后 10>>"
        else:
            async for event in original(config, profile=profile, messages=messages, **kwargs):
                yield event
            return
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(logged_in.app.state.router, "stream", defer)
    mid = await _web(logged_in, route, user, quote=None if change == "unrelated" else parent)

    async def hide_receipt():
        async with session_scope() as db:
            (await db.get_one(Message, parent)).memory_hidden_at = route.now

    async with session_scope() as db:
        [job] = (await db.scalars(select(DeferredReply))).all()
        assert job.source_message_id == mid
        if change == "legacy":
            job.source_message_id = None
    if change == "closed":
        assert (await _revoke(logged_in, edition, approval)).status_code == 200
    if change == "receipt_hidden":
        await hide_receipt()
    requests = []

    class Resume:
        async def stream(self, config, *, messages, recheck_authorization, **kwargs):
            if change == "queued":
                await hide_receipt()
            await recheck_authorization()
            requests.append(messages)
            yield ModelChunk(delta="这回轮到我来说了。"), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Resume())
    await _sweep_at(job.chosen_due_at)
    await _sweep_at(job.chosen_due_at + timedelta(seconds=1))
    async with session_scope() as db:
        [done] = (await db.scalars(select(DeferredReply))).all()
        assert done.state == ("cancelled" if change == "queued" else "delivered")
    if change == "queued":
        assert not requests
        return
    [request] = requests
    prompt = "\n".join(m.content for m in request)
    assert prompt.count(user) == 1 and LAST not in prompt and EXCERPT not in prompt
    assert ("当时已经定稿" in prompt) == (change not in {"receipt_hidden", "unrelated"})
    assert [m.content for m in request if m.role == "user"] == [user]
    assert all(m.role == "system" for m in request if "当时已经定稿" in m.content)
