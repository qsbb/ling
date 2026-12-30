"""从模型请求到 Web、OneBot 入口与持久化。行为选择和语言生成独立取证。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from ling.domains.conversation.recall import RECALL_WINDOW_SECONDS
from ling.infra.db import session_scope
from ling.infra.models import DeliveryReceiptRow, Message, Operation, Window
from ling.kernel import self_recall
from ling.kernel.autonomy import CHOICE_PROMPT, PRIVATE_PROFILE
from ling.kernel.context import SELF_RECALLED_NOTE
from ling.kernel.self_recall import execute_recall, offer_recall
from ling.models.fake import FakeProvider
from ling.models.router import ModelRouter
from ling.ports.model import ModelChunk, ModelChunkKind, ModelError, ModelErrorKind, ToolCall
from tests.integration.conftest import read_sse
from tests.integration.test_message_recall import _bind, _FakeOneBot, _install, _message_body, _post
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web
BEHAVIOR = self_recall.RECALL_PROMPT.splitlines()[0]
QUESTION = "你记得上次那片树叶是什么颜色吗？"
CONTINUE = '{"action":"continue"}'
RECALL = '{"action":"recall","code":"{code}","target":"r1"}'


def _content(messages, role=None):
    return "\n".join(m.content for m in messages if role is None or m.role == role)


@dataclass
class Dialogue:
    replies: list[str] = field(default_factory=list)
    choice: str | None = None
    choice_inputs: list[str] = field(default_factory=list)
    decisions: list[tuple[str, str | None]] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    language_inputs: list[str] = field(default_factory=list)
    behavior_inputs: list[dict] = field(default_factory=list)
    behavior_prompts: list[str] = field(default_factory=list)
    routes: list[tuple] = field(default_factory=list)
    before_decision_end: Callable[[], Awaitable[None]] | None = None

    def check_behavior(self):
        # 断言放在模型调用外，避免被行为模型失败时的正常降级吞掉。
        assert self.behavior_inputs
        assert self.routes == [("life.action", False, (), False)] * len(self.behavior_inputs)
        for data in self.behavior_inputs:
            assert data["code"] and data["candidates"]
        for text in self.language_inputs:
            assert BEHAVIOR not in text and "[recall:" not in text
            # The language menu can express replies, never recall a previous one.
            assert not re.search(r"<<动作 [^ >]+ 撤回|撤回 r[0-9]+", text)
            assert all(data["code"] not in text for data in self.behavior_inputs)


@pytest.fixture
def dialogue(monkeypatch):
    original = FakeProvider.stream
    route = ModelRouter.stream
    d = Dialogue()

    def observe(router, config, **kwargs):
        messages = kwargs["messages"]
        if BEHAVIOR in _content(messages, "system"):
            d.routes.append((
                kwargs["profile"], kwargs.get("allow_fallback", True), tuple(kwargs.get("tools") or ()),
                any(m.images or m.videos or m.role == "tool" for m in messages),
            ))
        return route(router, config, **kwargs)

    async def script(provider, request):
        system = _content(request.messages, "system")
        if BEHAVIOR in system:
            d.calls.append("behavior")
            d.behavior_prompts.append(_content(request.messages))
            data = json.loads(_content(request.messages, "user"))
            d.behavior_inputs.append(data)
            text, finish = d.decisions.pop(0)
            if finish == "timeout":
                raise ModelError(ModelErrorKind.timeout, "行为调用模拟超时")
        elif d.choice is not None and request.profile == PRIVATE_PROFILE and CHOICE_PROMPT in system:
            d.calls.append("choice")
            d.choice_inputs.append(_content(request.messages))
            text, finish = d.choice, "stop"
        elif request.profile == "dialogue.fast" and CHOICE_PROMPT not in system:
            d.calls.append("language")
            d.language_inputs.append(_content(request.messages))
            text, finish = d.replies.pop(0), "stop"
        else:
            async for chunk in original(provider, request):
                yield chunk
            return
        if d.behavior_inputs:
            code = d.behavior_inputs[-1]["code"]
            other = "7K4P" if code != "7K4P" else "8K4P"
            text = text.replace("{code}", code).replace("{other}", other)
        for char in text:
            yield ModelChunk(delta=char)
        if BEHAVIOR in system and d.before_decision_end:
            await d.before_decision_end()
        if finish == "mixed_tool":
            yield ModelChunk(
                kind=ModelChunkKind.tool_call, tool_call=ToolCall("call_1", "clock.now", "{}"),
                tool_call_complete=True,
            )
            finish = "stop"
        if finish:
            yield ModelChunk(done=True, finish_reason=finish)

    monkeypatch.setattr(ModelRouter, "stream", observe)
    monkeypatch.setattr(FakeProvider, "stream", script)
    return d


async def _web(env, window_id, key, *, text=QUESTION, expected="turn.completed", **extra):
    response = await env.client.post(
        f"/v1/sessions/{window_id}/turns", json={"client_turn_id": key, "text": text, **extra},
    )
    assert response.status_code == 200, response.text
    events = await read_sse(response)
    assert events[-1][0] == expected, events
    return events


@pytest.mark.parametrize("valid_choice", [True, False], ids=["separate", "fallback"])
async def test_recall_uses_published_behavior_but_not_expression_or_author_notes(
    logged_in, dialogue, valid_choice,
):
    from tests.integration.test_persona_profiles import _activate, _draft, _publish, _save

    client = logged_in.client
    path, draft = await _draft(client, display_name="记录者")
    draft = await _save(client, path, draft, [
        {"id": "action", "section": "action", "text": "决定前重新核对星历。"},
        {"id": "tone", "section": "expression", "text": "用海棠花打比方。"},
        {"id": "hidden", "audience": "owner", "text": "作者私藏的月相表。"},
    ])
    await _activate(client, await _publish(client, path, draft))
    dialogue.choice = '{"respond":true}' if valid_choice else '{"respond":true'
    dialogue.replies.extend(["金黄色。", "浅绿色。"])
    dialogue.decisions.append((CONTINUE, "stop"))
    wid = await new_window(logged_in)
    for key in ("first", "second"):
        events = await _web(logged_in, wid, key)
        assert events[0][1]["decision"] == ("reply" if valid_choice else "pending")
        assert events[0][1]["model_status"] == ("ok" if valid_choice else "error")
        assert events[-1][1]["decision"] == "reply"
    assert dialogue.calls == ["choice", "language", "choice", "behavior", "language"]
    dialogue.check_behavior()
    decision = dialogue.behavior_inputs[-1]["persona"]
    assert "核对星历" in decision
    for prompt in [*dialogue.choice_inputs, *dialogue.behavior_prompts]:
        assert "核对星历" in prompt
        assert "海棠花" not in prompt and "私藏的月相表" not in prompt
    for language in dialogue.language_inputs:
        assert "核对星历" in language and "私藏的月相表" not in language
        # 独立判断失败时，正文也要决定是否开口，仍须排除仅供表达的资料。
        assert ("海棠花" in language) is valid_choice


async def test_stopping_an_activity_leaves_the_previous_message_and_the_new_question_available(logged_in, dialogue):
    d = dialogue
    d.replies.extend(["再排一遍舞？", "好，停下。这支舞叫《蓝玻璃》。"])
    d.decisions.append((CONTINUE, "stop"))
    wid = await new_window(logged_in)
    first = await _web(logged_in, wid, "dance", text="今天还想练吗？")
    mid = first[-1][1]["message"]["message_id"]
    request = "先停，今晚不继续了。咱们说点别的，那支舞叫什么？"
    result = (await _web(logged_in, wid, "stop", text=request))[-1][1]
    assert d.calls == ["language", "behavior", "language"]
    assert "停止一件事" in d.behavior_prompts[0] and "聊天记录" in d.behavior_prompts[0]
    assert d.behavior_inputs[0]["current"] == request
    assert request in d.language_inputs[-1] and "再排一遍舞" in d.language_inputs[-1]
    assert "蓝玻璃" in result["message"]["text"] and not result.get("recall_result")
    d.check_behavior()
    await _untouched(mid)


async def test_autonomous_web_recall_freezes_visible_target_and_replays_receipt(logged_in, dialogue):
    d = dialogue
    d.replies.extend(["金黄色。", "浅绿色。", "我再想想。"])
    d.decisions.extend([
        (CONTINUE, "stop"), (RECALL.replace("r1", "r2"), "end_turn"), (CONTINUE, "stop"),
    ])
    wid = await new_window(logged_in)
    first = (await _web(logged_in, wid, "first"))[-1][1]["message"]["message_id"]
    assert d.calls == ["language"]
    second = (await _web(logged_in, wid, "second"))[-1][1]["message"]["message_id"]
    assert d.calls == ["language", "behavior", "language"]
    assert d.behavior_inputs[0]["candidates"] == {"r1": "金黄色。"}
    assert "本轮没有执行撤回" in d.language_inputs[-1]
    question = "你确定前面说的没错吗？"
    events = await _web(logged_in, wid, "withdraw", text=question)
    assert d.calls == ["language", "behavior", "language", "behavior"]
    assert d.behavior_inputs[1]["current"] == question
    assert d.behavior_inputs[1]["candidates"] == {"r1": "浅绿色。", "r2": "金黄色。"}
    assert d.behavior_inputs[0]["code"] != d.behavior_inputs[1]["code"]
    assert not any(name == "delta" or data.get("caught_up") for name, data in events)
    done = events[-1][1]
    assert done["decision"] == "recall" and done["message"] is None and not done.get("recall_proposals")
    result = done["recall_result"]
    assert result["state"] == "recalled" and result["message_id"] == first
    tid = done["turn_id"]
    async with session_scope() as session:
        assert (await session.get(Message, first)).recalled_at == datetime.fromisoformat(result["recalled_at"])
        assert (await session.get(Message, second)).recalled_at is None
        user = (await session.scalars(select(Message).where(Message.turn_id == tid))).one()
        assert user.role == "user" and user.handled_as == "recall" and user.handled_reason == result["note"]
        assert not await session.scalar(select(Operation.id).where(Operation.kind == "message_recall_proposal"))
    replay = (await _web(logged_in, wid, "withdraw", text=question))[-1][1]
    assert replay["replayed"] and replay["recall_result"] == result
    resumed = await read_sse(await logged_in.client.get(f"/v1/turns/{tid}/resume"))
    assert resumed[-1][0] == "turn.finished" and resumed[-1][1]["recall_result"] == result
    assert len(d.calls) == 4
    await _web(logged_in, wid, "after")
    assert d.calls[4:] == ["behavior", "language"]
    assert d.behavior_inputs[-1]["candidates"] == {"r1": "浅绿色。"}
    assert "金黄色。" + SELF_RECALLED_NOTE in d.language_inputs[-1]
    d.check_behavior()


async def test_reply_to_older_message_is_visible_and_not_the_newest(logged_in, dialogue):
    dialogue.replies.extend(["十点见。", "在南门。"])
    dialogue.decisions.extend([(CONTINUE, "stop"), (RECALL.replace("r1", "r2"), "stop")])
    wid = await new_window(logged_in)
    first = (await _web(logged_in, wid, "time"))[-1][1]["message"]["message_id"]
    second = (await _web(logged_in, wid, "place"))[-1][1]["message"]["message_id"]
    events = await _web(logged_in, wid, "quote", text="这条说错了。", reply_to_message_id=first)
    assert dialogue.behavior_inputs[-1]["candidates"] == {"r1": "在南门。", "r2": "十点见。"}
    assert dialogue.behavior_inputs[-1]["reply_to"] == "r2"
    assert events[-1][1]["recall_result"]["message_id"] == first
    await _untouched(second)


async def test_quoting_the_other_speakers_own_message_does_not_substitute_an_actor_reply(
    logged_in, dialogue,
):
    dialogue.replies.extend(["在南门。", "你说的是自己发的那条吗？"])
    dialogue.decisions.append((CONTINUE, "stop"))
    wid = await new_window(logged_in)
    first = (await _web(logged_in, wid, "place", text="十点见。"))[-1][1]["message"]["message_id"]
    async with session_scope() as session:
        quoted = (await session.scalars(select(Message.id).where(
            Message.window_id == wid, Message.role == "user",
        ))).one()
    events = await _web(logged_in, wid, "quote", text="我说错了，撤回我的那句。", reply_to_message_id=quoted)
    dialogue.check_behavior()
    request = dialogue.behavior_inputs[-1]
    assert request["candidates"] == {"r1": "在南门。"} and request["reply_to"] == "outside_candidates"
    assert "parts" not in request and "part" not in dialogue.behavior_prompts[-1]
    assert events[-1][1]["message"]["text"] == "你说的是自己发的那条吗？"
    await _untouched(first)


async def test_recall_and_language_receive_the_same_excerpt_without_the_omitted_text(logged_in, dialogue, monkeypatch):
    from ling.kernel import context

    monkeypatch.setenv("LING_CONTEXT_BUDGET_SCALE", "1")
    monkeypatch.setattr(context, "HISTORY_TOKEN_BUDGET", 400)
    body = "树叶" * 150 + "不应再出现的中段" + "落叶" * 150 + "更正，是枫叶。"
    dialogue.replies.extend([body, "想起来了。"])
    dialogue.decisions.append((CONTINUE, "stop"))
    wid = await new_window(logged_in)
    await _web(logged_in, wid, "long")
    await _web(logged_in, wid, "short")
    preview = dialogue.behavior_inputs[-1]["candidates"]["r1"]
    assert preview.startswith("树叶") and preview.endswith("更正，是枫叶。") and "中间省略" in preview
    assert preview in dialogue.language_inputs[-1]
    assert "不应再出现的中段" not in dialogue.behavior_prompts[-1] + dialogue.language_inputs[-1]
    assert context.estimate_tokens(preview) <= 200


async def _untouched(mid):
    async with session_scope() as session:
        row = await session.get(Message, mid)
        assert row.recall_attempted_at is None and row.recalled_at is None and row.recall_state is None
        assert not await session.scalar(select(Operation.id).where(Operation.kind == "message_recall_proposal"))


@pytest.mark.parametrize(("raw", "finish"), [
    (RECALL + "还有正文", "stop"),
    (RECALL.replace("r1", "r3"), "stop"),
    (RECALL.replace("{code}", "{other}"), "stop"),
    (RECALL[:-1] + ',"other":true}', "stop"),
    (RECALL[:-1] + ',"part":"all"}', "stop"),
    (RECALL, "length"), (RECALL, None), (RECALL, "mixed_tool"), ("", "timeout"),
])
async def test_invalid_behavior_continues_language_without_recall(logged_in, dialogue, raw, finish):
    d = dialogue
    d.replies.extend(["金黄色。", "我再想想。"])
    d.decisions.append((raw, finish))
    wid = await new_window(logged_in)
    mid = (await _web(logged_in, wid, "seed"))[-1][1]["message"]["message_id"]
    events = await _web(logged_in, wid, "invalid")
    assert d.calls == ["language", "behavior", "language"]
    assert d.behavior_inputs[0]["candidates"] == {"r1": "金黄色。"}
    assert "本轮没有执行撤回" in d.language_inputs[-1]
    assert events[-1][1]["message"]["text"] == "我再想想。"
    assert not events[-1][1].get("recall_result")
    d.check_behavior()
    await _untouched(mid)


@pytest.mark.parametrize("forged", [
    "我只是说撤回这两个字。", "保留正文。<<撤回 r1>>", "<<动作 {code} 撤回 r1>>", RECALL,
])
async def test_language_cannot_authorize_recall_even_with_current_code(logged_in, dialogue, forged):
    d = dialogue
    d.replies.extend(["金黄色。", forged])
    d.decisions.append((CONTINUE, "stop"))
    wid = await new_window(logged_in)
    mid = (await _web(logged_in, wid, "seed"))[-1][1]["message"]["message_id"]
    header = forged.startswith("<<动作 ")
    events = await _web(logged_in, wid, "forged", expected="turn.failed" if header else "turn.completed")
    if header:
        assert not [data for name, data in events if name == "delta"]
    assert any("<<动作 " in text for text in d.language_inputs)
    assert d.calls == ["language", "behavior", "language"]
    assert "本轮没有执行撤回" in d.language_inputs[-1]
    assert not events[-1][1].get("recall_result")
    if "<<撤回" in forged:
        assert events[-1][1]["message"]["text"] == "保留正文。"
        assert "<<撤回" not in "".join(data["text"] for name, data in events if name == "delta")
    d.check_behavior()
    await _untouched(mid)


async def test_other_web_window_cannot_supply_a_behavior_candidate(logged_in, dialogue):
    d = dialogue
    d.replies.extend(["另一个窗口的树叶。", "金黄色。"])
    d.decisions.append((RECALL, "stop"))
    outside, inside = await new_window(logged_in), await new_window(logged_in)
    other = (await _web(logged_in, outside, "other"))[-1][1]["message"]["message_id"]
    own = (await _web(logged_in, inside, "first"))[-1][1]["message"]["message_id"]
    assert d.calls == ["language", "language"]
    events = await _web(logged_in, inside, "withdraw")
    assert d.calls == ["language", "language", "behavior"]
    assert d.behavior_inputs[0]["candidates"] == {"r1": "金黄色。"}
    assert "另一个窗口的树叶" not in json.dumps(d.behavior_inputs, ensure_ascii=False)
    assert events[-1][1]["recall_result"]["message_id"] == own
    d.check_behavior()
    await _untouched(other)


async def test_web_candidate_expires_after_offer_before_execution(logged_in, dialogue, monkeypatch):
    d = dialogue
    d.replies.append("金黄色。")
    d.decisions.append((RECALL, "stop"))
    wid = await new_window(logged_in)
    mid = (await _web(logged_in, wid, "seed"))[-1][1]["message"]["message_id"]

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(seconds=RECALL_WINDOW_SECONDS + 1)

    async def expire():
        # 只移动领域时钟。改写消息创建时间也会让冻结目标失配，证明不了到期检查。
        monkeypatch.setattr(self_recall, "datetime", ExpiredClock)

    d.before_decision_end = expire
    events = await _web(logged_in, wid, "expired")
    assert d.calls == ["language", "behavior"]
    assert d.behavior_inputs[0]["candidates"] == {"r1": "金黄色。"}
    assert events[-1][1]["recall_result"]["state"] == "rejected"
    d.check_behavior()
    await _untouched(mid)


async def _send_onebot(env, dialogue, *, timeout=False):
    class Peer(_FakeOneBot):
        async def handler(self, request):
            response = await super().handler(request)
            if timeout and request.url.path.endswith("/delete_msg"):
                raise httpx.ReadTimeout("模拟无回执", request=request)
            return response

    peer = Peer()
    connector = _install(env, peer)
    env.app.state.connector_runtime._publish("onebot", "default", {"onebot_connector": connector})
    await _bind(env)
    dialogue.replies.append("金黄色。")
    sent = await _post(env, _message_body(message_id=1001, text=QUESTION))
    assert sent.json()["delivered"]
    async with session_scope() as session:
        message = (await session.scalars(select(Message).where(Message.role == "actor"))).one()
    peer.sent.clear()
    return peer, connector, message


@pytest.mark.parametrize("timeout", [False, True])
async def test_onebot_decision_is_not_an_empty_failed_reply(logged_in, dialogue, timeout):
    peer, _, message = await _send_onebot(logged_in, dialogue, timeout=timeout)
    dialogue.decisions.append((RECALL, "stop"))
    body = _message_body(message_id=1002, text="你确定吗？")
    response = (await _post(logged_in, body)).json()
    assert dialogue.calls == ["language", "behavior"]
    assert dialogue.behavior_inputs[0]["candidates"] == {"r1": "金黄色。"}
    assert response["decision"] == "recall" and response["handled_as"] == "recall"
    assert not response["delivered"] and "正文" not in response["reason"]
    await _post(logged_in, body)
    assert len(peer.sent) == 1 and peer.sent[0]["action"] == "delete_msg"
    assert str(peer.sent[0]["body"]["message_id"]) == "9001"
    async with session_scope() as session:
        row = await session.get(Message, message.id)
        assert row.recall_state == ("uncertain" if timeout else "recalled")
        assert (row.recalled_at is None) is timeout
    assert dialogue.calls == ["language", "behavior"]
    dialogue.replies.append("让我再看一眼。")
    await _post(logged_in, _message_body(message_id=1003, text=QUESTION))
    assert dialogue.calls == ["language", "behavior", "language"]
    assert ("结果还没有确认" if timeout else SELF_RECALLED_NOTE) in dialogue.language_inputs[-1]
    dialogue.check_behavior()


async def test_onebot_frozen_target_and_concurrent_claim(logged_in, dialogue):
    peer, connector, message = await _send_onebot(logged_in, dialogue)

    async def offer():
        async with session_scope() as session:
            window = await session.get(Window, message.window_id)
            return await offer_recall(
                session, window=window, actor_id=window.actor_id, ids=[message.id],
                connector=connector, prompt="",
            )

    async def execute(menu):
        return await execute_recall(menu, menu.targets["r1"], connector=connector, cancelled=lambda: False)

    frozen = await offer()
    async with session_scope() as session:
        window = await session.get(Window, message.window_id)
        original_account = window.platform_account_ref
        window.platform_account_ref = None
    assert not await offer()
    assert (await execute(frozen))["state"] == "rejected"
    async with session_scope() as session:
        window = await session.get(Window, message.window_id)
        window.platform_account_ref = original_account
    assert frozen and frozen.targets["r1"].platform.platform_message_id == "9001"
    platform = frozen.targets["r1"].platform
    async with session_scope() as session:
        receipt = await session.get(DeliveryReceiptRow, platform.receipt_id)
        receipt.platform_message_id = "9002"
    assert (await execute(frozen))["state"] == "rejected"
    assert not peer.sent
    async with session_scope() as session:
        receipt = await session.get(DeliveryReceiptRow, platform.receipt_id)
        receipt.platform_message_id = "9001"
        receipt.observed_at -= timedelta(minutes=5)
    assert not await offer()
    async with session_scope() as session:
        receipt = await session.get(DeliveryReceiptRow, platform.receipt_id)
        receipt.observed_at = datetime.now(UTC)
        op = await session.get(Operation, platform.operation_id)
        op.payload = {**op.payload, "parts_total": 2}
    assert not await offer()
    async with session_scope() as session:
        op = await session.get(Operation, platform.operation_id)
        op.payload = {**op.payload, "parts_total": 1}
    a, b = await offer(), await offer()
    results = await asyncio.gather(execute(a), execute(b))
    assert sorted(r["state"] for r in results) == ["recalled", "rejected"]
    assert len(peer.sent) == 1 and peer.sent[0]["action"] == "delete_msg"


@pytest.mark.usefixtures("enabled_group_replies")
async def test_group_recall_rechecks_delivery_after_generation(logged_in, dialogue):
    from tests.integration.conftest import publish_group_reply_delivery
    from tests.integration.test_group_reply_switch import _group
    from tests.integration.test_onebot_loop import FakeOneBot
    from tests.integration.test_onebot_loop import _bind as bind
    from tests.integration.test_onebot_loop import _install as install
    from tests.integration.test_onebot_loop import _post as post

    peer = FakeOneBot()
    connector = install(logged_in, peer)
    logged_in.app.state.connector_runtime._publish("onebot", "default", {"onebot_connector": connector})
    await bind(logged_in)
    dialogue.replies.append("金黄色。")
    dialogue.decisions.append((RECALL, "stop"))
    first = await post(logged_in, _group(501, "[CQ:at,qq=10001] 你记得上次那片树叶是什么颜色吗？"))
    assert first.json()["delivered"]

    async def mute():
        await publish_group_reply_delivery(logged_in, enabled=False)

    dialogue.before_decision_end = mute
    second = await post(logged_in, _group(502, "[CQ:at,qq=10001] 确定吗？"))
    assert dialogue.calls == ["language", "behavior"]
    dialogue.check_behavior()
    assert second.json()["decision"] == "recall"
    assert [call["action"] for call in peer.sent] == ["send_group_msg"]
    async with session_scope() as session:
        actor = (await session.scalars(select(Message).where(Message.role == "actor"))).one()
        assert actor.recall_attempted_at is None and actor.recalled_at is None


@pytest.mark.parametrize("mode", ["all", "second", "lost", "expired", "ambiguous", "missing_part"])
async def test_split_reply_recall_checks_each_platform_receipt(logged_in, dialogue, mode):
    sent_ids, deleted = [], []

    class Peer(_FakeOneBot):
        async def handler(self, request):
            if request.url.path.endswith("/delete_msg"):
                deleted.append(str(json.loads(request.content)["message_id"]))
                if mode == "expired":
                    return httpx.Response(200, json={"status": "failed", "retcode": 100, "wording": "超过撤回时间"})
                if mode == "lost" and len(deleted) == 2:
                    raise httpx.ReadTimeout("模拟丢失", request=request)
                return await super().handler(request)
            if request.url.path.endswith(("/send_private_msg", "/send_msg")):
                mid = 9001 if mode == "ambiguous" else 9001 + len(sent_ids)
                sent_ids.append(str(mid))
                return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": mid}})
            return await super().handler(request)

    connector = _install(logged_in, Peer())
    logged_in.app.state.connector_runtime._publish("onebot", "default", {"onebot_connector": connector})
    await _bind(logged_in)
    dialogue.replies.extend(["第一条。\n\n第二条。\n\n第三条。", "我再看看。"])
    await _post(logged_in, _message_body(message_id=2001, text=QUESTION))
    assert len(sent_ids) == 3
    if mode != "ambiguous":
        decision = RECALL if mode == "missing_part" else (
            RECALL[:-1] + (',"part":2}' if mode == "second" else ',"part":"all"}'))
        dialogue.decisions.append((decision, "stop"))
    event = _message_body(message_id=2002, text="可以撤回吗？")
    await _post(logged_in, event)
    await _post(logged_in, event)
    if mode in {"ambiguous", "missing_part"}:
        assert not deleted
        assert bool(dialogue.behavior_inputs) == (mode == "missing_part")
        return
    assert dialogue.behavior_inputs[0]["parts"]["r1"] == [
        {"part": 1, "text": "第一条。"}, {"part": 2, "text": "第二条。"}, {"part": 3, "text": "第三条。"},
    ]
    assert deleted == (["9002"] if mode == "second" else ["9001", "9002", "9003"])
    async with session_scope() as db:
        row = (await db.scalars(select(Message).where(Message.role == "actor"))).one()
        assert (row.recalled_at is not None) == (mode == "all")
        assert row.recall_state == {"all": "recalled", "expired": "expired"}.get(mode, "partial")
        operations = (await db.scalars(select(Operation).where(Operation.kind == "delivery"))).all()
        states = {o.payload["part_ordinal"]: o.payload.get("self_recall", {}).get("state") for o in operations}
        if mode == "expired":
            assert states == {1: "expired", 2: "expired", 3: "expired"}
            return
        assert states[2] == ("uncertain" if mode == "lost" else "recalled")
        assert states[1] == states[3] == (None if mode == "second" else "recalled")
