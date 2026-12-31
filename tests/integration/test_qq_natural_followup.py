"""Signed OneBot ingress + actual DB/chooser; model and delivery are offline substitutes."""
from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.attention.service import FOCUS_TTL_MINUTES, GroupAttentionScheduler
from ling.infra.db import session_scope
from ling.infra.models import Message, utcnow
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_reply_failure_diagnosis import (
    GROUP,
    QQ_USER,
    _event_body,
    _FakeOneBot,
    _install,
    _post,
)

pytestmark = [pytest.mark.w0_web, pytest.mark.usefixtures("enabled_group_replies")]
PROMPT = "你可以调用工具吗"
REPLY = "在呀，怎么啦？"


async def _setup(env, monkeypatch, *, debug, budget=3, reply_text=REPLY):
    fake = _FakeOneBot()
    connector = _install(env, fake)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", env.app.state.router)
    choices = []
    generations = []

    async def stream(config, *, messages, **kwargs):
        if kwargs["profile"] == "life.action" and "群通知" in messages[0].content:
            # Choose the unopened notification before the group model sees its content.
            packet = json.loads(messages[-1].content)
            notice, = packet["群通知"]
            assert PROMPT not in str(notice) and REPLY not in str(notice)
            answer = json.dumps({"action": "look", "index": notice["序号"], "device": packet["可选设备"][0]})
            yield ModelChunk(delta=answer), StreamOutcome()
            yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=answer, finish_reason="stop")
            return
        if kwargs["profile"] == "dialogue.group":
            prompt = messages[-1].content
            # 先由模型同意点名建立已送达的上文，单独记录后续普通消息的判断。
            respond = "是否被点名：是" in prompt
            if not respond:
                choices.append(prompt)
                respond = "此人上次说" in prompt and reply_text in prompt and PROMPT in prompt
            answer = json.dumps({"respond": respond, "reason": "角色判断", "length": "normal"})
        else:
            generations.append(messages)
            answer = reply_text
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    draft = await env.client.put("/v1/settings/draft", json={"dialogue": {
        "direct_inbound_debug": debug,
        "group_attention_deferred": True, "group_turn_budget": budget, "rest_may_skip": False, "quiet_start": [0, 0], "quiet_end": [0, 0],
    }})
    assert draft.status_code == 200, draft.text
    assert (await env.client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})).status_code == 200

    async def event(mid, msg, who=QQ_USER, group=GROUP):
        body = _event_body(message_type="group", sub_type="normal", group_id=int(group), user_id=int(who),
                           message_id=mid, message=msg, raw_message=msg)
        res = await _post(env, body)
        assert res.status_code == 200, res.text
        return res.json()

    return event, choices, generations


@pytest.mark.parametrize("reply", [True, False])
async def test_followup_debug_real_turn_context_not_forced(logged_in, monkeypatch, reply):
    event, choices, generations = await _setup(logged_in, monkeypatch, debug=True)
    first = await event(801, "[CQ:at,qq=10001]在吗")
    assert first["delivered"] and not choices
    # Neither a bystander nor explicit other-target nor a different window inherits it.
    assert not (await event(802, PROMPT, who="222"))["delivered"]
    assert not (await event(803, PROMPT, group="333"))["delivered"]
    assert not (await event(804, "[CQ:at,qq=222]" + PROMPT))["delivered"]
    assert not (await event(805, "[CQ:reply,id=802]" + PROMPT))["delivered"]
    assert len(choices) == 4 and all("此人上次说" not in prompt for prompt in choices)
    choices.clear()
    # Start another visible exchange after the sender redirected the prior one.
    assert (await event(806, "[CQ:at,qq=10001]想问你件事"))["delivered"]
    words = PROMPT if reply else "明天开黑的先报个名"
    got = await event(807, words)
    assert len(choices) == 1
    assert "想问你件事" in choices[0] and REPLY in choices[0] and words in choices[0]
    assert "是否接着角色的话：否" not in choices[0]
    assert got["delivered"] is reply
    assert (await event(807, words))["duplicate"]
    assert len(choices) == 1 and len(generations) == (3 if reply else 2)


@pytest.mark.parametrize("withdrawn", [False, True])
async def test_normal_phone_defers_then_chooses_actual_speaker(logged_in, monkeypatch, withdrawn):
    from ling.domains.attention.exchange import poll_reply_source

    event, choices, _ = await _setup(logged_in, monkeypatch, debug=False)
    assert (await event(850, "[CQ:at,qq=10001]在吗"))["delivered"]
    waiting = await event(851, PROMPT)
    assert waiting["decision"] == "deferred_attention" and not choices
    assert (await event(852, "我来晚了", who="222"))["decision"] == "deferred_attention"
    async with session_scope() as db:
        window_id = await db.scalar(select(Message.window_id).where(Message.text == PROMPT))
        assert window_id
        cursor = await GroupAttentionScheduler(db, actor_id="actor_ling").ensure_cursor(window_id)
        cursor.next_due_at = utcnow() - timedelta(seconds=1)
        if withdrawn:
            prior = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
            prior.recalled_at = utcnow()
    await worker.handle_attention_tick({})
    if withdrawn:
        assert len(choices) == 1 and PROMPT in choices[0] and REPLY not in choices[0]
        return
    assert len(choices) == 1 and REPLY in choices[0] and "我来晚了" in choices[0]
    async with session_scope() as db:
        target = (await db.scalars(select(Message).where(Message.text == PROMPT))).one()
        other = (await db.scalars(select(Message).where(Message.text == "我来晚了"))).one()
        assert target.sender_subject_id != other.sender_subject_id
        assert target.handled_as == "replied" and other.handled_as != "replied"
        delivered = await db.scalar(select(Message.turn_id).where(
            Message.window_id == window_id, Message.role == "actor", Message.sequence > other.sequence,
            Message.delivery_confirmed_at.is_not(None),
        ))
        assert delivered and await poll_reply_source(db, turn_id=delivered) == target.id
        assert target.turn_id is None


