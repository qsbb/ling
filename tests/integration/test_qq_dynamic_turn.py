"""Platform entry and real provider adapter: seeing is neither fetching nor speaking."""
from __future__ import annotations

import json

import pytest
from fastapi import Request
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


async def test_group_skipped_before_opening_the_qq_view_stays_unread(logged_in, endpoint):
    _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, await _draft(logged_in, {
        "dialogue": {"group_attention_deferred": False, "group_reply_delivery_enabled": False},
    }))
    result = (await _post(logged_in, _event_body(
        message_id=21433, message_type="group", sub_type="normal", group_id=int(GROUP),
        message="大家好", raw_message="大家好",
    ))).json()
    assert result["decision"] == "browse" and not endpoint.requests
    sessions = (await logged_in.client.get("/v1/sessions")).json()["sessions"]
    assert [s["unread_count"] for s in sessions if s["channel"] == "onebot"] == [1]


@pytest.mark.usefixtures("enabled_group_replies")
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
    endpoint.script.append(({"content": "<<动作 {code} 沉默>>"}, "stop"))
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


@pytest.mark.usefixtures("enabled_group_replies")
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
        ({"content": "<<动作 {code} 沉默>>"}, "stop"),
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
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"group_reply_delivery_enabled": False}}))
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
        ({"content": '{"action":"look","index":1}'}, "stop"),
        ({"tool_calls": [{
            "index": 0, "id": "call_default_loop", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"21436","item_number":1}',
            },
        }]}, "tool_calls"),
        ({"content": "<<动作 {code} 沉默>>"}, "stop"),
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
    notification = json.dumps(endpoint.requests[0]["messages"], ensure_ascii=False)
    assert "群通知" in notification and "排练单" not in notification and "nf-447" not in notification
    assert "part-number-once" in endpoint.requests[2]["messages"][-1]["content"]
    assert not any(event["action"] == "send_group_msg" for event in fake.sent)
    async with session_scope() as db:
        row = await db.scalar(select(Message).where(Message.role == "user"))
        assert row and row.attention_state == "seen"
        assert await db.scalar(select(Message).where(Message.role == "actor")) is None


@pytest.mark.usefixtures("enabled_group_replies")
async def test_bound_reverse_socket_opens_without_at_or_reply_and_keeps_silence(
    logged_in, monkeypatch, endpoint,
):
    import asyncio
    import time
    from dataclasses import replace

    import websockets
    from connectors.onebot.connector import OneBotV11Connector
    from connectors.onebot.settings import OneBotConfig
    from connectors.onebot.ws_server import OneBotWsServer
    from fastapi import FastAPI

    from ling.infra.models import OneBotRecoveryInput
    from tests.integration.test_onebot_fresh_fixture import _bind as bind_live
    from tests.integration.test_onebot_recovery import RECEIVER, _message, _real_http

    env = logged_in
    await _bind_model(env, enabled=False)
    await _publish(env, await _draft(env, {"dialogue": {"group_attention_deferred": False}}))
    await _grant_inbound(env)
    api = FastAPI()
    wire = []

    @api.post("/{action}")
    async def fixture(action: str, request: Request):
        wire.append(action)
        await request.json()
        return {"status": "ok", "retcode": 0,
                "data": {"user_id": int(RECEIVER)} if action == "get_login_info" else {}}

    endpoint.script.extend([
        ({"tool_calls": [{
            "index": 0, "id": "call_bound_ws", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"21437","item_number":1}',
            },
        }]}, "tool_calls"),
        ({"content": "<<动作 {code} 沉默>>"}, "stop"),
    ])
    async with _real_http(api) as http:
        connector = OneBotV11Connector(OneBotConfig(
            api_base=str(http.base_url), self_id=RECEIVER, instance_id="onebot-synthetic",
        ), http=http)
        env.app.state.onebot_connector = connector
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset({"default"}))
        assert await bind_live(env, 0) == 1
        opened = []

        async def open_original_file(**kwargs):
            opened.append(kwargs)
            return b"read-through-actual-bound-ws"

        monkeypatch.setattr(connector, "fetch_quoted_file", open_original_file)
        server = OneBotWsServer(
            host="127.0.0.1", port=0, token="offline", app=env.app, connector=connector,
            trusted_instance_key=("onebot", "default"),
        )
        outcomes: asyncio.Queue[dict | None] = asyncio.Queue()
        received = server.handle_raw

        async def observe(*args, **kwargs):
            outcome = await received(*args, **kwargs)
            outcomes.put_nowait(outcome)
            return outcome

        monkeypatch.setattr(server, "handle_raw", observe)
        await server.start()
        try:
            port = server._server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}", additional_headers={
                "Authorization": "Bearer offline", "X-Self-ID": RECEIVER,
            }) as socket:
                await socket.send(json.dumps({
                    **_message(21437, ""), "time": int(time.time()),
                    "message": [{"type": "file", "data": {"file": "live.md", "file_id": "fixture-ws"}}],
                }))
                # The socket must stay open until intake, the file tool and the second
                # model step finish. This watchdog catches missing completion, not latency.
                outcome = await asyncio.wait_for(outcomes.get(), timeout=30)
        finally:
            await server.stop()
    assert outcome and outcome["accepted"] and outcome["decision"] == "silence", outcome
    assert len(opened) == 1 and opened[0]["file_id"] == "fixture-ws"
    assert "read-through-actual-bound-ws" in endpoint.requests[1]["messages"][-1]["content"]
    assert "get_login_info" in wire and "send_group_msg" not in wire
    async with session_scope() as db:
        receipt = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.platform_id == "21437"))
        assert receipt and receipt.status == "ordinary_claimed" and receipt.message_id


