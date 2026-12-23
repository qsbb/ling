"""真实 Web 轮次等待期间的连接占用、并发写入和一次性执行。"""
from __future__ import annotations

import asyncio
from functools import partial

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update

from ling.infra import db
from ling.infra.models import (
    ActorEvent,
    ExternalPluginRow,
    ExternalPluginStateRow,
    IdempotencyKey,
    Message,
    Turn,
    Window,
    utcnow,
)
from tests.integration.conftest import read_sse
from tests.integration.test_external_plugins_turn import (
    PLUGIN_ID,
    _register,
    endpoint,  # noqa: F401
    plugin_client_mod,
    plugin_server,  # noqa: F401
    wiring,
)
from tests.integration.test_turn_settlement import INPUT, _dialogue, _facts
from tests.integration.turn_transactions import observe_wait
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web


async def test_no_transaction_across_slow_model_or_duplicate(logged_in):
    env = logged_in
    waiting, proceed = asyncio.Event(), asyncio.Event()

    async def pause():
        await capture("model-enter")
        waiting.set()
        await proceed.wait()
        await capture("model-return")

    path, generations = await _dialogue(env, pause)
    sibling = await new_window(env)
    async with observe_wait(env) as capture:
        sending = asyncio.create_task(env.client.post(path, json=INPUT))
        try:
            async with asyncio.timeout(12):
                await waiting.wait()
                repeated = await read_sse(await env.client.post(path, json=INPUT))
                tid = repeated[0][1]["turn_id"]
                assert repeated[-1][0] == "turn.resumed" and repeated[-1][1]["complete"] is False
                async with db.session_scope() as writer:
                    await writer.execute(text("SET LOCAL lock_timeout = '2s'"))
                    result = await writer.execute(update(Window).where(
                        Window.id == sibling, Window.subject_id == env.subject_id,
                    ).values(title="其他窗口的合法变更").returning(Window.id))
                    assert result.scalar_one() == sibling
                async with db.session_scope() as reader:
                    assert (await reader.get(Window, sibling)).title == "其他窗口的合法变更"
                    assert (await reader.get(Turn, tid)).state == "streaming"
                    assert not await reader.scalar(select(ActorEvent.id).where(ActorEvent.causation_id == tid))
                    assert not await reader.scalar(select(Message.id).where(
                        Message.turn_id == tid, Message.role == "actor",
                    ))
        finally:
            proceed.set()
            result = await asyncio.wait_for(sending, 12)
        frames = await read_sse(result)
        assert frames[-1][0] == "turn.completed" and frames[-1][1]["turn_id"] == tid
        turn, _, replies, events = await _facts(tid)
        assert len(generations) == turn.attempt == len(replies) == len(events) == 1


@pytest.mark.parametrize("command", [False, True])
async def test_no_transaction_during_plugin_wait(logged_in, endpoint, plugin_server, monkeypatch, command):  # noqa: F811
    await wiring._bind_model(logged_in, enabled=True)
    await _register(logged_in)
    endpoint.tool_name = "plugin_example_notes_lookup"
    endpoint.arguments = {"query": "茶"}
    started, resume = asyncio.Event(), asyncio.Event()

    async def delayed(request):
        if request.url.path == "/v1/invoke":
            await capture("plugin-enter")
            started.set()
            await resume.wait()
            await capture("plugin-return")
        return await plugin_server.handler(request)

    client = partial(AsyncClient, transport=httpx.MockTransport(delayed))
    monkeypatch.setattr(plugin_client_mod.httpx, "AsyncClient", client)
    async with observe_wait(logged_in) as capture:
        prompt = "/plugincmd example.notes lookup 茶" if command else "帮我查一下茶"
        reading = asyncio.create_task(wiring._web_reply(logged_in, text=prompt))
        try:
            await asyncio.wait_for(started.wait(), 12)
        finally:
            resume.set()
            reply = await asyncio.wait_for(reading, 12)
        assert "插件返回的真实结果" in reply
        assert [item["method"] for item in plugin_server.calls] == [
            "commands.call" if command else "tools.call"
        ]


@pytest.mark.parametrize("change", ["unchanged", "attempt", "retract", "audience"])
async def test_old_tool_proposal_never_crosses_a_changed_boundary(
    logged_in, endpoint, plugin_server, change,  # noqa: F811
):
    env = logged_in
    await wiring._bind_model(env, enabled=True)
    await _register(env)
    endpoint.tool_name = "plugin_example_notes_lookup"
    endpoint.arguments = {"query": "茶"}
    ready, resume = asyncio.Event(), asyncio.Event()
    endpoint.pause_proposal = ready, resume
    window = await new_window(env)
    path = f"/v1/sessions/{window}/turns"
    body = dict(INPUT, text="帮我查一下茶")
    sending = asyncio.create_task(env.client.post(path, json=body))
    try:
        await asyncio.wait_for(ready.wait(), 10)
        repeated = await read_sse(await env.client.post(path, json=body))
        tid = repeated[0][1]["turn_id"]
        assert repeated[-1][0] == "turn.resumed"
        async with db.session_scope() as writer:
            await writer.execute(text("SET LOCAL lock_timeout = '2s'"))
            if change == "attempt":
                (await writer.get(Turn, tid)).attempt = 2
            elif change == "retract":
                source = await writer.scalar(select(Message).where(Message.turn_id == tid, Message.role == "user"))
                source.retracted_at = utcnow()
            elif change == "audience":
                (await writer.get(Window, window)).visibility = "group_scope"
            else:
                (await writer.get(Window, window)).title = "仍有权限"
    finally:
        resume.set()
        events = await read_sse(await asyncio.wait_for(sending, 12))
    turn, _, replies, facts = await _facts(tid)
    if change == "unchanged":
        assert "插件返回的真实结果" in wiring._reply_text(events)
        assert len(plugin_server.calls) == len(replies) == len(facts) == 1
        return
    assert plugin_server.calls == [] and len(endpoint.requests) == 1
    assert not replies and not any(name == "delta" for name, _ in events)
    assert events[-1][0] == "turn.stopped"
    if change == "attempt":
        assert not facts and (turn.attempt, turn.state) == (2, "streaming")
    else:
        assert (turn.attempt, turn.state) == (1, "stopped")


