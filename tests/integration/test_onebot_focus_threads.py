"""OneBot group replies keep their thread through the decision, turn and next look."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.attention.service import MIN_LLM_INTERVAL_SECONDS
from ling.infra.db import session_scope
from ling.infra.models import AttentionCursorRow, Message, Window, utcnow
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration import test_onebot_loop as ob
from tests.integration.test_attention_reply_delivery import (
    _set_group_reply_delivery,
    _set_window_persona,
)


@pytest.mark.parametrize(("mode", "action", "receipt"), [
    ("on", "speak", "replied"),
    ("on", "react", "reacted"),
    ("shadow", "speak", None),
])
async def test_group_followup_keeps_speakers_quotes_and_actual_participation(
    logged_in, monkeypatch, mode, action, receipt,
):
    env = logged_in
    peer = ob.FakeOneBot()
    connector = ob._install(env, peer)
    await ob._bind(env)
    await _set_group_reply_delivery(env, enabled=True)

    async def send(mid, sender, text):
        response = await ob._post(env, ob._event_body(
            message_type="group", group_id=int(ob.GROUP), message_id=mid, user_id=int(sender),
            sender={"nickname": "同名小禾"}, message=text, raw_message=text,
        ))
        assert response.json()["decision"] == "deferred_attention", response.text

    a, b = ob.QQ_USER, "20003"
    await send(711, a, "上次讨论的旧地点")
    async with session_scope() as db:
        window_id = await db.scalar(select(Window.id).where(Window.channel == "onebot"))
        old = await db.scalar(select(Message).where(Message.window_id == window_id, Message.role == "user"))
        old.attention_state = "seen"
        old.handled_as = "ignored"

    await _set_window_persona(window_id, "observer", "我喜欢在天台拍星轨")
    settings = replace(env.settings, onebot_focused_group_windows=frozenset({window_id}),
                       onebot_focused_group_mode=mode)
    monkeypatch.setattr(env.app.state, "settings", settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)

    async def connector_for(window):
        assert window.id == window_id
        return connector

    choices = ['{"action":"watch"}', json.dumps({"action": action, "focus": 3}), '{"action":"pass"}']
    decisions, generations = [], []

    async def stream(config, *, profile, messages, **kwargs):
        if profile == "dialogue.group":
            decisions.append((messages[0].content, json.loads(messages[-1].content)["messages"]))
            text = choices[len(decisions) - 1]
        else:
            generations.append("\n".join(msg.content for msg in messages))
            text = "天台能架脚架吗？"
        yield ModelChunk(delta=text), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=text)

    monkeypatch.setattr(worker, "_connector_for_window", connector_for)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", env.app.state.router)
    monkeypatch.setattr(env.app.state.router, "stream", stream)

    async def next_look():
        async with session_scope() as db:
            cursor = await db.get(AttentionCursorRow, window_id)
            cursor.last_call_at = utcnow() - timedelta(seconds=MIN_LLM_INTERVAL_SECONDS)
            cursor.next_due_at = utcnow()
        await worker.handle_attention_tick({})

    await send(712, a, "今晚在哪里拍星星")
    await send(713, b, "缺人开黑")
    await worker.handle_attention_tick({})
    assert len(decisions) == 1 and not peer.sent
    assert '"watch"' in decisions[0][0]
    assert all(not item["watched"] for item in decisions[0][1])

    await send(714, b, "[CQ:reply,id=712]我找到一个天台")
    await send(715, a, "[CQ:reply,id=711]上次去过")
    await next_look()
    assert len(decisions) == 2
    prompt, items = decisions[1]
    assert "我喜欢在天台拍星轨" in prompt and '"watch"' not in prompt
    assert [m["watched"] for m in items] == [True, True, False, False]
    assert [m["speaker"] for m in items] == [1, 2, 2, 1]
    assert [m.get("reply_to") for m in items] == [None, None, 1, None]
    assert all(secret not in str(items) for secret in (window_id, old.id, "上次讨论的旧地点"))
    if receipt == "replied":
        assert [call["action"] for call in peer.sent] == ["send_group_msg"]
        assert len(generations) == 1
        data, _ = json.JSONDecoder().raw_decode(generations[0], generations[0].index('{"selected":'))
        selected = data["selected"]
        assert [m["i"] for m in data["others"]] == [1, 2, 4]
        assert selected["i"] == 3 and selected["speaker"] == 2 and selected["reply_to"] == 1
        assert "我找到一个天台" in selected["text"]
        assert "今晚在哪里拍星星" in generations[0] and "上次讨论的旧地点" not in generations[0]
    elif receipt == "reacted":
        assert [call["action"] for call in peer.sent] == ["set_msg_emoji_like"]
        assert str(peer.sent[0]["body"]["message_id"]) == "714"
        assert not generations
    else:
        assert not peer.sent and not generations

    # A new batch reuses the speaker numbers in the opposite order. Only an
    # actual confirmation for b in this group can change her next decision input.
    before = len(peer.sent)
    await send(716, b, "还在吗")
    await send(717, a, "游戏开了")
    await next_look()
    assert len(decisions) == 3 and len(peer.sent) == before
    following = decisions[-1][1]
    assert [m.get("your_recent_action") for m in following] == [receipt, None]
    assert "我找到一个天台" not in str(following)


async def test_recent_action_excludes_other_windows_hidden_messages_and_unconfirmed_plans(logged_in):
    from types import SimpleNamespace

    from ling.domains.attention.focused import FOCUSED_PICKED, FOCUSED_SOURCE_TTL
    from ling.domains.conversation.service import ConversationService
    from ling.kernel.group_focus import make_focused_chooser
    from tests.integration.test_attention_polling import _group_window

    current = await _group_window(logged_in, "听星")
    other = await _group_window(logged_in, "别处")
    now = utcnow()
    rows = [
        ("success", current, {"handled_as": "reacted"}),
        ("elsewhere", other, {}),
        ("hidden", current, {"memory_hidden_at": now}),
        ("withdrawn", current, {"retracted_at": now, "retracted_after_seen": True}),
        ("expired", current, {"created_at": now - FOCUSED_SOURCE_TTL}),
        ("pending", current, {"handled_as": "pending"}),
        ("unknown", current, {"handled_as": "failed"}),
        ("other_mode", current, {"handled_reason": "legacy"}),
    ]
    captured = []

    class Router:
        async def stream(self, config, *, profile, messages, **kwargs):
            captured.extend(json.loads(messages[-1].content)["messages"])
            yield ModelChunk(delta='{"action":"pass"}'), StreamOutcome()

    async with session_scope() as db:
        conversation = ConversationService(db)
        for sender, source, attrs in rows:
            previous = await conversation.add_message(
                source, role="user", text="旧话不应再次出现",
                sender_subject_id=sender, attention_state="seen",
                handled_reason=FOCUSED_PICKED, handled_as="replied",
            )
            row = await db.get(Message, previous.message_id)
            for key, value in attrs.items():
                setattr(row, key, value)
        candidates = [
            await conversation.add_message(current, role="user", text="晚安", sender_subject_id=sender)
            for sender, _, _ in rows
        ]
        choose = make_focused_chooser(
            session=db, window_id=current, router=Router(), persona_id=None,
            config=SimpleNamespace(dialogue=SimpleNamespace(group_turn_budget=1)),
        )
        assert (await choose(candidates, {})).action == "pass"
    assert [item.get("your_recent_action") for item in captured] == ["reacted", *([None] * (len(rows) - 1))]
    assert "旧话不应再次出现" not in str(captured)