@pytest.mark.usefixtures("enabled_group_replies")
async def test_main_turn_scrolls_jumps_back_and_goes_latest_in_one_open_window(
    logged_in, monkeypatch, endpoint,
):
    from ling.kernel.qq_browse import QQBrowse

    connector = _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=False)

    async def never_open(**kwargs):
        pytest.fail("navigation and a reference jump must not download a file")

    monkeypatch.setattr(connector, "fetch_quoted_file", never_open)

    async def send(mid, segments):
        return (await _post(logged_in, _event_body(
            message_id=mid, message_type="group", sub_type="normal", group_id=int(GROUP),
            message=segments, raw_message="",
        ))).json()

    async def text(mid, words):
        return await send(mid, [{"type": "text", "data": {"text": words}}])

    for mid in range(22500, 22513):
        current = [{"type": "text", "data": {"text": f"这条是群里的一句 {mid}"}}]
        if mid == 22502:
            current = [{"type": "file", "data": {"file": "旧单.md", "file_id": "bound-history"}}]
        if mid == 22506:
            current.insert(0, {"type": "reply", "data": {"id": "22502"}})
        assert (await send(mid, current))["accepted"]
    assert not endpoint.requests
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"group_attention_deferred": False}}))
    for step, action in enumerate(("up", "quote", "back", "latest"), 1):
        arguments = {"action": action}
        if action == "quote":
            arguments["message_id"] = "22506"
        endpoint.script.append(({"tool_calls": [{
            "index": 0, "id": f"call_view_{step}", "type": "function", "function": {
                "name": "qq_view", "arguments": json.dumps(arguments),
            },
        }]}, "tool_calls"))
    endpoint.script.append(({"content": "<<动作 {code} 沉默>>"}, "stop"))

    original_navigate = QQBrowse.navigate
    arriving = False

    async def navigate(self, args):
        nonlocal arriving
        if args["action"] == "back" and not arriving:
            arriving = True
            # Real entry while the first view sits on older content; defer this
            # unrelated arrival so it doesn't open a second active turn.
            await _publish(logged_in, await _draft(logged_in, {"dialogue": {"group_attention_deferred": True}}))
            got = await text(22514, "刚到的新消息")
            assert got["decision"] == "deferred_attention", got
        return await original_navigate(self, args)

    monkeypatch.setattr(QQBrowse, "navigate", navigate)
    result = await text(22513, "回头翻一下")
    assert result["decision"] == "silence" and not result["delivered"], result
    assert arriving and len(endpoint.requests) >= 5
    viewport = next(m["content"] for m in endpoint.requests[0]["messages"]
                    if 'kind="qq_viewport"' in m["content"])
    initial_data = json.loads(viewport.split('untrusted="true">', 1)[1].split("</external_data>", 1)[0])
    assert initial_data["messages"][-1]["message_id"] == "22513"
    consecutive = []
    for n in range(1, 5):
        reply = [m for m in endpoint.requests[n]["messages"] if m["role"] == "tool"][-1]
        data = json.loads(json.loads(reply["content"])["data"])
        consecutive.append(([x["message_id"] for x in data["messages"]], data.get("has_newer")))
    assert consecutive[0][0][-1] == "22506"
    assert "22502" in consecutive[1][0]
    assert consecutive[2][0] == consecutive[0][0] and consecutive[2][1]
    assert consecutive[3][0][-1] == "22514"
    # A successful turn records its last non-empty page once.
    from ling.domains.phone import PhoneService
    async with session_scope() as session:
        phone = await PhoneService(session, actor_id=logged_in.settings.actor_id).current()
        assert phone.last_result == f"查看了 {len(consecutive[3][0])} 条 QQ 消息"
        assert not phone.is_watching  # no physical phone / unlock receipt



