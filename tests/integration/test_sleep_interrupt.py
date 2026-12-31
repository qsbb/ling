"""Entrypoints must wake one body without inventing reads, replies, or answered calls."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.presence.availability import attention, rest
from ling.infra.db import session_scope
from ling.infra.models import AttentionTicketRow, BodyEpisode, Message, OutboxEvent, utcnow
from ling.infra.voice_calls import VoiceCall
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.ports.model import ModelChunk
from tests.integration.test_attention_tickets import (
    _prompt_text,
    _rows,
    _say,
    _sends,
    _setup,
    _sleep,
)
from tests.integration.test_body_coordination import DONE, bedtime, record, start
from tests.integration.test_group_participation_acceptance import MENTION, PASS
from tests.integration.test_group_participation_acceptance import room as room
from tests.integration.test_universal_links import serving
from tests.integration.test_voice_call_live import hangup, history
from tests.integration.test_voice_call_live import setup as incoming_call
from tests.integration.test_voice_call_media import speech as speech
from tests.integration.voice_call_support import media_socket, receive, send
from tests.regression.chat_fixture import new_window, publish

pytestmark = pytest.mark.w0_web


async def _mode(env):
    async with session_scope() as db:
        return (await rest(db, env.settings.actor_id, utcnow())).mode


async def _nap(env, monkeypatch):
    activity = await start(env, monkeypatch)
    await record(
        env, activity, "nap", dict(action="body", kind="sleep", movement="小睡", minutes=30),
        DONE, utcnow(),
    )
    assert await _mode(env) == "sleep"


@pytest.mark.parametrize("during_dispatch", [False, True])
async def test_urgent_opens_only_after_waking_and_not_after_withdrawal(logged_in, monkeypatch, during_dispatch):
    from ling.kernel import inbound_intake

    env = logged_in
    fake = await _setup(env)
    await _nap(env, monkeypatch)
    ordinary, urgent = "周六的书单", "救命，我这边出事了"
    await _say(env, ordinary, 2001)
    await _say(env, urgent, 2002)
    async def withdraw():
        async with session_scope() as db:
            withdrawn = await db.scalar(select(Message).where(Message.text == urgent))
            withdrawn.retracted_at = utcnow()

    original = inbound_intake.process_inbound_payload

    async def revoke_before_bridge(*args, **kwargs):
        await withdraw()
        return await original(*args, **kwargs)

    with monkeypatch.context() as patch:
        if during_dispatch:
            patch.setattr(inbound_intake, "process_inbound_payload", revoke_before_bridge)
        else:
            await withdraw()
        assert await process_due_tickets(env.app) == ["postponed"]
    assert not _sends(fake) and await _mode(env) == "sleep"
    assert (await _rows([ordinary]))[0].attention_state == "unseen"

    await _say(env, "我突然喘不上气", 2003)
    assert await process_due_tickets(env.app) == ["done"]
    assert _sends(fake) and await _mode(env) == "awake"
    before, removed, fresh = await _rows([ordinary, urgent, "我突然喘不上气"])
    assert before.attention_state == fresh.attention_state == "seen"
    assert removed.attention_state == "unseen"
    prompt = await _prompt_text(fresh.turn_id)
    assert urgent not in prompt and "在睡觉，抽空瞄" not in prompt
    async with session_scope() as db:
        episode = (await db.scalars(select(BodyEpisode))).one()
        assert episode.result["wake_reason"] == "immediate" and episode.until <= utcnow()


async def test_web_wake_does_not_open_qq_and_replay_cannot_wake(logged_in):
    env = logged_in
    fake = await _setup(env)
    await _sleep(env)
    ordinary = "闲了再聊"
    await _say(env, ordinary, 2011)
    window = await new_window(env)
    body = {"client_turn_id": "fresh", "text": "这边可以说话吗？"}
    result = await env.client.post(f"/v1/sessions/{window}/turns", json=body)
    assert result.status_code == 200, result.text
    assert await _mode(env) == "awake"
    async with session_scope() as db:
        pending = await db.scalar(select(AttentionTicketRow))
        assert pending.state == "pending" and pending.attempts == 0
    assert not _sends(fake)
    assert (await _rows([ordinary]))[0].attention_state == "unseen"
    assert await process_due_tickets(env.app, now=utcnow() + timedelta(minutes=16)) == ["done"]
    assert _sends(fake) and (await _rows([ordinary]))[0].attention_state == "seen"

    await _sleep(env)
    replay = await env.client.post(f"/v1/sessions/{window}/turns", json=body)
    assert replay.status_code == 200 and await _mode(env) == "sleep"


async def test_bedtime_cannot_run_between_waking_and_creating_the_turn(logged_in, monkeypatch):
    from ling.kernel.autonomy import AutonomyTurnService

    env = logged_in
    window = await new_window(env)
    await start(env, monkeypatch)
    await bedtime(env)
    await _sleep(env)

    async def bedtime_check():
        async with session_scope() as db:
            offers = await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "life.bedtime"))
            return next(o for o in offers if o.payload.get("after"))

    choose = AutonomyTurnService.choose
    before = []

    async def inspect(self, *args, **kwargs):
        assert await _mode(env) == "awake"
        offer = await bedtime_check()
        assert offer.available_at > utcnow()
        before.append(offer.id)
        return await choose(self, *args, **kwargs)

    monkeypatch.setattr(AutonomyTurnService, "choose", inspect)
    result = await env.client.post(
        f"/v1/sessions/{window}/turns", json={"client_turn_id": "wake-in-bed", "text": "这边有事找你。"},
    )
    assert result.status_code == 200, result.text
    after = await bedtime_check()
    assert before == [after.id] and after.available_at <= utcnow()


async def test_automatic_receipt_does_not_need_the_character_even_in_direct_mode(logged_in):
    env = logged_in
    fake = await _setup(env)
    await publish(env, {"dialogue": {"direct_inbound_debug": True}})
    await _sleep(env)
    receipt = await _say(env, "/暂停", 2020)
    assert receipt["delivered"] and receipt["parts_sent"] == len(_sends(fake))
    assert await _mode(env) == "sleep"
    control, = await _rows(["/暂停"])
    assert control.seen_at is None and control.attention_state == "missed"
    reply = await _say(env, "在吗", 2021)
    assert reply["delivered"] and receipt["parts_sent"] + reply["parts_sent"] == len(_sends(fake))
    assert await _mode(env) == "awake"


async def test_private_redelivery_resumes_the_original_without_waking(logged_in, monkeypatch):
    from ling.capabilities import chunking
    from tests.integration import test_outbound_delivery_hardening as delivery

    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0)
    fake = delivery._FakeOneBot(fail_sends={2})
    delivery._install(logged_in, fake)
    await delivery._bind(logged_in)
    first, _ = await delivery._post_with_text(logged_in, delivery._LONG_REPLY, "我出门了", message_id=2022)
    assert not first["delivered"] and first["parts_sent"] == 1
    await _sleep(logged_in)
    resumed = await delivery._post(logged_in, delivery._event_body("我出门了", message_id=2022))
    assert resumed["delivered"] and resumed["turn_id"] == first["turn_id"]
    assert await _mode(logged_in) == "sleep"
    assert fake.texts().count(fake.texts()[0]) == 1


async def test_group_mention_plus_supplement_is_not_an_alarm(room):
    await room.configure(debug=False)
    await _sleep(room.env)
    messages = [MENTION + "看看这个", MENTION, "补充一句", "[CQ:at,qq=34567]救命，我这边出事了"]
    for mid, message in enumerate(messages, 2030):
        outcome = await room.offer(mid, message)
        assert outcome["decision"] == "deferred_attention", outcome
    assert await _mode(room.env) == "sleep" and not room.choices
    async with session_scope() as db:
        messages = (await db.scalars(select(Message).where(Message.role == "user"))).all()
        assert messages and all(m.attention_state == "unseen" and m.turn_id is None for m in messages)
        assert all(not (m.handled_reason or "").startswith("group_direct:") for m in messages)
    await publish(room.env, {"dialogue": {"direct_inbound_debug": True, "group_reply_delivery_enabled": False}})
    blocked = await room.offer(2039, MENTION + "救命，我这边出事了")
    assert blocked["decision"] == "deferred_attention" and await _mode(room.env) == "sleep"
    assert not room.choices and not room.peer.attempts
    await room.configure(debug=True)
    await room.choose(2040, MENTION + "现在呢", PASS)
    assert await _mode(room.env) == "awake" and not room.peer.attempts


@pytest.mark.parametrize(("reaction", "reason"), [
    ("asleep", "missed"), ("stirred", "missed"), ("unknown", "decision_unavailable"),
    ("awake", "declined"), ("awake", "connected"),
])
async def test_only_awake_calls_reach_answer_choice(logged_in, speech, reaction, reason):
    env = logged_in

    async def observe(request):
        assert "模拟世界的观察者" in request.messages[0].content
        assert "手机正在响" in request.messages[1].content
        yield ModelChunk(delta='{"reaction":"' + reaction + '"}')
        yield ModelChunk(done=True, finish_reason="stop")

    window, ticket, model = await incoming_call(
        env, render=observe, answer={"act": "decline" if reason == "declined" else "accept"},
    )
    await _sleep(env)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await send(ws, "bind", call_id=ticket["call_id"], ticket=ticket["ticket"])
        await receive(ws, "bound")
        assert not model.requests and await _mode(env) == "sleep"
        await send(ws, "ready", capture=False, playback=True)
        if reason == "connected":
            await receive(ws, "connected")
            async with session_scope() as db:
                assert await attention(db, env.settings.actor_id, utcnow()) is None
            await hangup(ws)
        else:
            assert (await receive(ws, "ended"))["reason"] == reason
    assert await _mode(env) == ("awake" if reaction == "awake" else "sleep")
    assert sum("接听选择" in r.messages[0].content for r in model.requests) == int(reaction == "awake")
    assert await history(window) == [] and not speech
    async with session_scope() as db:
        call = await db.get_one(VoiceCall, ticket["call_id"])
        assert call.reason == ("hangup" if reason == "connected" else reason)
        assert (call.connected_at is not None) == (reason == "connected")
        if reaction == "awake":
            assert await attention(db, env.settings.actor_id, utcnow())


async def test_withdrawn_call_cannot_wake_on_late_observation(logged_in, speech):
    started = asyncio.Event()
    release = asyncio.Event()

    async def observe(request):
        started.set()
        await release.wait()
        yield ModelChunk(delta='{"reaction":"awake"}')
        yield ModelChunk(done=True, finish_reason="stop")

    env = logged_in
    window, ticket, model = await incoming_call(env, render=observe)
    await _sleep(env)
    async with serving(env.app) as host, media_socket(env, host, ticket) as ws:
        await send(ws, "bind", call_id=ticket["call_id"], ticket=ticket["ticket"])
        await receive(ws, "bound")
        await send(ws, "ready", capture=False, playback=True)
        try:
            await asyncio.wait_for(started.wait(), 8)
            await hangup(ws)
        finally:
            release.set()
    assert await _mode(env) == "sleep" and await history(window) == []
    assert not speech and len(model.requests) == 1
