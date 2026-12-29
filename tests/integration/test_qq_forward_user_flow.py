"""Owner-visible regressions: use real inbound, model transport and isolated PostgreSQL."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import delete, select

from ling.infra.db import session_scope
from ling.infra.models import IdempotencyKey, Message
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE
from tests.integration.test_onebot_loop import (
    FakeOneBot,
    _bind,
    _event_body,
    _grant_inbound,
    _install,
    _post,
)
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web


class ForwardFixture(FakeOneBot):
    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/get_forward_msg"):
            body = json.loads(request.content)
            self.sent.append({"action": "get_forward_msg", "body": body})
            assert body["id"] == "synthetic-forward-flow"
            return httpx.Response(200, json={
                "status": "ok", "retcode": 0,
                "data": {"messages": [
                    {"sender": {"nickname": "来源甲"}, "message": [
                        {"type": "text", "data": {"text": f"card-note-{i:02d}"}},
                    ]}
                    for i in range(1, 96)
                ]},
            })
        return await super().handler(request)


async def test_next_plain_private_question_keeps_already_read_forward_source(logged_in, endpoint):
    """Fails if the UI chip replaces model-visible source on the very next turn."""
    fake = ForwardFixture()
    _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False)
    endpoint.script.extend([
        ({"content": "还没核实。"}, "stop"),
        ({"content": "这是转发。"}, "stop"),
    ])

    async def send(mid, segments):
        response = await _post(logged_in, _event_body(
            message_id=mid, message=segments, raw_message="",
        ))
        outcome = response.json()
        assert response.is_success and outcome["accepted"] and outcome["delivered"], outcome

    await send(32601, [{"type": "forward", "data": {"id": "synthetic-forward-flow"}}])
    # Existing rows on 0.1.13 have a UI chip plus the genuine read preview in text.
    # The operator projection must stay a chip; only LLM history should differ.
    async with session_scope() as db:
        row = await db.scalar(select(Message).where(Message.role == "user"))
        assert row and "card-note-20" in row.text
        row.attachment_display = "[合并转发记录]"
    await send(32602, [{"type": "text", "data": {"text": "这说的是啥"}}])
    turns = [item["messages"] for item in endpoint.requests]
    direct = next(turn for turn in turns if any("card-note-01" in m["content"] for m in turn))
    followup = next(turn for turn in turns if any("这说的是啥" in m["content"] for m in turn))
    assert any("card-note-20" in m["content"] for m in direct)
    joined = "\n".join(m["content"] for m in followup)
    assert "card-note-01" in joined and "card-note-20" in joined
    assert "还没核实。" in joined
    assert len([r for r in fake.sent if r["action"] == "get_forward_msg"]) == 1


async def test_legacy_quoted_private_card_reaches_last_node_and_followup(logged_in, monkeypatch, endpoint):
    """A deployed-version card opens by exact reference and carries the read forward."""
    fake = ForwardFixture()
    _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    # Reproduce the entry path even for a provider that cannot call native tools.
    await _bind_model(logged_in, enabled=False, native_tools=False)
    # This scenario exercises a codec that actually cannot encode tools.
    monkeypatch.setattr("ling.models.router.provider_native_tools_support", lambda _provider: False)
    endpoint.script.extend([({"content": reply}, "stop") for reply in ("收到。", "我看完了。", "我接着说。")])

    async def send(mid, segments):
        response = await _post(logged_in, _event_body(
            message_id=mid, message=segments, raw_message="",
        ))
        outcome = response.json()
        assert response.is_success and outcome["accepted"] and outcome["delivered"], outcome

    await send(32611, [{"type": "forward", "data": {"id": "synthetic-forward-flow"}}])
    async with session_scope() as db:
        row = await db.scalar(select(Message).where(Message.role == "user"))
        assert row and "card-note-20" in row.text and "card-note-95" not in row.text
        row.attachment_display = "[合并转发记录]"
        await db.execute(delete(IdempotencyKey).where(
            IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE, IdempotencyKey.key == row.id,
        ))
    await send(32612, [
        {"type": "reply", "data": {"id": "32611"}},
        {"type": "text", "data": {"text": "展开这份聊天记录"}},
    ])
    opened = "\n".join(m["content"] for m in endpoint.requests[-1]["messages"])
    for index in range(1, 96):
        assert f"card-note-{index:02d}" in opened
    await send(32613, [{"type": "text", "data": {"text": "最后一条说什么"}}])
    followup = "\n".join(m["content"] for m in endpoint.requests[-1]["messages"])
    assert "最后一条说什么" in followup and "card-note-95" in followup
    assert len([r for r in fake.sent if r["action"] == "get_forward_msg"]) == 2


@pytest.mark.parametrize("question", ["打开刚才那个链接", "别看上面的图片，打开刚才那个链接"])
async def test_private_mention_opens_only_the_visible_public_link(logged_in, monkeypatch, endpoint, question):
    from ling.capabilities.web_read import PublicWebPage

    _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False, native_tools=False)
    # This scenario exercises a codec that actually cannot encode tools.
    monkeypatch.setattr("ling.models.router.provider_native_tools_support", lambda _provider: False)
    # Tool-less QQ browsing is intentionally disabled in runtime test mode. The provider
    # transport and QQ are still mocked, and the database is still the isolated test schema.
    await _publish(logged_in, await _draft(logged_in, {
        "test_mode": False,
        "profiles": [
            {"profile": profile, "provider_id": "fixture", "model_id": "fixture-chat"}
            for profile in ("dialogue.fast", "dialogue.group", "memory.extract")
        ],
    }))
    endpoint.script.extend([({"content": reply}, "stop") for reply in ("收到。", "我看了。")])
    read: list[str] = []

    async def read_public_page(url):
        read.append(url)
        return PublicWebPage("测试页面", url, "page-content-verified", False)

    monkeypatch.setattr("ling.capabilities.web_read.read_public_page", read_public_page)
    for mid, words in [
        (32621, "资料 https://events.example.test/schedule。另一个 https://events.example.test/a?token=private-fixture"),
        (32622, question),
    ]:
        result = await _post(logged_in, _event_body(
            message_id=mid, message=[{"type": "text", "data": {"text": words}}], raw_message="",
        ))
        assert result.is_success and result.json()["delivered"], result.text
        if mid == 32621:
            assert not read
    joined = "\n".join(m["content"] for m in endpoint.requests[-1]["messages"])
    assert read == ["https://events.example.test/schedule"]
    assert "page-content-verified" in joined and "private-fixture" not in joined


async def test_native_open_returns_the_entire_selected_95_node_card(logged_in, endpoint):
    fake = ForwardFixture()
    _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False)
    endpoint.script.extend([
        ({"content": "收到。"}, "stop"),
        ({"tool_calls": [{
            "index": 0, "id": "call_select_card", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"32631","item_number":1}',
            },
        }]}, "tool_calls"),
        ({"content": "看完了。"}, "stop"),
    ])
    for mid, segments in [
        (32631, [{"type": "forward", "data": {"forward_id": "synthetic-forward-flow"}}]),
        (32632, [{"type": "text", "data": {"text": "打开上面那份聊天记录"}}]),
    ]:
        result = await _post(logged_in, _event_body(message_id=mid, message=segments, raw_message=""))
        assert result.is_success and result.json()["delivered"], result.text
    request = next(r for r in endpoint.requests if any("打开上面那份聊天记录" in m["content"] for m in r["messages"]))
    assert any(tool["function"]["name"] == "qq_open" for tool in request.get("tools", []))
    result = next(m["content"] for m in endpoint.requests[-1]["messages"] if m["role"] == "tool")
    payload = json.loads(json.loads(result)["data"])
    assert payload.get("state") == "readable" and not payload.get("next_offset")
    for index in range(1, 96):
        assert f"card-note-{index:02d}" in payload["body"]
    assert len([r for r in fake.sent if r["action"] == "get_forward_msg"]) == 2