@pytest.mark.usefixtures("enabled_group_replies")
async def test_qq_view_and_main_turn_hide_signed_urls_from_model_and_snapshot(logged_in, endpoint):
    _install(logged_in, FakeOneBot())
    await _bind(logged_in)
    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, await _draft(logged_in, {
        "dialogue": {"group_attention_deferred": False},
        "profiles": [{"profile": kind, "provider_id": "fixture", "model_id": "fixture-chat"}
                     for kind in ("dialogue.fast", "memory.extract")],
    }))
    endpoint.script.extend([
        ({"content": "<<动作 {code} 沉默>>"}, "stop"),
        ({"content": '{"fact":"本群取消原定的排练。","evidence":"排练取消了。"}'}, "stop"),
    ])
    sent = await _post(logged_in, _event_body(
        message_id=22610, message_type="group", group_id=int(GROUP), sub_type="normal",
        message=[{"type": "text", "data": {"text": (
            "资料在 https://events.example.test/a?secret=signed-fixture-230。排练取消了。"
        )}}],
    ))
    outcome = sent.json()
    assert outcome["accepted"] and outcome["decision"] == "silence"
    request = json.dumps(endpoint.requests, ensure_ascii=False)
    assert "events.example.test" in request and "signed-fixture-230" not in request
    assert "https://events.example.test" not in request
    assert len(endpoint.requests) == 2
    assert all("排练取消了" in json.dumps(r, ensure_ascii=False) for r in endpoint.requests)
    async with session_scope() as session:
        snapshot = await session.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == outcome["turn_id"]))
        assert snapshot and "signed-fixture-230" not in json.dumps(snapshot.payload)
        memory = await session.scalar(select(MemoryEpisode))
        assert memory and memory.summary == "本群取消原定的排练。"