async def test_natural_followup_obeys_group_budget(logged_in, monkeypatch):
    event, choices, _ = await _setup(logged_in, monkeypatch, debug=True, budget=1)
    assert (await event(860, "[CQ:at,qq=10001]在吗"))["delivered"]
    assert not (await event(861, PROMPT))["delivered"]
    assert not choices


@pytest.mark.parametrize("unavailable", ["not_sent", "withdrawn", "hidden_input", "withdrawn_input", "arrived_before_receipt", "stale"])
async def test_only_delivered_visible_history_can_activate(logged_in, monkeypatch, unavailable):
    event, choices, _ = await _setup(logged_in, monkeypatch, debug=True)
    got = await event(870, "[CQ:at,qq=10001]在吗")
    assert got["delivered"]
    async with session_scope() as db:
        rows = (await db.scalars(select(Message).where(Message.turn_id == got["turn_id"]))).all()
        actor = next(m for m in rows if m.role == "actor")
        if unavailable == "not_sent":
            actor.delivery_confirmed_at = None
        elif unavailable == "withdrawn":
            actor.recalled_at = utcnow()
        elif unavailable == "hidden_input":
            next(m for m in rows if m.role == "user").memory_hidden_at = utcnow()
        elif unavailable == "withdrawn_input":
            source = next(m for m in rows if m.role == "user")
            source.retracted_at = utcnow()
            source.retracted_after_seen = True
        elif unavailable == "stale":
            actor.delivery_confirmed_at = utcnow() - timedelta(minutes=FOCUS_TTL_MINUTES + 1)
        else:
            actor.delivery_confirmed_at = utcnow() + timedelta(minutes=1)
    assert not (await event(871, PROMPT))["delivered"]
    assert len(choices) == 1 and "此人上次说" not in choices[0]


@pytest.mark.parametrize("target", ["ordinary", "mention", "inline", "quote"])
async def test_signed_qqbot_followup_respects_explicit_target(logged_in, monkeypatch, target):
    from dataclasses import replace

    from tests.integration import test_qqbot_loop as official

    _, choices, _ = await _setup(logged_in, monkeypatch, debug=True)
    official._install(logged_in, cfg=replace(official.CFG, accept_full_group=True))
    await official._bind(logged_in)
    first = await official._post(logged_in, official._group_event(msg_id="first-exchange"))
    assert first.json()["delivered"] and not choices
    packet = json.loads(official._group_event(content=PROMPT, msg_id="next-message"))
    packet["t"] = "GROUP_MESSAGE_CREATE"
    if target == "mention":
        packet["d"]["mentions"] = [{"member_openid": "another-member", "is_you": False}]
    elif target == "inline":
        packet["d"]["content"] = "<@!another-member> " + PROMPT
    elif target == "quote":
        packet["d"]["message_reference"] = {"message_id": "someone-else"}
    second = await official._post(logged_in, json.dumps(packet).encode())
    assert second.status_code == 200 and second.json()["accepted"]
    if target == "ordinary":
        assert len(choices) == 1 and REPLY in choices[0]
        assert second.json()["delivered"]
    else:
        assert len(choices) == 1 and "此人上次说" not in choices[0]
        assert not second.json()["delivered"]


@pytest.mark.parametrize("debug", [True, False])
async def test_group_followup_keeps_the_end_of_both_messages_and_no_partial_duplicate(
    logged_in, monkeypatch, debug,
):
    request = "这份演出安排" + "写着周六下午开场，" * 37 + "最后一行更正为周日。"
    reply = "看到了，" + "细节我再看一遍，" * 36 + "请以周日为准。"
    event, choices, _ = await _setup(logged_in, monkeypatch, debug=debug, reply_text=reply)
    assert (await event(932, "[CQ:at,qq=10001]" + request))["delivered"]
    followup = "还有个问题" + "先说明一下背景，" * 37 + PROMPT
    await event(933, followup)
    if not debug:
        async with session_scope() as db:
            window_id = await db.scalar(select(Message.window_id).where(Message.text == followup))
            cursor = await GroupAttentionScheduler(db, actor_id="actor_ling").ensure_cursor(window_id)
            cursor.next_due_at = utcnow() - timedelta(seconds=1)
        await worker.handle_attention_tick({})
    prompt, = choices
    assert "最后一行更正为周日" in prompt and "请以周日为准" in prompt
    assert followup in prompt and prompt.count("还有个问题") == 1
