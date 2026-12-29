"""Real OneBot Webhook/PG, isolated shadow; the model is only an I/O double."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.domains.evidence_kinds import schedule_outcome
from ling.domains.phone import PhoneService
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    IdempotencyKey,
    Message,
    Operation,
    OutboxEvent,
    PhoneStateRow,
    Turn,
    utcnow,
)
from ling.kernel import independent_activity
from ling.kernel import phone_shadow as shadow
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration import test_attention_tickets as inbox
from tests.integration import test_onebot_loop as onebot
from tests.integration.test_phone_schedule_fallback import _seed_ready_segment
from tests.integration.test_work import Model


class Router:
    def __init__(self, *answers: str, on_pickup=None):
        self.answers = list(answers)
        self.on_pickup = on_pickup
        self.calls = []

    async def stream(self, config, *, profile, messages, **kwargs):
        self.calls.append((profile, messages[0].content, json.loads(messages[1].content), kwargs))
        if len(self.calls) == 1 and self.on_pickup is not None:
            await self.on_pickup()
        answer = self.answers.pop(0)
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)


async def _snapshot(actor):
    async with session_scope() as session:
        rows = (
            await session.execute(select(Message.id, Message.attention_state, Message.seen_at, Message.handled_as)
                                  .order_by(Message.id))
        ).all()
        return (rows,
                await session.scalar(select(func.count()).select_from(Turn)),
                await session.scalar(select(func.count()).select_from(Operation)),
                await session.get(PhoneStateRow, actor) is None)


async def _local_window(body_text):
    async with session_scope() as session:
        value = await session.scalar(select(Message.window_id).where(Message.text == body_text))
    assert value is not None
    return value


async def _claim_results():
    async with session_scope() as session:
        return list((await session.scalars(
            select(IdempotencyKey.result_ref).where(IdempotencyKey.scope.startswith("phone-shadow:")),
        )).all())


async def test_leave_is_one_call_and_duplicate_replica_cannot_claim(logged_in):
    env = logged_in
    fake = await inbox._setup(env)
    await inbox._say(env, "周末一起走走？", 6001)
    actor = env.settings.actor_id
    off = replace(env.settings, phone_shadow_enabled=False,
                  phone_shadow_windows=frozenset({await _local_window("周末一起走走？")}))
    on = replace(off, phone_shadow_enabled=True)
    router = Router('{"pickup":"leave"}', '{"pickup":"leave"}')
    moment = utcnow()
    before = await _snapshot(actor)
    assert await shadow.tick(off, router, now=moment) is None
    assert router.calls == []
    attempts = await asyncio.gather(*(shadow.tick(on, router, now=moment) for _ in range(4)))
    assert attempts.count("leave") == 1 and attempts.count(None) == 3
    assert len(router.calls) == 1
    assert router.calls[0][2] == {
        "trigger": "notification", "screen": "private", "scene": "unknown", "availability": "available",
    }
    assert await _snapshot(actor) == before
    assert await _claim_results() == ["notification:leave"]
    assert not inbox._sends(fake)
    from ling.kernel.attention_tickets_runtime import process_due_tickets

    assert await process_due_tickets(env.app, now=moment + timedelta(seconds=5)) == ["done"]
    assert inbox._sends(fake), "影子不读不能阻止真实主链路处理"


async def test_take_rechecks_expiry_and_withdrawal_no_live_effects_or_cross_window(logged_in):
    env = logged_in
    fake = await inbox._setup(env)
    await inbox._say(env, "关键词：研究保密原文 QQ 号码 76543210？", 6101)
    await inbox._say(env, "临时撤回秘密", 6102)
    window = await _local_window("临时撤回秘密")
    assert await _local_window("关键词：研究保密原文 QQ 号码 76543210？") == window
    other = (await onebot._post(env, onebot._event_body(
        message_id=6103, message_type="group", group_id=int(onebot.GROUP),
        message="其他群里的通知暗号", raw_message="其他群里的通知暗号",
    ))).json()
    assert other["accepted"] and await _local_window("其他群里的通知暗号") != window
    allowed = replace(env.settings, phone_shadow_enabled=True,
                      phone_shadow_windows=frozenset({window}))

    async def withdraw():
        async with session_scope() as session:
            row = await session.scalar(select(Message).where(Message.text == "临时撤回秘密"))
            assert row is not None
            row.retracted_at = utcnow()
            row.retracted_after_seen = False

    before = await _snapshot(env.settings.actor_id)
    peer = Router('{"pickup":"take"}', '{"read":[1],"action":"react","focus":1,"put_down":true}',
                  on_pickup=withdraw)
    assert await shadow.tick(allowed, peer, now=utcnow()) == "take:1:react:put_down"
    assert len(peer.calls) == 2
    assert "研究" not in str(peer.calls) and "76543210" not in str(peer.calls)
    assert "秘密" not in str(peer.calls) and "暗号" not in str(peer.calls)
    assert allowed.actor_id not in str(peer.calls) and window not in str(peer.calls)
    items = peer.calls[1][2]["items"]
    assert len(items) == 1 and items[0]["from"] == "联系人1" and items[0]["question"]
    assert all(x[3] == {"allow_fallback": False} for x in peer.calls)
    assert await _snapshot(env.settings.actor_id) == before
    assert not inbox._sends(fake)
    assert await _claim_results() == ["notification:take:1:react:put_down"]


@pytest.mark.parametrize("choice", ["simulate", "rest"])
async def test_only_a_started_commute_creates_a_phone_transition(logged_in, monkeypatch, choice):
    env = logged_in
    settings = replace(env.settings, phone_shadow_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    await _seed_ready_segment(kind="commute", title="一个从不应进入手机提示的地点")
    await worker.handle_life_tick({})
    peer = Router('{"pickup":"take"}', '{"read":[],"action":"pass","put_down":true}')
    # Reaching the scheduled time offers the commute, without changing her scene.
    assert await shadow.tick(settings, peer, now=utcnow()) is None
    assert not peer.calls and not await _claim_results()
    async with session_scope() as session:
        request, = (await session.scalars(select(OutboxEvent.payload).where(
            OutboxEvent.topic == independent_activity.CONSIDER,
        ))).all()
        activity_id = request["source_activity_id"]
        assert schedule_outcome(await session.get_one(ActivityRow, activity_id)) == "pending"

    decision = Model({"action": choice})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", decision)
    await worker.handle_activity_intent_consider(request)
    assert len(decision.inputs) == 1
    async with session_scope() as session:
        activity = await session.get_one(ActivityRow, activity_id)
        assert schedule_outcome(activity) == ("simulating" if choice == "simulate" else "skipped")
    if choice == "rest":
        assert await shadow.tick(settings, peer, now=utcnow()) is None
        assert not peer.calls and not await _claim_results()
        return
    before = await _snapshot(settings.actor_id)
    assert await shadow.tick(settings, peer, now=utcnow()) == "take:0:pass:put_down"
    assert peer.calls[0][2]["trigger"] == "transition" and peer.calls[0][2]["scene"] == "errand"
    assert peer.calls[1][2] == {"items": []}
    assert "地点" not in str(peer.calls)
    assert await _snapshot(settings.actor_id) == before
    assert await shadow.tick(settings, peer, now=utcnow()) is None


@pytest.mark.parametrize("clear", [True, False])
async def test_unknown_scene_cannot_trigger_or_consume_a_transition(logged_in, clear):
    settings = replace(logged_in.settings, phone_shadow_enabled=True, phone_shadow_windows=frozenset())
    now = utcnow()
    peer = Router('{"pickup":"leave"}')
    async with session_scope() as session:
        presence = PresenceService(session, actor_id=settings.actor_id)
        await presence.commit_scene(state="errand" if clear else "unknown", now=now)
        if clear:
            await presence.clear_scene(now=now)
        scene = await presence.scene(now=now)
        assert scene.state == "unknown" and not scene.expired and scene.committed_at == now

    assert await shadow.tick(settings, peer, now=now) is None
    assert not peer.calls and await _claim_results() == []

    # The same timestamp and an actual scene must still trigger the transition.
    async with session_scope() as session:
        await PresenceService(session, actor_id=settings.actor_id).commit_scene(state="errand", now=now)
    assert await shadow.tick(settings, peer, now=now) == "leave"
    assert peer.calls[0][2]["trigger"] == "transition" and peer.calls[0][2]["scene"] == "errand"


async def test_idle_due_and_private_calendar_suppressed(logged_in, monkeypatch):
    env = logged_in
    settings = replace(env.settings, phone_shadow_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    now = utcnow()
    async with session_scope() as session:
        await PresenceService(session, actor_id=settings.actor_id).commit_scene(
            state="errand", source_event_ids=["life_calendar"], now=now,
        )
    peer = Router('{"pickup":"leave"}')
    assert await shadow.tick(settings, peer, now=now) is None
    before = await _snapshot(settings.actor_id)
    async with session_scope() as session:
        await PhoneService(session, actor_id=settings.actor_id).schedule_next(
            minutes=1, now=now-timedelta(seconds=65),
        )
    assert await shadow.tick(settings, peer, now=now) == "leave"
    assert peer.calls[0][2]["trigger"] == "due" and peer.calls[0][2]["scene"] == "unknown"
    assert before[:-1] == (await _snapshot(settings.actor_id))[:-1]
    async with session_scope() as session:
        phone = PhoneService(session, actor_id=settings.actor_id)
        assert await phone.due(now=now)
        assert (await phone.current()).last_looked_at is None


async def test_group_model_decision_does_not_change_live_lane(logged_in):
    env = logged_in
    fake = onebot.FakeOneBot()
    onebot._install(env, fake)
    await onebot._bind(env)
    body = (await onebot._post(env, onebot._event_body(
        message_type="group", group_id=int(onebot.GROUP), message_id=6301,
        message="晚饭？", raw_message="晚饭？",
    ))).json()
    assert body["decision"] == "deferred_attention"
    settings = replace(env.settings, phone_shadow_enabled=True, phone_shadow_windows=frozenset({await _local_window("晚饭？")}))
    before = await _snapshot(settings.actor_id)
    peer = Router('{"pickup":"take"}', '{"read":[1],"action":"voice","focus":1,"put_down":true}')
    assert await shadow.tick(settings, peer) == "take:1:voice:put_down"
    assert all(profile == shadow.GROUP_PROFILE for profile, *_ in peer.calls)
    assert await _snapshot(settings.actor_id) == before
    assert not any(row["action"] == "send_group_msg" for row in fake.sent)


async def test_shadow_timeout_records_only_fixed_failure_label(logged_in):
    env = logged_in
    await inbox._setup(env)
    await inbox._say(env, "普通私聊", 6500)
    settings = replace(env.settings, phone_shadow_enabled=True, phone_shadow_windows=frozenset({await _local_window("普通私聊")}))

    class TimeoutRouter:
        async def stream(self, *args, **kwargs):
            from ling.ports.model import ModelError, ModelErrorKind

            raise ModelError(ModelErrorKind.timeout, "内部诊断仅留在路由")
            yield None

    now = utcnow()
    assert await shadow.tick(settings, TimeoutRouter(), now=now) == "timeout"
    assert await shadow.tick(settings, TimeoutRouter(), now=now) is None
    assert await _claim_results() == ["notification:timeout"]


@pytest.mark.parametrize("result", [
    '{"read":[true],"action":"text","focus":1,"put_down":true}',
    '{"read":[2],"action":"text","focus":1,"put_down":true}',
    '{"read":[1],"action":"text","focus":2,"put_down":true}',
    '{"read":[1],"action":"text","focus":1,"put_down":"true"}',
    '{"read":[1],"action":"voice","focus":1,"put_down":true,"text":"never"}',
    '{"read":[1],"action":"pass","action":"react","focus":1,"put_down":true}',
])
def test_reject_unbounded_model_payload(result):
    assert shadow.parse_review(result, 1) is None


def test_can_keep_holding_without_suggesting_response():
    result = shadow.parse_review('{"read":[1],"action":"pass","put_down":false}', 1)
    assert result and result.put_down is False and result.action == "pass"


async def test_late_live_read_is_not_counted_as_shadow_read(logged_in):
    env = logged_in
    await inbox._setup(env)
    await inbox._say(env, "回头见", 6600)
    window = await _local_window("回头见")
    settings = replace(env.settings, phone_shadow_enabled=True, phone_shadow_windows=frozenset({window}))

    class LiveRouter(Router):
        async def stream(self, config, **kwargs):
            if len(self.calls) == 1:
                async with session_scope() as session:
                    message = await session.scalar(select(Message).where(Message.text == "回头见"))
                    assert message is not None
                    message.attention_state = "seen"
            async for piece in super().stream(config, **kwargs):
                yield piece

    peer = LiveRouter('{"pickup":"take"}', '{"read":[1],"action":"pass","put_down":false}')
    assert await shadow.tick(settings, peer) == "take_stale"
    assert await _claim_results() == ["notification:take_stale"]
    assert len(peer.calls) == 2


async def test_only_fresh_explicit_notifications_once_each_without_hourly_cap(logged_in):
    env = logged_in
    await inbox._setup(env)
    await inbox._say(env, "过时了", 6700)
    await inbox._say(env, "先别看", 6701)
    moment = utcnow()
    window = await _local_window("先别看")
    settings = replace(env.settings, phone_shadow_enabled=True, phone_shadow_windows=frozenset({window}))
    async with session_scope() as session:
        msg = await session.scalar(select(Message).where(Message.text == "过时了"))
        assert msg is not None
        msg.created_at = moment - timedelta(minutes=5)
        unseen = await session.scalar(select(Message).where(Message.text == "先别看"))
        assert unseen is not None
        unseen.memory_hidden_at = moment
    peer = Router(*(['{"pickup":"leave"}'] * 10))
    assert await shadow.tick(settings, peer, now=moment) is None
    # This allowed window sorts after the first sixteen configured IDs.
    settings = replace(settings, phone_shadow_windows=frozenset({window, *(f"0{i}" for i in range(16))}))
    for n in range(10):
        await inbox._say(env, f"另一个可见候选 {n}", 6702+n)
        now = utcnow()
        assert await shadow.tick(settings, peer, now=now) == "leave"
        assert await shadow.tick(settings, peer, now=now) is None
    assert len(peer.calls) == 10
