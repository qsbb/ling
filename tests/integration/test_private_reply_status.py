"""只把本次私聊能核实的上一轮结果提供给选择模型。"""

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from ling.capabilities import chunking
from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, SessionPolicyRow, Turn, Window, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from ling.kernel.decision import PrivateReplyStatus
from ling.kernel.living_receipts import previous_private_reply
from tests.integration.test_attention_tickets import _say, _sends
from tests.integration.test_onebot_loop import (
    _LONG_REPLY,
    FakeOneBot,
    _bind,
    _install,
    _simulate_send_intervals,
)
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(("outcome", "expected"), [
    ("invalid", "回复生成失败"),
    ("rejected", "回复发送失败"),
    ("timeout", "发送结果尚未确认"),
    ("partial", "只确认发出了部分回复"),
    ("delivered", "确认发出回复，不能据此判断对方是否已读"),
])
async def test_reply_fact_reaches_next_burst_without_forcing_speech(
    logged_in, endpoint, monkeypatch, outcome, expected,
):
    class Peer(FakeOneBot):
        async def handler(self, request):
            if outcome == "timeout":
                raise httpx.ReadTimeout("模拟发送超时")
            if outcome == "partial" and self.sent:
                return httpx.Response(200, json={"status": "failed", "retcode": 100})
            return await super().handler(request)

    peer = Peer(fail_after=1 if outcome == "rejected" else None)
    _install(logged_in, peer)
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=False, kind="local")
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0)
    _simulate_send_intervals(monkeypatch)
    ticket = outcome in {"invalid", "delivered"}
    logged_in.app.state.attention_tickets_active = ticket

    draft = "上一轮的茶点草稿"
    replies = ["<<动作 0000 引用 m9>>\n" + draft] * 2 if outcome == "invalid" else [
        _LONG_REPLY if outcome == "partial" else draft,
    ]
    silence = '{"respond":false,"reason":"先不说话"}'
    open_message = '{"action":"look","index":1}'
    if ticket:
        replies[:0] = [open_message, '{"respond":true,"reason":"想回答"}']
    endpoint.script = [({"content": s}, "stop") for s in [*replies, open_message, silence, open_message, silence]]

    async def drain():
        assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]

    await _say(logged_in, "上一轮的茶点问题", 860)
    if ticket:
        await drain()
    logged_in.app.state.attention_tickets_active = True
    sent = len(_sends(peer))
    assert sent == int(outcome in {"delivered", "partial", "rejected"})
    assert "上次处理本私聊" not in str(endpoint.requests[0])
    await _say(logged_in, "刚才那句", 861)
    await _say(logged_in, "我这边没看到", 862)
    await drain()
    decision = endpoint.requests[-1]["messages"]
    assert "要不要回应" in decision[0]["content"]
    prompt = decision[-1]["content"]
    assert expected in prompt
    assert "刚才那句" in prompt and "我这边没看到" in prompt
    assert "上一轮的茶点" not in prompt and "模拟发送超时" not in prompt
    assert "turn_" not in prompt and "msg_" not in prompt
    assert len(_sends(peer)) == sent
    await _say(logged_in, "再说一件事", 863)
    await drain()
    assert len(endpoint.requests) == len(endpoint.script)
    assert "上次处理本私聊" not in str(endpoint.requests[-1]["messages"])
    assert len(_sends(peer)) == sent


async def test_direct_private_choice_after_generation_failure(logged_in, endpoint):
    peer = FakeOneBot()
    _install(logged_in, peer)
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=False, kind="local")
    endpoint.script = [
        ({"content": "<<动作 0000 引用 m9>>\n不能发出的草稿"}, "stop"),
        ({"content": "<<动作 0000 引用 m9>>\n无效重选"}, "stop"),
        ({"content": '{"respond":false,"reason":"想等一等"}'}, "stop"),
    ]
    first = await _say(logged_in, "能看到我发的话吗", 870)
    assert first["handled_as"] == "failed"
    second = await _say(logged_in, "是不是没看见", 871)
    assert second["decision"] == "silence" and not peer.sent
    assert len(endpoint.requests) == 3
    prompt = endpoint.requests[-1]["messages"][-1]["content"]
    assert "回复生成失败" in prompt and "无效重选" not in prompt


async def test_previous_reply_respects_window_visibility_and_attempt(logged_in, endpoint):
    peer = FakeOneBot()
    _install(logged_in, peer)
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=False, kind="local")
    endpoint.script = [({"content": "收到了。"}, "stop")]
    sent = await _say(logged_in, "你好呀", 880)
    assert sent["delivered"]
    async with session_scope() as db:
        turn = await db.get_one(Turn, sent["turn_id"])
        window = await db.get_one(Window, turn.window_id)
        actor, source = (await db.scalars(select(Message).where(
            Message.turn_id == turn.id,
        ).order_by(Message.role))).all()
        assert actor.role == "actor" and source.role == "user"

        async def read():
            await db.flush()
            return await previous_private_reply(db, window, window.subject_id, ())

        assert await read() is PrivateReplyStatus.confirmed
        other = await ConversationService(db).create_window(
            subject_id=window.subject_id, channel="qqbot", title="另一个会话",
        )
        assert await previous_private_reply(db, other, window.subject_id, ()) is None
        assert await previous_private_reply(db, window, "another", ()) is None
        for row, attr in [
            (source, "retracted_at"), (actor, "recalled_at"),
            (actor, "recall_attempted_at"), (source, "memory_hidden_at"), (actor, "memory_hidden_at"),
        ]:
            setattr(row, attr, utcnow())
            assert await read() is None
            setattr(row, attr, None)
        turn.attempt += 1
        assert await read() is None
        turn.attempt -= 1
        assert await read() is PrivateReplyStatus.confirmed
        actor.delivery_confirmed_at = None
        # 单凭本地正文和 replied 意向不足以断言已发出。
        assert await read() is None
        actor.output_modality = "voice"
        actor.speech_delivery_state = "uncertain"
        assert await read() is PrivateReplyStatus.uncertain
        actor.speech_delivery_state = "delivered"
        assert await read() is PrivateReplyStatus.confirmed
        await db.merge(SessionPolicyRow(subject_id=window.subject_id, mode="sealed"))
    logged_in.app.state.attention_tickets_active = True
    endpoint.script.append(({"content": '{"action":"look","index":1}'}, "stop"))
    endpoint.script.append(({"content": '{"respond":false,"reason":"稍后再说"}'}, "stop"))
    await _say(logged_in, "刚才呢", 881)
    assert await process_due_tickets(logged_in.app, now=utcnow() + timedelta(seconds=5)) == ["done"]
    assert len(endpoint.requests) == 3 and "直接提醒" in str(endpoint.requests[-2])
    assert "上次处理本私聊" not in str(endpoint.requests[-2:])