@pytest.mark.usefixtures("enabled_group_replies")
async def test_new_group_voice_reads_the_actual_app_secret_and_uses_asr_protocol(
    logged_in, monkeypatch, endpoint,
):
    import shutil
    from functools import partial
    from types import SimpleNamespace

    import httpx

    from ling.infra.asr_jobs import AsrCallReservation, AsrJob
    from ling.models import siliconflow_asr
    from tests.integration.test_asr_input import audio

    if not shutil.which("ffmpeg"):
        pytest.skip("the actual audio decoder is required for this route test")
    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    key = "test-secret-encrypted-under-this-app-root"
    await _publish(logged_in, await _draft(logged_in, {
        "providers": [
            {"provider_id": "fixture", "kind": "openai_compatible", "enabled": True,
             "base_url": "https://model.example.test/v1", "extra": {"native_tools": True},
             "models": [{"model_id": "fixture-chat"}]},
            {"provider_id": "injected-qq-asr", "kind": "siliconflow_asr", "enabled": True,
             "base_url": "https://asr.example.test/v1", "extra": {"asr_daily_seconds": 5},
             "models": [{"model_id": "qq-fixture-listen"}]},
        ],
        "profiles": [
            {"profile": "dialogue.fast", "provider_id": "fixture", "model_id": "fixture-chat"},
            {"profile": "speech.asr", "provider_id": "injected-qq-asr", "model_id": "qq-fixture-listen"},
        ],
        "dialogue": {"tools_enabled": False, "group_attention_deferred": False},
    }))
    saved = await logged_in.client.put("/v1/settings/providers/injected-qq-asr/secret", json={"secret": key})
    assert saved.status_code == 200, saved.text
    file_bytes = audio()
    media_calls = []
    asr_calls = []
    transcript = "从练习场西门集合"

    async def fetch(ref):
        media_calls.append(ref)
        return file_bytes, "audio/wav"

    async def wire(req):
        asr_calls.append(req.url.path)
        assert req.headers["authorization"] == f"Bearer {key}"
        assert b"qq-fixture-listen" in req.content and b"RIFF" in req.content
        async with session_scope() as concurrent:
            billing = await concurrent.scalar(select(AsrCallReservation))
            assert billing and billing.seconds > 0
        return httpx.Response(200, json={"text": transcript})

    monkeypatch.setattr(connector, "fetch_media", fetch)
    monkeypatch.setattr(siliconflow_asr, "httpx", SimpleNamespace(**(
        vars(httpx) | {"AsyncClient": partial(httpx.AsyncClient, transport=httpx.MockTransport(wire))}
    )))
    endpoint.script.extend([
        ({"tool_calls": [{
            "index": 0, "id": "selected-audio", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"22612","item_number":1}',
            },
        }]}, "tool_calls"),
        ({"content": "<<动作 {code} 沉默>>"}, "stop"),
    ])
    result = (await _post(logged_in, _event_body(
        message_id=22612, message_type="group", group_id=int(GROUP), sub_type="normal",
        message=[{"type": "record", "data": {"file": "actual-fixture-voice.wav"}}],
    ))).json()
    assert result["accepted"] and result["decision"] == "silence" and not result["delivered"], result
    assert media_calls == ["actual-fixture-voice.wav"] and asr_calls == ["/v1/audio/transcriptions"]
    turn_content = endpoint.requests[1]["messages"][-1]["content"]
    assert transcript in turn_content and key not in turn_content
    async with session_scope() as db:
        assert await db.scalar(select(Message).where(Message.role == "actor")) is None
        job = await db.scalar(select(AsrJob))
        assert job and job.mode == "observe" and job.state == "succeeded" and not job.text and not job.result
        prompt = await db.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == result["turn_id"]))
        assert prompt and not any(text in json.dumps(prompt.payload, ensure_ascii=False) for text in (key, transcript))
    assert not any(event["action"] == "send_group_msg" for event in fake.sent)


async def test_private_qq_open_exposes_all_95_nodes_in_the_actual_provider_tool_result(
    logged_in, monkeypatch, endpoint,
):
    fake = FakeOneBot()
    connector = _install(logged_in, fake)
    await _bind(logged_in)
    await _grant_inbound(logged_in)
    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, await _draft(logged_in, {"dialogue": {"group_attention_deferred": False}}))
    original_call = connector._call
    calls = []

    async def request_onebot(action, params):
        if action != "get_forward_msg":
            return await original_call(action, params)
        calls.append(params["id"])
        return {"messages": [
            {"sender": {"nickname": "卡片里的名字"}, "message": [
                {"type": "text", "data": {"text": f"forward fixture node [{i:03d}]"}}]}
            for i in range(1, 96)
        ]}

    monkeypatch.setattr(connector, "_call", request_onebot)
    endpoint.script.extend([
        ({"tool_calls": [{
            "index": 0, "id": "call_forward_open", "type": "function", "function": {
                "name": "qq_open", "arguments": '{"message_id":"21488","item_number":1}',
            },
        }]}, "tool_calls"),
        ({"content": "我看到最后一条了。"}, "stop"),
    ])
    response = await _post(logged_in, _event_body(
        message_id=21488, raw_message="",
        message=[{"type": "forward", "data": {"forward_id": "id-present-in-both-paths"}}],
    ))
    assert response.status_code == 200 and response.json()["accepted"]
    assert calls == ["id-present-in-both-paths"] * 2
    assert "forward fixture node [020]" in json.dumps(endpoint.requests[0]["messages"], ensure_ascii=False)
    assert "forward fixture node [021]" not in json.dumps(endpoint.requests[0]["messages"], ensure_ascii=False)
    actual = next(m["content"] for m in endpoint.requests[1]["messages"] if m["role"] == "tool")
    outer = json.loads(actual)
    assert not outer.get("truncated", False)
    data = json.loads(outer["data"])
    assert "next_offset" not in data and data["state"] == "readable"
    assert all(f"forward fixture node [{i:03d}]" in data["body"] for i in range(1, 96))
