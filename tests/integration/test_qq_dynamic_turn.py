"""Platform entry and real provider adapter: seeing is neither fetching nor speaking."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import MemoryEpisode, Message, MessageAttachment, PromptSnapshot
from tests.integration.test_onebot_loop import (
    GROUP,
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


@pytest.mark.parametrize("opens", [False, True])
async def test_unaddressed_file_visible_to_main_model_without_forcing_download_or_reply(
    logged_in, monkeypatch, endpoint, opens,
):
    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, await _draft(logged_in, {
        "dialogue": {"group_attention_deferred": False},
        "profiles": [
            {"profile": profile, "provider_id": "fixture", "model_id": "fixture-chat"}
            for profile in ("dialogue.fast", "memory.extract")
        ],
    }))
    body = "article-source-a12bc: 排练已经改到周五晚上七点。"
    fact = "本群的排练安排在周五晚七点。"
    fetched: list[dict] = []

    async def get_file(**kwargs):
        fetched.append(kwargs)
        return body.encode()

    monkeypatch.setattr(connector, "fetch_quoted_file", get_file)
    if opens:
        endpoint.script.append(({"tool_calls": [{
            "index": 0, "id": "call_read_fixture", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"21434","item_number":1}',
            },
        }]}, "tool_calls"))
    endpoint.script.append(({"content": "<SILENCE/>"}, "stop"))
    if opens:
        endpoint.script.append(({"content": json.dumps({
            "fact": fact, "evidence": "排练已经改到周五晚上七点。",
        }, ensure_ascii=False)}, "stop"))
    event = _event_body(
        message_id=21434, message_type="group", sub_type="normal", group_id=int(GROUP),
        message=[{"type": "file", "data": {"file": "排练单.md", "file_id": "nf-446"}}], raw_message="",
    )
    result = (await _post(logged_in, event)).json()
    assert result["accepted"] and result["decision"] == "silence" and not result["delivered"], result
    assert not any(event["action"] == "send_group_msg" for event in fake.sent)
    assert len(fetched) == int(opens)
    first = endpoint.requests[0]
    assert {t["function"]["name"] for t in first["tools"]} == {"qq_view", "qq_open"}
    assert "排练单.md" in json.dumps(first["messages"], ensure_ascii=False)
    assert body not in json.dumps(first["messages"], ensure_ascii=False)
    if opens:
        tools = [m for m in endpoint.requests[1]["messages"] if m["role"] == "tool"]
        assert len(tools) == 1 and body in tools[0]["content"]
    async with session_scope() as db:
        assert await db.scalar(select(Message).where(Message.role == "actor")) is None
        snapshot = await db.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == result["turn_id"]))
        assert snapshot and body not in json.dumps(snapshot.payload, ensure_ascii=False)
        records = list((await db.scalars(select(MemoryEpisode))).all())
        assert len(records) == int(opens)
        if opens:
            row = await db.scalar(select(Message).where(Message.role == "user"))
            item = await db.scalar(select(MessageAttachment))
            assert row and item and item.text_excerpt is None
            assert records[0].visibility == "group_scope" and records[0].summary == fact
            assert records[0].window_id == row.window_id and records[0].subject_id == row.sender_subject_id
            assert records[0].source_event_ids == [f"message:{row.id}", f"attachment:{item.id}"]


async def test_dynamic_context_never_uses_message_supplied_url_as_napcat(
    logged_in, monkeypatch, endpoint,
):
    connector = _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"group_attention_deferred": False}}))
    calls = []

    async def get_file(**kwargs):
        calls.append(kwargs)
        raise AssertionError("the model selected a made-up platform message ID")

    monkeypatch.setattr(connector, "fetch_quoted_file", get_file)
    endpoint.script.extend([
        ({"tool_calls": [{
            "index": 0, "id": "call_other", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"999999","item_number":1}',
            },
        }]}, "tool_calls"),
        ({"content": "<SILENCE/>"}, "stop"),
    ])
    result = (await _post(logged_in, _event_body(
        message_id=21435, message_type="group", sub_type="normal", group_id=int(GROUP), raw_message="",
        message=[{"type": "file", "data": {
            "file": "排练单.md", "file_id": "nf-446", "url": "https://untrusted.example.test/signed",
        }}],
    ))).json()
    assert result["decision"] == "silence" and not calls
    assert "unavailable" in endpoint.requests[1]["messages"][-1]["content"]
    assert "untrusted.example.test" not in json.dumps(endpoint.requests)


async def test_default_attention_opens_unaddressed_file_with_delivery_left_off(
    logged_in, monkeypatch, endpoint,
):
    from ling import worker

    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False)
    fetched = []

    async def get_file(**kwargs):
        fetched.append(kwargs)
        return b"part-number-once"

    async def get_window_connector(window):
        return connector

    async def verified_receiver():
        return "10001"

    monkeypatch.setattr(connector, "fetch_quoted_file", get_file)
    monkeypatch.setattr(connector, "verified_recovery_receiver", verified_receiver)
    monkeypatch.setattr(worker, "_connector_for_window", get_window_connector)
    monkeypatch.setattr(worker, "get_settings", lambda: logged_in.settings)
    endpoint.script.extend([
        ({"tool_calls": [{
            "index": 0, "id": "call_default_loop", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"21436","item_number":1}',
            },
        }]}, "tool_calls"),
        ({"content": "<SILENCE/>"}, "stop"),
    ])
    event = _event_body(
        message_id=21436, message_type="group", sub_type="normal", group_id=int(GROUP), raw_message="",
        message=[{"type": "file", "data": {"file": "排练单.md", "file_id": "nf-447"}}],
    )
    result = (await _post(logged_in, event)).json()
    assert result["accepted"] and result["decision"] == "deferred_attention", result
    assert not (fetched or endpoint.requests)
    async with session_scope() as db:
        row = await db.scalar(select(Message).where(Message.role == "user"))
        assert row and row.attention_state == "unseen"
    await worker.handle_attention_tick({})
    assert fetched == [{"file_id": "nf-447", "group_id": GROUP, "max_bytes": 65536}]
    assert "part-number-once" in endpoint.requests[1]["messages"][-1]["content"]
    assert not any(event["action"] == "send_group_msg" for event in fake.sent)
    async with session_scope() as db:
        row = await db.scalar(select(Message).where(Message.role == "user"))
        assert row and row.attention_state == "seen"
        assert await db.scalar(select(Message).where(Message.role == "actor")) is None
