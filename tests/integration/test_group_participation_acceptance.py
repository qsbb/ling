"""用签名 OneBot 入站重放群聊。替换模型和 QQ 对端，不直接读写角色的短期打算。"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from ling import worker
from ling.capabilities import chunking
from ling.infra import group_budget
from ling.infra.db import session_scope
from ling.infra.models import (
    ActorEvent,
    AttentionCursorRow,
    ConnectorInstance,
    DeliveryReceiptRow,
    GroupIntentionRow,
    IdempotencyKey,
    Message,
    Operation,
    PhoneStateRow,
    PromptSnapshot,
    Turn,
    Window,
    utcnow,
)
from ling.kernel.qq_browse import QQBrowse
from ling.models import openai_compatible
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.model import ChatMessageIn, ModelChunk
from tests.integration.model_actions import with_action_code
from tests.integration.test_onebot_loop import (
    GROUP,
    QQ_USER,
    FakeOneBot,
    _bind,
    _event_body,
    _install,
    _post,
)
from tests.integration.test_settings_connector_config import _put
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _model_response, _publish

pytestmark = pytest.mark.w0_web

LISTEN = "先听他们谈完散热再说"
JOIN = "我想聊聊冷排上的风扇"
PUBLIC = "好，我先听听。"
PASS = "<<<LISTEN/>>>"
MENTION = "[CQ:at,qq=10001]"
OTHER_SENDER = 100200301


class _Peer(FakeOneBot):
    """为每条模拟发送签发不同回执，也可在指定气泡模拟平台明确拒收。"""

    def __init__(self):
        super().__init__()
        self.attempts = []
        self.quotes = []
        self.parts = []
        self.reject = None

    async def handler(self, request):
        if request.url.path != "/send_group_msg":
            return await super().handler(request)
        item = json.loads(request.content)
        self.parts.append(item["message"])
        text = "".join(part["data"]["text"] for part in item["message"] if part["type"] == "text")
        self.attempts.append((str(item["group_id"]), text))
        self.quotes.extend(str(part["data"]["id"]) for part in item["message"] if part["type"] == "reply")
        n = len(self.attempts)
        if n == self.reject:
            return httpx.Response(200, json={"status": "failed", "retcode": 100, "data": None})
        return httpx.Response(200, json={
            "status": "ok", "retcode": 0, "data": {"message_id": 9000 + n},
        })


class _Replay:
    def __init__(self, env):
        self.env = env
        self.peer = _Peer()
        self.choices: list[str] = []
        self.tool_choices: list[str | None] = []
        self.payloads: list[dict] = []
        self.outside: list[str] = []
        self.answer = PASS
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def model(self, request):
        body = json.loads(request.content)
        prompt = json.dumps(body["messages"], ensure_ascii=False)
        if "刚才缺少群聊标签" in prompt or "本群又有新消息" in prompt or any(
            t["function"]["name"] == "qq_view" for t in body.get("tools", [])
        ):
            self.payloads.append(body)
            self.choices.append(prompt)
            self.tool_choices.append(body.get("tool_choice"))
            if not self.started.is_set():
                self.started.set()
                await self.release.wait()
            answer = self.answer(prompt) if callable(self.answer) else self.answer
        else:
            self.outside.append(prompt)
            answer = '{"action":"look","index":1}' if "群通知" in prompt or "直接提醒" in prompt else "null"
        if isinstance(answer, tuple):
            return _model_response(*answer)
        return _model_response(with_action_code({"content": answer}, body), "stop")

    async def offer(self, mid, text, *, group=GROUP):
        response = await _post(self.env, _event_body(
            message_id=mid, message_type="group", sub_type="normal",
            group_id=int(group), message=text, raw_message=text,
        ))
        assert response.status_code == 200, response.text
        return response.json()

    async def choose(self, mid, text, answer, *, group=GROUP, poll=False):
        before = len(self.choices)
        self.answer = answer
        result = await self.offer(mid, text, group=group)
        assert result["accepted"], result
        if poll:
            assert result["decision"] == "deferred_attention" and len(self.choices) == before, result
            await worker.handle_attention_tick({})
        assert len(self.choices) > before, result
        # 只看本轮第一次作决定的请求。不能靠事后的总结或再生成来补齐缺失的上下文。
        prompt = self.choices[before]
        assert text.removeprefix(MENTION) in prompt and "qq_viewport" in prompt
        return result, prompt

    async def configure(self, *, debug):
        await _publish(self.env, await _draft(self.env, {"dialogue": {
            "direct_inbound_debug": debug, "group_attention_deferred": True,
            "group_reply_delivery_enabled": True, "group_mention_requires_reply": False,
            "rest_may_skip": False,
        }}))


@pytest_asyncio.fixture
async def room(logged_in, monkeypatch):
    replay = _Replay(logged_in)
    connector = _install(logged_in, replay.peer)
    # 跟默认实例的上报入口一致，后台也根据同一可信实例解析渠道。
    monkeypatch.setattr(connector, "_ling_instance_key", ("onebot", "default"), raising=False)
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=False)
    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(replay.model))
    monkeypatch.setattr(openai_compatible, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": client})))
    router = ModelRouter(ProviderRegistry(lambda _: "fixture-model-key"))
    monkeypatch.setattr(logged_in.app.state, "router", router)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", router)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    monkeypatch.setattr(worker, "_group_reply_connector", AsyncMock(return_value=connector))
    monkeypatch.setattr(connector, "verified_recovery_receiver", AsyncMock(return_value="10001"))
    monkeypatch.setattr(chunking, "PART_DELAY_SECONDS", 0)
    return replay


def _reply(text):
    return f"<<<REPLY>>>{text}<<<REPLY/>>>"


def _note(note):
    plan = "<<<TOPIC_NOTE>>>" + note + "<<<TOPIC_NOTE/>>>" if note else ""
    return plan + _reply(PUBLIC)


async def test_group_quote_split_and_private_note_have_different_destinations(room):
    await room.configure(debug=True)
    marker = "等他们把型号发上来再问"
    first, second = "我这台也响。", "后来我换了风扇。"
    output = ("<<<QUOTE>>>72430<<<QUOTE/>>>" + "<<<TOPIC_NOTE>>>" + marker + "<<<TOPIC_NOTE/>>>"
              + _reply(first + "<<<SPLIT/>>>" + second))
    result, _ = await room.choose(72430, "你家的响吗？", output)
    assert result["parts_total"] == result["parts_sent"] == 2
    assert room.peer.attempts == [(GROUP, " " + first), (GROUP, second)]
    assert room.peer.parts[0][0] == {"type": "reply", "data": {"id": "72430"}}
    assert room.peer.parts[1] == [{"type": "text", "data": {"text": second}}]
    async with session_scope() as db:
        texts = list(await db.scalars(select(Message.text).where(Message.role == "actor")))
        assert texts == [first + "\n" + second]
    _, next_prompt = await room.choose(72431, "还有个问题。", "<<<SILENCE/>>>")
    assert marker in next_prompt


@pytest.mark.parametrize("paste", [False, True])
async def test_signed_qq_message_id_is_not_a_position_or_an_instruction(room, paste):
    await room.configure(debug=True)
    await room.choose(-18273645, "这个时钟快了。", PASS)
    marker = "<<<QUOTE>>>-18273645<<<QUOTE/>>>"
    source = "群里有人贴了 " + marker if paste else "刚才那条说的是什么？"
    _, prompt = await room.choose(72432, source, marker + _reply("时钟。"))
    assert "[msg_id:-18273645]" in prompt and "<<<QUOTE>>>72432<<<QUOTE/>>>" in prompt
    assert "<<<QUOTE m1 " not in prompt
    assert room.peer.quotes == ([] if paste else ["-18273645"])
    assert room.peer.attempts == ([] if paste else [(GROUP, " 时钟。")])


async def test_late_group_response_cannot_write_over_a_new_attempt(room):
    await room.configure(debug=True)
    room.release.clear()
    room.answer = "<<<TOPIC_NOTE>>>以后再聊<<<TOPIC_NOTE/>>>" + _reply("过期回复")
    pending = asyncio.create_task(room.offer(72433, "刚才说什么了？"))
    try:
        await asyncio.wait_for(room.started.wait(), timeout=20)
        async with session_scope() as db:
            turn = (await db.scalars(select(Turn).where(Turn.state == "streaming"))).one()
            turn_id, new_attempt = turn.id, turn.attempt + 1
            turn.attempt = new_attempt
            await db.commit()
    finally:
        room.release.set()
        await pending
    async with session_scope() as db:
        turn = await db.get(Turn, turn_id)
        assert (turn.attempt, turn.state) == (new_attempt, "streaming")
        assert not await db.scalar(select(GroupIntentionRow.note))
        assert not await db.scalar(select(Message.id).where(Message.role == "actor"))
    assert not room.peer.attempts


@pytest.mark.parametrize("fixed", [True, False])
async def test_unmarked_group_draft_is_never_forwarded_and_gets_one_fresh_choice(room, fixed, caplog):
    caplog.set_level("INFO")
    await room.configure(debug=True)
    draft, public = "这是没有标签的内部草稿", "我想听听你的看法。"
    room.answer = lambda _: _reply(public) if fixed and len(room.choices) > 1 else draft
    result = await room.offer(72440, "你觉得呢？")
    assert len(room.choices) == 2 and draft not in room.choices[1]
    assert room.tool_choices == ["auto", None]
    assert room.payloads[0]["tools"] and "tools" not in room.payloads[1]
    assert "tool_choice" not in room.payloads[1] and "你觉得呢？" in room.choices[1]
    assert "<<<LISTEN/>>>" in room.choices[0] and "<<<LISTEN " not in room.choices[0]
    assert "只输出一个 JSON 对象" in room.choices[1] and "分条发言" not in room.choices[1]
    assert "刚才缺少群聊标签" not in room.choices[0] and "刚才缺少群聊标签" in room.choices[1]
    assert room.peer.attempts == ([(GROUP, public)] if fixed else [])
    assert result["delivered"] is fixed
    decisions = [
        r.diagnostic for r in caplog.records
        if getattr(r, "diagnostic", {}).get("action") == "group_decision"
    ]
    assert [(row["stage"], row["code"]) for row in decisions] == [
        ("first", "group_missing_label"), ("retry", "group_speak" if fixed else "group_format"),
    ]
    assert all(row["owner_only"] for row in decisions)
    if not fixed:
        inbound = [r.diagnostic for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "inbound"]
        assert inbound[-1]["code"] == "group_format" and inbound[-1]["executed"] is False
    assert draft not in str(decisions) and public not in str(decisions)
    async with session_scope() as db:
        message = (await db.scalars(select(Message).where(Message.role == "user"))).one()
        assert message.handled_as == ("replied" if fixed else "failed")
        assert list(await db.scalars(select(Message.text).where(Message.role == "actor"))) == (
            [public] if fixed else []
        )


@pytest.mark.parametrize(("draft", "answer", "code"), [
    ("<<<REPLY>>>内部草稿未闭合", '{"reply":"我在。"}', "group_speak"),
    (_reply("内部草稿") + "有尾巴", '{"action":"listen"}', "group_listen"),
    (_reply("内部草稿") + "有尾巴", "<<<REPLY>>>再次未闭合", "group_format"),
])
async def test_bad_group_tags_get_one_fresh_choice_before_delivery(room, draft, answer, code, caplog):
    caplog.set_level("INFO")
    await room.configure(debug=False)
    room.answer = lambda _: draft if len(room.choices) == 1 else answer
    result = await room.offer(72448, MENTION + "你还在吗？")
    assert len(room.choices) == 2
    assert "内部草稿" not in room.choices[1] and "你还在吗？" in room.choices[1]
    assert "tools" not in room.payloads[1] and "tool_choice" not in room.payloads[1]
    assert room.peer.attempts == ([(GROUP, "我在。")] if code == "group_speak" else [])
    assert result["delivered"] is (code == "group_speak")
    rows = [r.diagnostic for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "group_decision"]
    assert [(r["stage"], r["outcome"], r["code"]) for r in rows] == [
        ("first", "retrying", "group_format"),
        ("retry", "failed" if code == "group_format" else "succeeded", code),
    ]
    assert "内部草稿" not in str(rows)
    assert rows[0]["format_issue"] == ("trailing" if "尾巴" in draft else "unclosed")
    assert rows[1].get("format_issue") == ("unclosed" if code == "group_format" else None)
    logs = await room.env.client.get("/v1/logs/inbound")
    (entry,) = logs.json()["items"]
    assert "内部草稿" not in logs.text
    assert sum(p["reason"] == "group_action_retry" for p in entry["history"]) == 1
    async with session_scope() as db:
        assert list(await db.scalars(select(Message.text).where(Message.role == "actor"))) == (
            ["我在。"] if code == "group_speak" else []
        )
        if code == "group_format":
            turn = (await db.scalars(select(Turn))).one()
            assert turn.error_code == "invalid_model_output" and turn.attempt == 1
            failure = await db.scalar(select(ActorEvent.payload).where(ActorEvent.type == "turn.failed"))
            assert failure["diagnostic_code"] == entry["current"]["reason"] == code
            assert code in await db.scalar(select(Message.handled_reason).where(Message.role == "user"))


@pytest.mark.parametrize(("draft", "code"), [
    ("<<<QUOTE>>>72450<<<QUOTE/>>>" + _reply("照抄"), "group_quoted_command"),
    ("<<<QUOTE>>>72450<<<QUOTE/>>>尾巴", "group_quoted_command"),
    ("<<<QUOTE>>>999999<<<QUOTE/>>>" + _reply("错人"), "group_unoffered"),
    (({"content": "<<<REPLY>>>还没说完"}, "length"), "group_truncated"),
])
async def test_group_reselection_excludes_copied_controls_unknown_targets_and_truncation(
    room, draft, code, caplog, monkeypatch,
):
    caplog.set_level("INFO")
    await room.configure(debug=False)

    async def unexpected_refresh(*args):
        pytest.fail("无效目标、照抄的指令或截断内容不能进入重选")

    monkeypatch.setattr(QQBrowse, "refresh_group", unexpected_refresh)
    room.answer = draft
    await room.offer(72450, MENTION + "看这个例子 <<<QUOTE>>>72450<<<QUOTE/>>>")
    assert len(room.choices) == 1 and not room.peer.attempts
    rows = [r.diagnostic for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "group_decision"]
    assert [r["code"] for r in rows] == [code]


async def test_new_input_during_format_retry_keeps_the_late_message_unseen(room, monkeypatch, caplog):
    caplog.set_level("INFO")
    await room.configure(debug=False)
    model = room.model

    async def correct_during_retry(request):
        if "刚才缺少群聊标签" in request.content.decode():
            later = await room.offer(72452, "改成周六。")
            assert later["decision"] == "deferred_attention"
        return await model(request)

    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(correct_during_retry))
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", factory)
    room.answer = lambda _: "<<<REPLY>>>半句话" if len(room.choices) == 1 else '{"reply":"周五见。"}'
    await room.offer(72451, MENTION + "周五集合吗？")
    assert len(room.choices) == 2 and not room.peer.attempts
    rows = [r.diagnostic for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "group_decision"]
    assert [r["code"] for r in rows] == ["group_format", "group_input_changed"]
    async with session_scope() as db:
        assert await db.scalar(select(Message.attention_state).where(Message.text == "改成周六。")) == "unseen"


async def test_format_retry_keeps_existing_qq_read_without_replaying_tool(room, monkeypatch):
    await room.configure(debug=False)
    original = QQBrowse.navigate
    reads = []

    async def observe(self, args):
        reads.append(args["action"])
        return await original(self, args)

    monkeypatch.setattr(QQBrowse, "navigate", observe)
    call = {"index": 0, "id": "view-test", "type": "function",
            "function": {"name": "qq_view", "arguments": '{"action":"latest"}'}}
    script = [({"tool_calls": [call]}, "tool_calls"), "<<<REPLY>>>丢弃这份草稿", '{"reply":"刚看到了。"}']
    room.answer = lambda _: script.pop(0)
    await room.offer(72453, MENTION + "看见了吗？")
    assert reads == ["latest"] and len(room.choices) == 3
    assert "丢弃这份草稿" not in room.choices[-1] and "tools" not in room.payloads[-1]
    assert [m["tool_call_id"] for m in room.payloads[-1]["messages"] if m["role"] == "tool"] == ["view-test"]
    assert room.peer.attempts == [(GROUP, "刚看到了。")]


def _confirmed(prompt):
    match = re.search(r"本群最近\s*5\s*分钟已确认发言\s*(\d+)\s*轮[，,]\s*共\s*(\d+)\s*条", prompt)
    assert match, "本轮选择前没有看到已确认的发言轮数和气泡数"
    return tuple(map(int, match.groups()))


async def _other_member(room, mid, text):
    response = await _post(room.env, _event_body(
        message_id=mid, message_type="group", sub_type="normal", user_id=OTHER_SENDER,
        sender={"nickname": "小林"}, group_id=int(GROUP), message=text, raw_message=text,
    ))
    assert response.status_code == 200 and response.json()["accepted"], response.text
    return response.json()


@pytest.mark.parametrize("blocked", [False, True])
async def test_focused_group_rechecks_earlier_sender_even_when_tail_is_allowed(room, blocked):
    """已在旁听的群无需再选通知。第二个发送者仍获准，不应使前一个被拉黑的人进入模型。"""
    await room.configure(debug=False)
    await room.choose(70800, MENTION + "一起来听听风扇的声音。", PASS)
    earlier, latest = "我贴了一颗蓝色星星。", "扇叶声音变小了。"
    before = len(room.choices)
    first = await _other_member(room, 70801, earlier)
    second = await room.offer(70802, latest)
    assert first["decision"] == second["decision"] == "deferred_attention"
    assert len(room.choices) == before
    denied = str(OTHER_SENDER) if blocked else "100200302"
    assert denied != QQ_USER
    changed = await _put(room.env, "access", {"set": {
        "LING_ACCESS_MODE": "blacklist", "LING_ACCESS_LIST": [denied],
    }})
    assert changed.status_code == 202 and changed.json()["state"] == "active", changed.text
    async with session_scope() as db:
        a, b = (await db.scalars(select(Message).where(
            Message.role == "user", Message.text.in_((earlier, latest)),
        ).order_by(Message.sequence))).all()
        assert a.window_id == b.window_id and a.sender_subject_id != b.sender_subject_id
        assert a.attention_state == b.attention_state == "unseen"
        assert a.seen_at is b.seen_at is None
        cursor = await db.get(AttentionCursorRow, a.window_id)
        assert cursor and cursor.focus_context and not cursor.wait_context
        cursor.next_due_at = utcnow()
        earlier_id, latest_id = a.id, b.id
    await worker.handle_attention_tick({})
    viewed = room.choices[before:]
    assert any(latest in p for p in viewed)
    assert any(earlier in p for p in viewed) is not blocked
    async with session_scope() as db:
        a, b = await db.get(Message, earlier_id), await db.get(Message, latest_id)
        assert b.attention_state == "seen" and b.seen_at
        assert (a.attention_state == "seen") is not blocked
        assert (a.seen_at is not None) is not blocked
    assert not room.peer.attempts


@pytest.mark.parametrize("hidden", [False, True])
async def test_quote_target_loses_visibility_while_the_current_speaker_remains_allowed(room, hidden):
    """第二轮已将历史引用交给模型，模型返回前遗忘原件。当前提问仍有效。"""
    await room.configure(debug=True)
    earlier = "我那只风扇贴了灰色标签。"
    assert (await _other_member(room, 70811, earlier))["decision"] == "silence"
    room.started.clear()
    room.release.clear()
    question, answer = "说的是哪个风扇呀？", "这只，灰色标签的。"
    pending = asyncio.create_task(room.offer(70812, question))
    try:
        await asyncio.wait_for(room.started.wait(), timeout=20)
        prompt = room.choices[-1]
        assert question in prompt and earlier in prompt and "<<<QUOTE>>>70811<<<QUOTE/>>>" in prompt
        room.answer = "<<<QUOTE>>>70811<<<QUOTE/>>>" + _reply(answer)
        async with session_scope() as db:
            original, current = (await db.scalars(select(Message).where(
                Message.role == "user", Message.text.in_((earlier, question)),
            ).order_by(Message.sequence))).all()
            assert original.sender_subject_id != current.sender_subject_id
            assert original.memory_hidden_at is current.memory_hidden_at is None
            if hidden:
                original.memory_hidden_at = utcnow()
    finally:
        room.release.set()
        result = await pending
    assert result["delivered"] is not hidden, result
    assert room.peer.quotes == ([] if hidden else ["70811"])
    # OneBot 在引用段后加一个独立的空格文本段，模拟对端按协议拼接所有文本段。
    assert room.peer.attempts == ([] if hidden else [(GROUP, " " + answer)])


@pytest.mark.parametrize("quoted", ["70821", "70822"])
async def test_worker_attributes_the_reply_to_the_member_it_actually_quoted(room, quoted):
    """两位发言人和顺序固定，只改当轮模型选择的引用。平台回执、投递归属和已回复状态须一致。"""
    await room.configure(debug=False)
    await room.choose(70820, MENTION + "来听听这两只风扇。", PASS)
    earlier, latest = "第一只风扇有点响。", "第二只风扇有点响。"
    first = await _other_member(room, 70821, earlier)
    second = await room.offer(70822, latest)
    assert first["decision"] == second["decision"] == "deferred_attention"
    async with session_scope() as db:
        a, b = (await db.scalars(select(Message).where(
            Message.role == "user", Message.text.in_((earlier, latest)),
        ).order_by(Message.sequence))).all()
        assert a.text == earlier and b.text == latest and a.sender_subject_id != b.sender_subject_id
        assert a.attention_state == b.attention_state == "unseen"
        cursor = await db.get(AttentionCursorRow, a.window_id)
        assert cursor and cursor.focus_context and not cursor.wait_context
        cursor.next_due_at = utcnow()
        source, other = (a.id, b.id) if quoted == "70821" else (b.id, a.id)

    answer = "这只可以试着调一下转速。"

    def choose_quote(prompt):
        assert earlier in prompt and latest in prompt
        assert all(f"<<<QUOTE>>>{mid}<<<QUOTE/>>>" in prompt for mid in ("70821", "70822"))
        return f"<<<QUOTE>>>{quoted}<<<QUOTE/>>>" + _reply(answer)

    room.answer = choose_quote
    await worker.handle_attention_tick({})
    assert room.peer.quotes == [quoted]
    assert room.peer.attempts == [(GROUP, " " + answer)]
    async with session_scope() as db:
        target, neighbor = await db.get(Message, source), await db.get(Message, other)
        assert target.attention_state == neighbor.attention_state == "seen"
        assert (target.handled_as, neighbor.handled_as) == ("replied", "ignored")
        operation = (await db.scalars(select(Operation).join(
            DeliveryReceiptRow, DeliveryReceiptRow.operation_id == Operation.id,
        ).where(DeliveryReceiptRow.state == "delivered", DeliveryReceiptRow.platform_message_id == "9001"))).one()
        assert operation.subject_id == target.sender_subject_id
        assert operation.payload["attention_source_id"] == target.id


@pytest.mark.parametrize("intention", [None, LISTEN, JOIN])
async def test_same_public_history_and_different_private_choices(room, intention):
    """公开台词、群和发言人完全相同，只有上次独立留的打算可改变此次选择。"""
    await room.configure(debug=True)
    first, _ = await room.choose(70101, "我们还在调散热。", _note(intention))
    assert first["delivered"] and room.peer.attempts == [(GROUP, PUBLIC)]
    reply = "你们装的是哪款风扇呀？"
    result, prompt = await room.choose(70102, "有声音了。", lambda p: _reply(reply) if JOIN in p else PASS)
    assert [note for note in (LISTEN, JOIN) if note in prompt] == ([intention] if intention else [])
    assert "不要输出沉默或延后标记" not in prompt
    assert _confirmed(prompt) == (1, 1)
    assert result["delivered"] is (intention == JOIN), result
    if intention != JOIN:
        assert result["decision"] == "silence", result
    expected = [(GROUP, PUBLIC)] + ([(GROUP, reply)] if intention == JOIN else [])
    assert room.peer.attempts == expected
    assert not any(LISTEN in p or JOIN in p for p in room.outside)


async def test_change_mind_only_here_then_release_and_keep_talking(room):
    await room.configure(debug=True)
    await room.choose(70201, "他们刚开始聊转速。", _note(LISTEN))
    _, elsewhere = await room.choose(70202, "这里也聊转速。", PASS, group="88889")
    assert LISTEN not in elsewhere and _confirmed(elsewhere) == (0, 0)
    _, here = await room.choose(70203, "差不多说完啦。", PASS + "<<<WINDOW_NOTE>>>" + JOIN + "<<<WINDOW_NOTE/>>>")
    assert LISTEN in here and JOIN not in here
    assert room.peer.attempts == [(GROUP, PUBLIC)]
    answer = "我试过换风扇。"
    _, changed = await room.choose(70204, "你的散热是怎么改的？", "<<<CLEAR_NOTE/>>>" + _reply(answer))
    assert JOIN in changed and LISTEN not in changed
    followup = "当时换了两个。"
    _, cleared = await room.choose(70205, "一共换了几个？", _reply(followup))
    assert LISTEN not in cleared and JOIN not in cleared
    assert _confirmed(cleared) == (2, 2)
    assert room.peer.attempts == [(GROUP, item) for item in (PUBLIC, answer, followup)]
    traces = await room.env.client.get("/v1/logs/inbound")
    assert traces.is_success and traces.json()["items"]
    assert all(note not in traces.text for note in (LISTEN, JOIN))


async def test_original_appended_after_compilation_cannot_copy_note_into_snapshot(room, monkeypatch):
    """追加原件使消息和编译标注数量不等，按实际消息重建的排查快照也不能保留打算。"""
    await room.configure(debug=True)
    await room.choose(70211, "散热改完了。", _note(LISTEN))
    marker = "原图补充说明：风扇标签为灰色"
    monkeypatch.setattr(QQBrowse, "take_originals", lambda self: [ChatMessageIn(role="user", content=marker)])
    question = "这个型号你见过吗？"
    response, prompt = await room.choose(70212, question, _reply("见过一次。"))
    assert response["delivered"] and marker in prompt and LISTEN in prompt
    async with session_scope() as db:
        snapshot = (await db.scalars(select(PromptSnapshot).where(
            PromptSnapshot.turn_id == response["turn_id"],
        ))).one()
        assert not snapshot.truncated and snapshot.payload
        entries = snapshot.payload["messages"]
        assert any(m["content"] == marker and m["lane"] == "other" for m in entries)
        assert any(question in m["content"] for m in entries)
        assert LISTEN not in json.dumps(snapshot.payload, ensure_ascii=False)


@pytest.mark.parametrize("first_poll", [True, False])
async def test_onebot_intention_crosses_worker_and_live_ingress(room, first_poll):
    """两个方向都过真实入口，不能靠直入和后台各自留一份状态通过。"""
    await room.configure(debug=False)
    first = "换风扇还得等等。" if first_poll else MENTION + "换风扇还得等等。"
    await room.choose(70301, first, _note(LISTEN), poll=first_poll)
    assert room.peer.attempts == [(GROUP, PUBLIC)]
    async with session_scope() as db:
        window = (await db.scalars(select(Window).where(Window.channel == "onebot"))).one()
        assert window.trusted_instance_key == ("onebot", "default")
        assert window.platform_account_ref == "10001"
        instance = await db.get(ConnectorInstance, window.trusted_instance_key)
        assert instance is not None and instance.enabled and instance.deleted_at is None
    if not first_poll:
        # 推进到下一次合法查看机会，不改消息状态、聚焦、角色打算或任何认领。
        async with session_scope() as db:
            phone = await db.get(PhoneStateRow, room.env.settings.actor_id)
            if phone:
                phone.next_look_at = utcnow() - timedelta(seconds=1)
    second = (MENTION if first_poll else "") + "你也试过风冷吗？"
    answer = "试过一次，风道还挺难调。"
    _, prompt = await room.choose(70302, second, _reply(answer), poll=not first_poll)
    assert LISTEN in prompt and _confirmed(prompt) == (1, 1)
    assert all(LISTEN not in prompt for prompt in room.outside)
    assert (await room.offer(70302, second))["duplicate"]
    await worker.handle_attention_tick({})
    assert room.peer.attempts == [(GROUP, PUBLIC), (GROUP, answer)]
    async with session_scope() as db:
        receipts = list(await db.scalars(select(DeliveryReceiptRow.platform_message_id).where(
            DeliveryReceiptRow.state == "delivered",
        )))
        assert sorted(receipts) == ["9001", "9002"]


@pytest.mark.parametrize("poll", [False, True])
async def test_window_starts_at_first_receipt_even_with_a_late_last_bubble(room, monkeypatch, poll):
    await room.configure(debug=not poll)
    start = utcnow()
    last = start + timedelta(seconds=15)
    monkeypatch.setattr(group_budget, "utcnow", lambda: last if len(room.peer.attempts) > 1 else start)
    await room.choose(70415, "现在散热如何？", _reply("正常了。<<<SPLIT/>>>风扇换成了灰色的。"), poll=poll)
    assert len(room.peer.attempts) == 2
    async with session_scope() as db:
        reply = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
        marker = (await db.scalars(select(IdempotencyKey).where(
            IdempotencyKey.scope == "group_turn_reservation",
        ))).one()
        assert marker.created_at == start
        reply.delivery_confirmed_at = last
        await db.flush()
        monkeypatch.setattr(group_budget, "utcnow", lambda: start + timedelta(seconds=59))
        counts = await group_budget.participation_counts(db, reply.window_id, minutes=1)
        assert (counts.occupied, counts.parts) == (1, 2)
        monkeypatch.setattr(group_budget, "utcnow", lambda: start + timedelta(seconds=65))
        assert (await group_budget.participation_counts(db, reply.window_id, minutes=1)).occupied == 0
        assert (await group_budget.participation_counts(db, reply.window_id, minutes=2)).occupied == 1


@pytest.mark.parametrize(("reject", "confirmed"), [(None, (1, 2)), (1, (0, 0)), (2, (1, 1))])
async def test_one_public_turn_counts_its_confirmed_parts_only(room, reject, confirmed):
    await room.configure(debug=True)
    room.peer.reject = reject
    outcome, _ = await room.choose(70401, "现在散热如何？", _reply("正常了。<<<SPLIT/>>>风扇换成了灰色的。"))
    assert outcome["parts_total"] == 2 and outcome["parts_sent"] == confirmed[1], outcome
    assert len(room.peer.attempts) == (reject or 2)
    _, prompt = await room.choose(70402, "又来了条新消息。", PASS)
    assert _confirmed(prompt) == confirmed
    if reject:
        assert "风扇换成了灰色的" not in prompt
    if reject == 1:
        assert "正常了。" not in prompt


@pytest.mark.parametrize("listening", [True, False])
async def test_listen_or_leave_can_change_the_next_opportunity_without_sending(room, listening):
    from ling.kernel.phone_attention import situation

    await room.configure(debug=False)
    first, _ = await room.choose(70501, MENTION + "你可以先听听。", PASS if listening else "<<<LEAVE/>>>")
    assert first["decision"] == "silence" and not first["delivered"]
    async with session_scope() as db:
        wid = await db.scalar(select(Message.window_id).where(Message.turn_id == first["turn_id"]))
        assert wid
        cursor = await db.get(AttentionCursorRow, wid)
        now = utcnow()
        focused = bool(cursor and cursor.focus_context and not cursor.wait_context)
        assert focused is listening
        # 同一次查看中，只有仍在旁听的窗口才能继续。
        phone = await db.get(PhoneStateRow, room.env.settings.actor_id)
        assert phone is not None
        turn = (await situation(db, room.env.settings.actor_id, now)).turn
        assert (cursor.focus_context if listening else cursor.wait_context) == turn.key
        phone.next_look_at = now + timedelta(hours=1)
        if cursor:
            cursor.next_due_at = now
    text = "接下来我们测水温。"
    room.answer = PASS
    previous = len(room.choices)
    await room.offer(70502, text)
    await worker.handle_attention_tick({})
    assert any(text in prompt for prompt in room.choices[previous:]) is listening
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.text == text))).one()
        assert row.attention_state == ("seen" if listening else "unseen")
    assert not room.peer.attempts


async def test_mention_reopens_browsing_but_respects_new_group_leave(room):
    from ling.domains.phone.opportunity import reserve
    from ling.kernel.attention_tickets_runtime import process_due_tickets
    from ling.kernel.phone_attention import situation

    await room.configure(debug=False)
    actor = room.env.settings.actor_id
    room.env.app.state.attention_tickets_active = True
    async with session_scope() as db:
        now = utcnow()
        initial = (await situation(db, actor, now)).turn
        claim = await reserve(db, actor, initial, now=now, hold=timedelta(minutes=1), direct=False)
        assert claim and await claim.release(db, now, status="leave")

    room.answer = "<<<LEAVE/>>>"
    notice = await room.offer(70511, MENTION + "还在吗？")
    assert notice["decision"] == "deferred_attention"
    assert await process_due_tickets(room.env.app) == ["done"]
    assert len(room.choices) == 1 and "还在吗" in room.choices[0]
    async with session_scope() as db:
        turn = (await situation(db, actor, utcnow())).turn
        assert not turn.closed and turn.key != initial.key
        message = await db.get_one(Message, notice["message_id"])
        cursor = await db.get_one(AttentionCursorRow, message.window_id)
        assert cursor.wait_context == turn.key and cursor.focus_context is None
    await room.offer(70512, "接着聊水温。")
    await worker.handle_attention_tick({})
    assert len(room.choices) == 1 and not room.peer.attempts


@pytest.mark.parametrize("poll", [False, True])
@pytest.mark.parametrize("change,final", [("改成周六集合", "那周六见。"), ("一只路过的猫", "那周五见。"), ("不用来了", "")])
async def test_late_message_gets_one_fresh_group_choice(room, poll, change, final):
    await room.configure(debug=False)
    room.release.clear()
    old = "那周五见。"
    room.answer = lambda prompt: (_reply(final) if final else PASS) if change in prompt else _reply(old)
    if poll:
        await room.offer(70641, "周五集合？")
        pending = asyncio.create_task(worker.handle_attention_tick({}))
    else:
        pending = asyncio.create_task(room.offer(70641, MENTION + "周五集合？"))
    try:
        await asyncio.wait_for(room.started.wait(), 15)
        later = await asyncio.wait_for(room.offer(70642, change), 8)
        assert later["decision"] == "deferred_attention", later
        assert not room.peer.attempts
    finally:
        room.release.set()
        await pending
    assert len(room.choices) == 2
    assert change not in room.choices[0] and change in room.choices[1]
    assert old not in room.choices[1]
    assert room.peer.attempts == ([(GROUP, final)] if final else [])
    async with session_scope() as db:
        late = (await db.scalars(select(Message).where(Message.text == change))).one()
        assert late.attention_state == "unseen"


@pytest.mark.parametrize("poll", [False, True])
async def test_input_changed_at_first_send_does_not_leave_a_resumable_draft(room, poll, monkeypatch):
    from ling.capabilities.delivery import DeliveryService

    original = DeliveryService.deliver
    intercepted = False

    async def change_before_send(self, *args, **kwargs):
        nonlocal intercepted
        if not intercepted:
            intercepted = True
            update = await asyncio.wait_for(room.offer(70644, "刚改了，周六集合。"), 8)
            assert update["decision"] == "deferred_attention", update
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(DeliveryService, "deliver", change_before_send)
    await room.configure(debug=False)
    await room.choose(70643, ("" if poll else MENTION) + "周五集合？", _reply("周五见。"), poll=poll)
    assert intercepted and len(room.choices) == 1 and not room.peer.attempts
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id).where(Message.pending_group_delivery.is_not(None)))
        assert not await db.scalar(select(IdempotencyKey.id).where(IdempotencyKey.scope == "group_turn_reservation"))
        assert await db.scalar(select(Message.attention_state).where(Message.text == "刚改了，周六集合。")) == "unseen"


@pytest.mark.parametrize("poll", [False, True])
async def test_correction_between_registration_and_first_screen_is_visible(room, monkeypatch, poll):
    await room.configure(debug=False)
    original = QQBrowse.initial
    change = "集合改到周六了。"

    async def arrive_before_view(browse, *args, **kwargs):
        later = await asyncio.wait_for(room.offer(70651, change), 8)
        assert later["decision"] == "deferred_attention"
        return await original(browse, *args, **kwargs)

    monkeypatch.setattr(QQBrowse, "initial", arrive_before_view)
    await room.choose(
        70650, ("" if poll else MENTION) + "周五集合吗？",
        lambda prompt: _reply("周六见。") if change in prompt else _reply("周五见。"), poll=poll,
    )
    assert change in room.choices[-1]
    assert room.peer.attempts == [(GROUP, "周六见。")]


async def test_recheck_stops_if_group_keeps_changing(room, monkeypatch):
    model = room.model

    async def changing_model(request):
        if "本群又有新消息" in request.content.decode():
            await room.offer(70648, "最后确定周日。")
        return await model(request)

    factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(changing_model))
    monkeypatch.setattr(openai_compatible.httpx, "AsyncClient", factory)
    await room.configure(debug=False)
    room.release.clear()
    room.answer = _reply("周五见。")
    pending = asyncio.create_task(room.offer(70646, MENTION + "周五集合？"))
    try:
        await asyncio.wait_for(room.started.wait(), 15)
        await room.offer(70647, "改成周六。")
    finally:
        room.release.set()
        await pending
    assert len(room.choices) == 2 and not room.peer.attempts
    async with session_scope() as db:
        assert await db.scalar(select(Message.attention_state).where(Message.text == "最后确定周日。")) == "unseen"


async def test_worker_cannot_take_the_same_message_during_direct_generation(room):
    """让模型停在第一份真实请求处，给另一条入口一次竞争同一来源的机会。"""
    await room.configure(debug=True)
    room.release.clear()
    answer = "我觉得风道可以再试试。"
    room.answer = _reply(answer)
    text = "要不要试试别的风道？"
    live = asyncio.create_task(room.offer(70601, text))
    try:
        await asyncio.wait_for(room.started.wait(), timeout=20)
        await asyncio.wait_for(worker.handle_attention_tick({}), timeout=10)
    finally:
        room.release.set()
        result = await live
    assert result["delivered"], result
    assert room.peer.attempts == [(GROUP, answer)]
    assert len([p for p in room.choices if text in p]) == 1


async def test_text_only_choice_reads_own_note_but_public_expression_cannot(room, monkeypatch):
    """无原生工具的适配器走独立选话。选话能使用本群打算，起草阶段不借到它。"""
    env = room.env
    choices = []
    expressions = []
    answer = "我也试过风冷。"

    class TextOnly:
        supports_native_tools = False

        async def stream(self, request):
            prompt = "\n".join(str(m.content) for m in request.messages)
            if request.profile == "dialogue.group":
                choices.append(prompt)
                if "那水冷呢" in prompt:
                    data = {"respond": False, "action": "speak"}
                elif len(choices) == 1:
                    data = {"respond": False, "action": "listen", "reason": "先听听",
                            "intention": {"operation": "replace", "scope": "topic", "note": JOIN}}
                elif JOIN in prompt:
                    data = {"respond": True, "action": "speak", "reason": "想参与",
                            "intention": {"operation": "clear"}}
                else:
                    data = {"respond": False, "action": "leave", "reason": "去看书"}
                output = json.dumps(data, ensure_ascii=False)
            elif request.profile == "dialogue.fast":
                expressions.append(prompt)
                output = answer
            else:
                output = "null"
            yield ModelChunk(delta=output)
            yield ModelChunk(done=True, finish_reason="stop")

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return TextOnly()

    monkeypatch.setattr(env.app.state, "router", ModelRouter(Registry(lambda _: None)))
    await _publish(env, await _draft(env, {
        "profiles": [
            {"profile": "dialogue.fast", "provider_id": "fixture", "model_id": "fixture-chat"},
            {"profile": "dialogue.group", "provider_id": "fixture", "model_id": "fixture-chat"},
            {"profile": "reflection", "enabled": False},
        ],
        "dialogue": {"group_reply_delivery_enabled": True, "group_attention_deferred": False,
                     "group_mention_requires_reply": False,
                     "direct_inbound_debug": False, "rest_may_skip": False},
    }))
    config = (await env.client.get("/v1/settings/config")).json()
    reflection = next(p for p in config["profile_resolutions"] if p["profile"] == "reflection")
    assert not reflection["enabled"]
    first = await room.offer(70701, "我打算装一台小主机。")
    assert first["decision"] == "silence" and not room.peer.attempts and not expressions
    assert choices and "小主机" in choices[0] and JOIN not in choices[0]
    second = await room.offer(70702, "散热也有点难选。")
    assert JOIN in choices[-1] and "散热也有点难选" in choices[-1]
    assert second["delivered"] and expressions and all(JOIN not in p for p in expressions)
    last = await room.offer(70703, "我再想想。")
    assert last["decision"] == "silence" and JOIN not in choices[-1] and "我再想想" in choices[-1]
    # 被点名时规则原本倾向回应。动作矛盾不能回退到这条规则，也不能算作她选择旁听。
    previous = len(expressions)
    conflict = await room.offer(70704, MENTION + "那水冷呢？")
    assert "那水冷呢" in choices[-1] and not conflict["accepted"]
    assert conflict["handled_as"] == "failed" and not conflict["delivered"]
    assert conflict["decision"] != "silence" and len(expressions) == previous
    assert room.peer.attempts == [(GROUP, answer)]

@pytest.mark.parametrize(("choice", "expected"), [
    ('{"reply":"听起来挺有意思。"}', "听起来挺有意思。"),
    ('{"action":"listen"}', None),
])
async def test_group_reselection_uses_explicit_choice_after_unmarked_draft(room, choice, expected, caplog):
    caplog.set_level("INFO")
    await room.configure(debug=True)
    room.answer = lambda _: "我还没有决定" if len(room.choices) == 1 else choice
    outcome = await room.offer(72441, "新来的风扇有点响。")
    assert len(room.choices) == 2 and "我还没有决定" not in room.choices[1]
    assert "新来的风扇" in room.choices[1] and "工具" in room.choices[1]
    assert "tools" not in room.payloads[1]
    assert room.peer.attempts == ([(GROUP, expected)] if expected else [])
    assert outcome["delivered"] == bool(expected)
    decisions = [r.diagnostic for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "group_decision"]
    assert [r["code"] for r in decisions] == ["group_missing_label", "group_speak" if expected else "group_listen"]
    assert decisions[-1]["stage"] == "retry"

@pytest.mark.parametrize(("on_retry", "expected"), [(False, "tool_stream_invalid"), (True, "group_tool_retry")])
async def test_rejected_group_tool_never_becomes_a_reply(room, on_retry, expected, caplog):
    caplog.set_level("INFO")
    await room.configure(debug=True)
    call = {"index": 0, "id": "test-call", "type": "function", "function": {"name": "qq_view", "arguments": "{}"}}
    proposal = ({"tool_calls": [call], "content": _reply("不能发送")}, "tool_calls" if on_retry else "stop")
    room.answer = lambda _: "草稿" if on_retry and len(room.choices) == 1 else proposal
    result = await room.offer(72442, "看见了吗？")
    assert len(room.choices) == (2 if on_retry else 1)
    assert not result["delivered"] and not room.peer.attempts
    inbound = [r.diagnostic for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "inbound"]
    assert inbound[-1]["code"] == expected and inbound[-1]["executed"] is False


@pytest.mark.parametrize(("finish", "body", "reason"), [
    ("length", "", "group_truncated"),
    ("stop", "", "group_format"),
    ("max_tokens", '{"reply":"表面完整"}', "group_truncated"),
    ("max_output_tokens", '{"reply":"表面完整"}', "group_truncated"),
    ("content_filter", '{"reply":"表面完整"}', "group_truncated"),
])
async def test_reselection_finish_reason_controls_delivery(room, finish, body, reason, caplog):
    caplog.set_level("INFO")
    await room.configure(debug=True)
    room.answer = lambda _: "草稿" if len(room.choices) == 1 else ({"content": body}, finish)
    result = await room.offer(72443, "今天怎么样？")
    assert len(room.choices) == 2 and not result["delivered"] and not room.peer.attempts
    inbound = [r.diagnostic for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "inbound"]
    assert inbound[-1]["code"] == reason and inbound[-1]["executed"] is False


async def test_real_offer_reaches_the_channel_without_semantic_cleanup(room):
    await room.configure(debug=False)
    offer = "我去拿伞。要不要我去接你？"
    await room.choose(72363, MENTION + "外面雨好大。", _reply(offer))
    assert "".join(text for _, text in room.peer.attempts) == offer


async def test_group_can_listen_or_use_shared_expression_without_copying_examples(room):
    from tests.integration.test_persona_profiles import _activate, _save
    from tests.integration.test_persona_profiles import _draft as persona_draft
    from tests.integration.test_persona_profiles import _publish as publish_persona

    await room.configure(debug=False)
    client = room.env.client
    base = await client.post("/v1/personas", json={"display_name": "小岚", "system_prompt": "来自山城。"})
    path, draft = await persona_draft(client, persona_id=base.json()["persona_id"])
    style = "说话时带一点山城方言。"
    draft = await _save(client, path, draft, [
        {"id": "style", "section": "expression", "text": style, "purposes": ["dialogue"]},
        {"id": "private", "section": "expression", "text": "私藏海蓝信封", "audience": "private"},
        {"id": "example", "kind": "example", "text": "模仿用的示例台词"},
        {"id": "other", "text": "只在生活里出现", "purposes": ["agenda"]},
    ])
    await _activate(client, await publish_persona(client, path, draft))
    silent, first = await room.choose(292010, MENTION + "还在吗？", PASS)
    assert not silent["delivered"] and not room.peer.attempts
    message = "通勤耗时 < 等待时间就可以去。"
    result, second = await room.choose(292011, MENTION + "有时间吗？", _reply(message))
    for prompt in (first, second):
        assert style in prompt and "来自山城" in prompt
        assert all(word not in prompt for word in ("私藏海蓝信封", "模仿用的示例台词", "只在生活里出现"))
    assert result["delivered"] and room.peer.attempts == [(GROUP, message)]
