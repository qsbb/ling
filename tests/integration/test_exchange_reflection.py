"""Real settings, Web, PostgreSQL and outbox. Only the model is scripted."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.memory.service import ACTOR_IMPRESSION_SLOT
from ling.domains.persona.self_canon import SelfCanonStore
from ling.infra.db import session_scope
from ling.infra.models import (
    IdempotencyKey,
    MemoryRow,
    Message,
    OutboxEvent,
    RelationshipEvent,
    Window,
    utcnow,
)
from ling.kernel import exchange_reflection as job
from ling.kernel.autonomy import AutonomyTurnService, make_situation_reader
from ling.kernel.relationship_review import current
from ling.kernel.self_recall import RECALL_PROMPT
from ling.models.router import StreamOutcome
from ling.ports.config import MemoryPolicy
from ling.ports.model import ModelChunk
from tests.integration.test_autonomy_choice import _Config, _private
from tests.integration.test_memory_pipeline import _send
from tests.integration.test_relationship_reflection import _packet
from tests.integration.test_speech_routes import read, save

pytestmark = pytest.mark.w0_web

VIEW = "我容易抢着把故事讲完。下次想先听听他的开头。"
OTHER = "不该采用的旧判断"
SUBJECT = "我喜欢写故事，想念给你听。"


async def configure(env, mode, limit=3):
    binding = {"profile": "reflection"}
    if mode == "explicit":
        binding.update(mode="fixed", provider_id="fake", model_id="ponder")
    elif mode == "disabled":
        binding.update(enabled=False, mode="slot")
    else:
        binding.update(mode="slot")
    body = await save(
        env.client, await read(env.client), profiles=[binding], model_routing={"reflection_daily_limit": limit},
    )
    assert body["model_routing"]["reflection_daily_limit"] == limit
    return body["revision"]


class Script:
    def __init__(self):
        self.prompts = []
        self.read = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()
        self.block = "reflection"
        self.answers = [{"reflection": VIEW}]
        self.reply = "我感觉你有点难过。"
        self.silent = False

    async def stream(self, config, *, profile, messages, **kwargs):
        prompt = "\n".join(m.content or "" for m in messages)
        self.prompts.append((profile, prompt))
        if profile == self.block:
            self.read.set()
            await asyncio.wait_for(self.resume.wait(), 12)
        if profile == "memory.extract":
            answer = json.dumps([{"relationship": OTHER},
                                 {"slot": "likes", "value": "写故事", "attribution": "user"}], ensure_ascii=False)
        elif profile == "reflection":
            assert config.resolve_profile(profile).model_id == "ponder"
            assert not kwargs.get("tools") and kwargs.get("allow_fallback") is False
            obj = self.answers.pop(0)
            answer = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        elif profile in {"life.action", "dialogue.group"}:
            answer = json.dumps({"respond": not self.silent and (VIEW not in prompt or "想让你听听" in prompt or "帮我想" in prompt), "reason": "先听一听"})
        elif self.silent:
            answer = "<SILENCE/>"
        elif VIEW in prompt:
            answer = "好呀，你念。" if "帮我想" not in prompt else "一起想个结尾吧。"
        else:
            answer = self.reply
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer, finish_reason="stop")


@pytest.fixture
async def exchange(logged_in, monkeypatch):
    model = Script()
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    monkeypatch.setattr(logged_in.app.state.router, "stream", model.stream)
    window = (await logged_in.client.post("/v1/sessions", json={"title": "合写"})).json()["session_id"]
    return logged_in, window, model


async def extract(env, window, text=SUBJECT):
    packet = await _packet(env, window, text)
    await worker.handle_memory_extract(packet)
    return packet


async def drain():
    claim = await worker.claim_next_outbox_event(only_topic=job.TOPIC)
    assert claim
    assert await worker._run_claim(claim)
    return claim


async def current_note(env, window):
    async with session_scope() as db:
        view = await current(
            db, window=await db.get_one(Window, window), subject_id=env.subject_id, policy=MemoryPolicy(),
        )
        return view.note if view else ""


async def status(turn_id):
    async with session_scope() as db:
        return await db.scalar(select(IdempotencyKey.result_ref).where(
            IdempotencyKey.scope == job.TOPIC, IdempotencyKey.key == turn_id,
        ))


@pytest.mark.parametrize("mode", ["explicit", "disabled", "follow"])
async def test_real_web_to_worker_uses_one_authorized_writer(exchange, mode):
    env, window, model = exchange
    await configure(env, mode)
    packet = await extract(env, window)
    calls = [p for role, p in model.prompts if role == "memory.extract"]
    assert len(calls) == 1 and ('"relationship"' in calls[0]) == (mode == "follow")
    if mode == "explicit":
        assert not await current_note(env, window)
        await worker.handle_memory_extract(packet)
        claim = await drain()
        assert SUBJECT not in str(claim.payload) and OTHER not in str(claim.payload)
        assert await status(packet["turn_id"]) == "revise"
        assert VIEW in await current_note(env, window)
    elif mode == "disabled":
        assert not await current_note(env, window)
    else:
        assert OTHER in await current_note(env, window)
    assert await worker.claim_next_outbox_event(only_topic=job.TOPIC) is None
    assert len([p for role, p in model.prompts if role == "reflection"]) == int(mode == "explicit")
    async with session_scope() as db:
        assert await db.scalar(select(MemoryRow.id).where(MemoryRow.slot == "likes"))
        if mode != "follow":
            assert not await db.scalar(select(RelationshipEvent.id).where(RelationshipEvent.kind == "impression"))
            assert not await db.scalar(select(MemoryRow.id).where(MemoryRow.slot == ACTOR_IMPRESSION_SLOT))


@pytest.mark.parametrize("mode", ["follow", "disabled", "explicit", "republished"])
async def test_legacy_impression_and_self_statement_require_the_original_permission(exchange, mode):
    env, window, model = exchange
    await configure(env, "follow" if mode == "republished" else mode)
    model.reply = "我感觉你有点难过。我比较喜欢喝拿铁。"
    if mode == "republished":
        model.block = "dialogue.fast"
        model.resume.clear()
        task = asyncio.create_task(_send(env.client, window, SUBJECT))
        try:
            await asyncio.wait_for(model.read.wait(), 6)
            await configure(env, "disabled")
            await configure(env, "follow")
        finally:
            model.resume.set()
            await task
    else:
        await _send(env.client, window, SUBJECT)
    async with session_scope() as db:
        assert await db.scalar(select(Message.id).where(Message.text == model.reply, Message.role == "actor"))
        impression = await db.scalar(select(RelationshipEvent.note).where(RelationshipEvent.kind == "impression"))
    entries = SelfCanonStore(env.settings.data_dir).list_active(env.settings.actor_id, subject_id=env.subject_id)
    assert impression == ("我感觉你有点难过" if mode == "follow" else None)
    assert any("拿铁" in item.statement for item in entries) == (mode == "follow")


async def test_next_decision_and_reply_use_the_same_correctable_view(exchange):
    env, window, model = exchange
    await configure(env, "explicit")
    packet = await extract(env, window)
    async def choose():
        async with session_scope() as db:
            service = AutonomyTurnService(
                router=model, config_reader=_Config(),
                situation_reader=make_situation_reader(
                    db, actor_id=env.settings.actor_id, window_id=window, subject_id=env.subject_id,
                    persona_id=env.settings.persona_id,
                ),
            )
            return (await service.choose(_private(), text="又写了几行")).decision.value

    assert await choose() == "reply"
    await drain()
    assert await choose() == "silence"
    await configure(env, "disabled")
    events = await _send(env.client, window, "又写了几行，想让你听听。")
    assert events[-1][1]["message"]["text"] == "好呀，你念。"
    prompt = [p for role, p in model.prompts if role == "dialogue.fast"][-1]
    assert VIEW in prompt and "你和这个人：" not in prompt
    events = await _send(env.client, window, "这次能帮我想个结尾吗？")
    assert events[-1][1]["message"]["text"] == "一起想个结尾吧。"
    async with session_scope() as db:
        source = await db.scalar(select(Message).where(
            Message.turn_id == packet["turn_id"], Message.role == "user",
        ))
        source.recalled_at = utcnow()
    assert await choose() == "reply"
    assert not await current_note(env, window)


@pytest.mark.parametrize("mode", ["follow", "explicit", "queued"])
async def test_switch_off_then_on_does_not_revive_the_old_opportunity(exchange, mode):
    env, window, model = exchange
    await configure(env, "follow" if mode == "follow" else "explicit")
    model.block = "memory.extract" if mode == "follow" else "reflection"
    packet = await _packet(env, window, SUBJECT)
    if mode != "follow":
        await worker.handle_memory_extract(packet)
    if mode == "queued":
        await configure(env, "disabled")
        await configure(env, "explicit")
        await drain()
        assert not [p for role, p in model.prompts if role == "reflection"]
    else:
        model.resume.clear()
        task = asyncio.create_task(worker.handle_memory_extract(packet) if mode == "follow" else drain())
        try:
            await asyncio.wait_for(model.read.wait(), 6)
            await configure(env, "disabled")
        finally:
            model.resume.set()
            await task
    assert not await current_note(env, window)
    async with session_scope() as db:
        assert await db.scalar(select(MemoryRow.id).where(MemoryRow.slot == "likes"))


@pytest.mark.parametrize("case", ["normal", "withdrawn", "budget"])
async def test_local_lookup_depends_on_both_originals_and_accounts_for_calls(exchange, case):
    env, window, model = exchange
    await configure(env, "follow")
    earlier = "这次写故事的结尾，我想让猫当主角。"
    old = await _packet(env, window, earlier)
    await configure(env, "explicit", limit=1 if case == "budget" else 2)
    # Changing topic excludes conversation history. Delay indexing until
    # after the reply too, so only the lookup can add this dependency.
    packet = await _packet(env, window, "换个话题，" + SUBJECT)
    async with session_scope() as db:
        original = await db.scalar(select(Message.id).where(Message.turn_id == old["turn_id"], Message.role == "user"))
        reply = await db.scalar(select(Message).where(Message.turn_id == packet["turn_id"], Message.role == "actor"))
        assert original and f"message:{original}" not in (reply.context_sources or [])
    await worker.handle_memory_extract(old)
    await worker.handle_memory_extract(packet)
    query = "写故事的结尾"
    model.answers = [{"outcome": "lookup", "query": query}, {"reflection": VIEW}]
    await drain()
    calls = [p for role, p in model.prompts if role == "reflection"]
    assert earlier not in calls[0]
    assert len(calls) == (1 if case == "budget" else 2)
    if case == "budget":
        assert await status(packet["turn_id"]) == "budget"
        assert not await current_note(env, window)
        return
    assert earlier in calls[1] and VIEW in await current_note(env, window)
    async with session_scope() as db:
        source = await db.scalar(select(Message).where(Message.turn_id == old["turn_id"], Message.role == "user"))
        note = await db.scalar(select(RelationshipEvent).where(RelationshipEvent.kind == "subjective_view"))
        assert f"message:{source.id}" in note.source_event_ids
        if case == "withdrawn":
            source.recalled_at = utcnow()
    assert bool(await current_note(env, window)) == (case != "withdrawn")


@pytest.mark.parametrize(("answer", "result"), [
    ({"outcome": "keep"}, "keep"),
    ({"outcome": "pass"}, "pass"),
    ({"outcome": "question", "text": "会不会只是有点着急？"}, "question"),
    ({}, "invalid"),
    ('{"reflection":"甲","reflection":"乙"}', "invalid"),
    ({"reflection": VIEW, "action": "send"}, "invalid"),
    ({"outcome": "revise", "source": "invented"}, "invalid"),
])
async def test_independent_outcome_is_never_an_action(exchange, answer, result):
    env, window, model = exchange
    await configure(env, "explicit")
    model.answers = [answer]
    packet = await extract(env, window)
    await drain()
    assert await status(packet["turn_id"]) == result
    assert bool(await current_note(env, window)) == (result == "question")
    async with session_scope() as db:
        assert len(list(await db.scalars(select(Message.id)))) == 2
        assert not await db.scalar(select(OutboxEvent.id).where(
            OutboxEvent.topic == job.TOPIC, OutboxEvent.state == "pending",
        ))


async def test_changing_a_habit_does_not_authorize_or_erase_unrelated_habits(exchange):
    env, window, model = exchange
    await configure(env, "explicit")
    model.silent = True
    url = "/v1/relationship/reflections/" + window
    for name, view, fact in (
        ("朗读", "夜间想听你读", "上回夜里我读了两段诗。"),
        ("画画", "倾向先看速写", "你看过这幅速写了。"),
        ("朗读", "如今更愿意试着读给你听", "这次你读得很动人。"),
    ):
        model.answers = [{"relationship": {"habit": name, "view": view, "change": "今晚的经历"}}]
        await _send(env.client, window, fact)
        await drain()
        assert not await current_note(env, window)

    async def choose():
        async with session_scope() as db:
            service = AutonomyTurnService(
                router=model, config_reader=_Config(),
                situation_reader=make_situation_reader(
                    db, actor_id=env.settings.actor_id, window_id=window, subject_id=env.subject_id,
                    persona_id=env.settings.persona_id,
                ),
            )
            assert not (await service.choose(_private(), text="再说说吧")).respond
        return model.prompts[-1][1]

    prompt = await choose()
    assert "倾向先看速写" in prompt and "如今更愿意" in prompt and "夜间想听你读" not in prompt
    response = await env.client.get(url)
    assert response.status_code == 200, response.text
    active = response.json()["current"]
    assert len(active["nodes"]) == 2
    source = next(row for row in active["evidence"] if "动人" in row["text"])
    result = await env.client.delete(url + "/sources/" + source["message_id"], params={"revision": active["revision"]})
    assert result.status_code == 200, result.text
    prompt = await choose()
    assert "倾向先看速写" in prompt and "如今更愿意" not in prompt and "夜间想听你读" not in prompt
    active = (await env.client.get(url)).json()["current"]
    assert (await env.client.delete(url, params={"revision": active["revision"]})).status_code == 200
    assert "倾向先看速写" not in await choose()


@pytest.mark.parametrize("mode", ["explicit", "follow"])
async def test_review_can_recognize_the_habit_used_in_this_reply(exchange, mode):
    env, window, model = exchange
    await configure(env, "explicit")
    model.silent = True
    name = "灯下读诗"
    model.answers = [{"relationship": {"habit": name, "view": "愿意尝试朗读", "change": "喜欢这里的节奏"}}]
    await _send(env.client, window, "今天读了几句诗。")
    await drain()
    model.silent = False
    await configure(env, mode)
    model.answers = [{"relationship": {"habit": name, "change": "最近想安静看书"}}]
    await extract(env, window, "想听听新写的这一首吗？")
    if mode == "explicit":
        await drain()
    assert name in [p for role, p in model.prompts if role == "dialogue.fast"][-1]
    profile = "reflection" if mode == "explicit" else "memory.extract"
    prompt = [p for role, p in model.prompts if role == profile][-1]
    assert name in prompt and "愿意尝试朗读" in prompt
    if mode == "explicit":
        response = await env.client.get("/v1/relationship/reflections/" + window)
        assert response.status_code == 404


async def test_observed_silence_uses_only_the_actual_input(exchange):
    env, window, model = exchange
    await configure(env, "explicit")
    model.silent = True
    await _send(env.client, window, SUBJECT)
    await drain()
    [prompt] = [p for role, p in model.prompts if role == "reflection"]
    assert SUBJECT in prompt and "选择沉默" in prompt and "自己实际说过" not in prompt
    assert VIEW in await current_note(env, window)


@pytest.mark.parametrize("change", ["lease", "rollback", "recalled", "sealed"])
async def test_control_changes_while_the_dedicated_model_is_running(exchange, change):
    from datetime import timedelta

    from ling.domains.awareness.service import AwarenessService, IsolationMode

    env, window, model = exchange
    revision = await configure(env, "explicit")
    packet = await extract(env, window)
    claim = await worker.claim_next_outbox_event(only_topic=job.TOPIC)
    assert claim
    model.resume.clear()
    task = asyncio.create_task(worker._run_claim(claim))
    try:
        await asyncio.wait_for(model.read.wait(), 5)
        if change == "lease":
            async with session_scope() as db:
                row = await db.get_one(OutboxEvent, claim.event_id)
                row.available_at = utcnow() - timedelta(minutes=3)
            await worker.reclaim_expired_outbox_leases()
            new = await worker.claim_next_outbox_event(only_topic=job.TOPIC)
            assert new and new.event_id == claim.event_id and new.lease_until != claim.lease_until
        elif change == "rollback":
            await configure(env, "disabled")
            response = await env.client.post("/v1/settings/rollback", json={"to_revision": revision})
            assert response.status_code == 200
        elif change == "recalled":
            async with session_scope() as db:
                reply = await db.scalar(select(Message).where(Message.role == "actor"))
                reply.recalled_at = utcnow()
        else:
            async with session_scope() as db:
                await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
    finally:
        model.resume.set()
        assert await task
    assert not await current_note(env, window)
    async with session_scope() as db:
        assert not await db.scalar(select(RelationshipEvent.id).where(RelationshipEvent.kind == "subjective_view"))
    if change == "lease":
        assert await status(packet["turn_id"]) == "queued"
        model.answers = [{"reflection": "重新回看后，我觉得该问问她想怎么写。"}]
        assert await worker._run_claim(new)
        assert "重新回看后" in await current_note(env, window)
        async with session_scope() as db:
            assert len(list(await db.scalars(select(IdempotencyKey.id).where(
                IdempotencyKey.scope == job.CALLS,
            )))) == 2
    else:
        assert await status(packet["turn_id"]) == "stale"


@pytest.mark.parametrize("mode", ["follow", "explicit"])
async def test_expired_extractor_cannot_publish_or_queue_even_after_same_worker_reclaim(exchange, mode):
    from datetime import timedelta

    env, window, model = exchange
    await configure(env, mode)
    model.block = "memory.extract"
    packet = await _packet(env, window, SUBJECT)
    first = await worker.claim_next_outbox_event(only_topic="memory.extract")
    assert first
    model.resume.clear()
    task = asyncio.create_task(worker._run_claim(first))
    try:
        await asyncio.wait_for(model.read.wait(), 5)
        async with session_scope() as db:
            row = await db.get_one(OutboxEvent, first.event_id)
            row.available_at = utcnow() - timedelta(minutes=3)
        await worker.reclaim_expired_outbox_leases()
        second = await worker.claim_next_outbox_event(only_topic="memory.extract")
        assert second and second.event_id == first.event_id and second.lease_until != first.lease_until
    finally:
        model.resume.set()
        assert await task
    assert not await current_note(env, window)
    assert await status(packet["turn_id"]) is None
    assert await worker._run_claim(second)
    if mode == "follow":
        assert OTHER in await current_note(env, window)
    else:
        assert await status(packet["turn_id"]) == "queued"
        await drain()
        assert VIEW in await current_note(env, window)


async def test_real_claim_to_next_web_decision_keeps_audience_and_sources(exchange):
    env, window, model = exchange
    await configure(env, "explicit")
    packet = await _packet(env, window, SUBJECT)
    for topic in ("memory.extract", job.TOPIC):
        claim = await worker.claim_next_outbox_event(only_topic=topic)
        assert claim and await worker._run_claim(claim)
    assert VIEW in await current_note(env, window)

    async def prompts(wid, text):
        start = len(model.prompts)
        await _send(env.client, wid, text)
        calls = []
        for name, data in model.prompts[start:]:
            if name == "life.action" and RECALL_PROMPT in data:
                assert VIEW not in data
                continue
            calls.append((name, VIEW in data))
        return calls

    await configure(env, "disabled")
    assert await prompts(window, "我又写了几行。") == [("life.action", True)]
    assert await prompts(window, "你能帮我想个结尾吗？") == [("life.action", True), ("dialogue.fast", True)]
    other = (await env.client.post("/v1/sessions", json={"title": "另一会话"})).json()["session_id"]
    assert await prompts(other, "你能帮我想个结尾吗？") == [("life.action", False), ("dialogue.fast", False)]

    async with session_scope() as db:
        source = await db.scalar(select(Message).where(
            Message.turn_id == packet["turn_id"], Message.role == "user",
        ))
        source.recalled_at = utcnow()
    assert await prompts(window, "你想听听我新写的两段故事吗？") == [
        ("life.action", False), ("dialogue.fast", False),
    ]


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize("mode", ["follow", "failed", "disabled", "explicit", "group"])
async def test_im_impressions_need_permission_and_confirmed_delivery(exchange, mode):
    from tests.integration.test_onebot_loop import (
        GROUP,
        FakeOneBot,
        _bind,
        _event_body,
        _install,
        _post,
    )

    env, _, model = exchange
    await configure(env, "follow" if mode in {"failed", "group"} else mode)
    transport = FakeOneBot(fail_after=20 if mode == "failed" else None)
    _install(env, transport)
    await _bind(env)
    model.reply = "我感觉你有点难过，我比较喜欢喝拿铁。"
    if mode == "group":
        body = _event_body(
            message_type="group", group_id=int(GROUP), sub_type="normal",
            message="@10001" + SUBJECT, raw_message="[CQ:at,qq=10001]" + SUBJECT,
        )
    else:
        body = _event_body(message=SUBJECT, raw_message=SUBJECT)
    response = await _post(env, body)
    event = response.json()
    assert event["decision"] == "reply" and event["delivered"] == (mode != "failed"), event
    assert any("拿铁" in str(call["body"]) for call in transport.sent)
    store = SelfCanonStore(env.settings.data_dir)

    def has_statement():
        return any("拿铁" in entry.statement for entry in store.list_active(
            env.settings.actor_id, subject_id=env.subject_id,
        ))

    assert not has_statement()
    if mode == "failed":
        # The same inbound may still resume delivery of this exact message.
        assert await worker.claim_next_outbox_event(only_topic="memory.extract") is None
        async with session_scope() as db:
            pending = (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "memory.extract"))).one()
            pending.created_at = utcnow() - timedelta(seconds=worker.OUTBOX_LEASE_SECONDS + 1)
    claim = await worker.claim_next_outbox_event(only_topic="memory.extract")
    assert claim and await worker._run_claim(claim)
    async with session_scope() as db:
        impression = await db.scalar(select(RelationshipEvent.note).where(RelationshipEvent.kind == "impression"))
    assert impression == ("我感觉你有点难过" if mode == "follow" else None)
    assert has_statement() == (mode == "follow")
    assert not any("拿铁" in item.statement for item in store.list_active(env.settings.actor_id, is_group=True))


@pytest.mark.parametrize("outcome", ["delivered", "retry", "abandoned"])
async def test_extraction_cannot_consume_an_unsettled_delivery(exchange, outcome):
    from tests.integration.test_onebot_loop import FakeOneBot, _bind, _event_body, _install, _post

    env, _, model = exchange
    await configure(env, "follow")
    started, release = asyncio.Event(), asyncio.Event()

    class SlowOneBot(FakeOneBot):
        async def handler(self, request):
            if request.url.path.endswith("/send_private_msg"):
                started.set()
                await asyncio.wait_for(release.wait(), 15)
            return await super().handler(request)

    transport = SlowOneBot(fail_after=None if outcome == "delivered" else 20)
    _install(env, transport)
    await _bind(env)
    model.reply = "我比较喜欢喝拿铁。"
    body = _event_body(message=SUBJECT, raw_message=SUBJECT)
    post = asyncio.create_task(_post(env, body))
    try:
        await asyncio.wait_for(started.wait(), 15)
        async with session_scope() as db:
            pending = (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "memory.extract"))).one()
            assert pending.state == "pending" and pending.attempts == 0
            assert not await db.scalar(select(Message.id).where(
                Message.turn_id == pending.payload["turn_id"], Message.delivery_confirmed_at.is_not(None),
            ))
            ident = pending.id
        assert await worker.claim_next_outbox_event(only_topic="memory.extract") is None
        # Waiting must not prevent other ready work from being claimed.
        async with session_scope() as db:
            db.add(OutboxEvent(id="unrelated", topic="memory.extract", payload={}))
        other = await worker.claim_next_outbox_event(only_topic="memory.extract")
        assert other and other.event_id == "unrelated"
        if outcome == "abandoned":
            async with session_scope() as db:
                event = await db.get_one(OutboxEvent, ident)
                event.created_at = utcnow() - timedelta(seconds=worker.OUTBOX_LEASE_SECONDS + 1)
            claim = await worker.claim_next_outbox_event(only_topic="memory.extract")
            assert claim and claim.event_id == ident and await worker._run_claim(claim)
    finally:
        release.set()
        response = await post
    assert response.json()["delivered"] == (outcome == "delivered")
    if outcome == "retry":
        assert await worker.claim_next_outbox_event(only_topic="memory.extract") is None
        transport._fail_after = None
        retried = (await _post(env, body)).json()
        assert retried["turn_id"] == response.json()["turn_id"] and retried["delivered"]
    if outcome != "abandoned":
        claim = await worker.claim_next_outbox_event(only_topic="memory.extract")
        assert claim and claim.event_id == ident and claim.attempts == 0
        assert await worker._run_claim(claim)
    assert await worker.claim_next_outbox_event(only_topic="memory.extract") is None
    entries = SelfCanonStore(env.settings.data_dir).list_active(env.settings.actor_id, subject_id=env.subject_id)
    assert sum("拿铁" in item.statement for item in entries) == int(outcome != "abandoned")
    assert sum(profile == "memory.extract" for profile, _ in model.prompts) == 1
    async with session_scope() as db:
        assert await db.scalar(select(MemoryRow.id).where(MemoryRow.slot == "likes"))