async def test_explicit_command_checks_registration_revision_at_dispatch(
    logged_in, endpoint, plugin_server, monkeypatch,  # noqa: F811
):
    from ling.domains.conversation.service import ConversationService

    await wiring._bind_model(logged_in, enabled=True)
    await _register(logged_in)
    reserve = ConversationService.reserve_external_action
    reserved = []

    async def replace_registration(self, target, **kwargs):
        command_id = await reserve(self, target, **kwargs)
        async with db.session_scope() as writer:
            registration = await writer.get(ExternalPluginRow, PLUGIN_ID)
            registration.updated_at = utcnow()
        reserved.append(command_id)
        return command_id

    monkeypatch.setattr(ConversationService, "reserve_external_action", replace_registration)
    wire = await wiring._web_turn(logged_in, text="/plugincmd example.notes lookup 茶")
    assert len(reserved) == 1 and not plugin_server.calls
    async with db.session_scope() as reader:
        claim = await reader.get(IdempotencyKey, reserved[0])
        assert claim.key == wire[0][1]["turn_id"] and claim.result_ref == "not_sent"


async def test_withdrawal_after_plugin_write_keeps_effect_and_discards_late_result(
    logged_in, endpoint, plugin_server, monkeypatch,  # noqa: F811
):
    env = logged_in
    await wiring._bind_model(env, enabled=True)
    await _register(env)
    endpoint.tool_name = "plugin_example_notes_lookup"
    endpoint.arguments = {"query": "已经写入"}
    window = await new_window(env)
    path = f"/v1/sessions/{window}/turns"
    body = dict(INPUT, text="记到笔记里")
    post = plugin_client_mod.PluginClient._post

    async def withdraw(self, url, route, request):
        result = await post(self, url, route, request)
        if request["host_results"]:
            async with db.session_scope() as writer:
                await writer.execute(update(Message).where(
                    Message.window_id == window, Message.role == "user",
                ).values(retracted_at=utcnow()))
        return result

    monkeypatch.setattr(plugin_client_mod.PluginClient, "_post", withdraw)
    wire = await read_sse(await env.client.post(path, json=body))
    replay = await read_sse(await env.client.post(path, json=body))
    first, second = plugin_server.calls
    assert first["request_id"] == second["request_id"]
    assert second["host_results"][0]["ok"]
    async with db.session_scope() as reader:
        saved = await reader.get(ExternalPluginStateRow, (PLUGIN_ID, "note"))
        assert saved.value == "已经写入"
    assert len(endpoint.requests) == 1
    assert wire[-1][0] == replay[-1][0] == "turn.stopped"
    assert not any(name == "delta" for name, _ in wire)
    turn, source, replies, _ = await _facts(wire[0][1]["turn_id"])
    assert turn.state == "stopped" and source.retracted_at and not replies


@pytest.mark.parametrize("prefix", ["", "此前已发出的部分。"])
async def test_withdrawn_source_cannot_publish_a_late_delta(logged_in, prefix):
    from ling.ports.model import ModelChunk
    from tests.regression.chat_fixture import ReplyProvider, install_provider

    env = logged_in
    path, _ = await _dialogue(env)
    updated = []

    async def slow(_request):
        if prefix:
            yield ModelChunk(delta=prefix)
        async with db.session_scope() as writer:
            source = await writer.scalar(select(Message).where(Message.role == "user", Message.text == INPUT["text"]))
            source.retracted_at = utcnow()
            updated.append(source.id)
        yield ModelChunk(delta="已失效的旧输入")
        yield ModelChunk(done=True, finish_reason="stop")

    provider = ReplyProvider(slow)
    install_provider(env, provider)
    wire = await read_sse(await env.client.post(path, json=INPUT))
    tid = wire[0][1]["turn_id"]
    turn, source, replies, _ = await _facts(tid)
    assert updated == [source.id] and source.retracted_at
    assert "".join(data["text"] for name, data in wire if name == "delta") == prefix
    assert wire[-1][0] == "turn.stopped" and turn.state == "stopped"
    assert not replies and len(provider.generations) == len(provider.choices) == 1
    resume = await read_sse(await env.client.get(f"/v1/turns/{tid}/resume?attempt=1"))
    assert "已失效的旧输入" not in str(resume) and resume[-1][1]["state"] == "stopped"
