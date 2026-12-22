"""Bound OneBot group, real reverse socket and dialogue adapter, synthetic media and replies."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
import websockets
from connectors.onebot.ws_server import OneBotWsServer
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import (
    Message,
    MessageAttachment,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    Window,
    WindowContext,
)
from ling.kernel.qq_forward_continuity import recent_reads
from tests.integration.test_onebot_fresh_fixture import _bind
from tests.integration.test_onebot_loop import _grant_inbound
from tests.integration.test_onebot_private_pictures import PNG, pic
from tests.integration.test_onebot_recovery import GROUP, RECEIVER, SENDER, _connector, _message
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web
LISTEN = "<<<LISTEN/>>>"
REPLY = "<<<REPLY>>>这把伞是蓝色的。<<<REPLY/>>>"
BLUE = "蓝色雨伞上有一颗星。"


def _answer(text):
    return ({"content": text}, "stop")


def _open(mid, number):
    return ({"tool_calls": [{
        "index": 0, "id": f"look_{mid}_{number}", "type": "function", "function": {
            "name": "qq_open",
            "arguments": json.dumps({"message_id": str(mid), "item_number": number}),
        },
    }]}, "tool_calls")


@pytest.fixture
async def group(logged_in, endpoint, monkeypatch, enabled_group_replies):
    env = logged_in
    await _bind_model(env, enabled=False)
    await _publish(env, await _draft(env, {
        "test_mode": False,
        "profiles": [
            {"profile": key, "provider_id": "fixture", "model_id": "fixture-chat"}
            for key in ("dialogue.fast", "dialogue.group", "memory.extract", "perception.vision")
        ],
        "dialogue": {"inbound_merge_enabled": False, "group_attention_deferred": False},
    }))
    await _grant_inbound(env)
    sent, fetched = [], []

    async def platform(request):
        action = request.url.path.rsplit("/", 1)[-1]
        if action == "send_group_msg":
            sent.append(json.loads(request.content))
        data = {"user_id": int(RECEIVER)} if action == "get_login_info" else {"message_id": 91234}
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    async def fetch(ref):
        fetched.append(ref)
        return PNG, "image/png"

    async with httpx.AsyncClient(transport=httpx.MockTransport(platform)) as http:
        connector = _connector(env, http)
        monkeypatch.setattr(connector, "fetch_media", fetch)
        assert await _bind(env, 0) == 1
        server = OneBotWsServer(
            host="127.0.0.1", port=0, token="offline", app=env.app, connector=connector,
            trusted_instance_key=("onebot", "default"),
        )
        done = asyncio.Queue()
        handle = server.handle_raw

        async def observe(*args, **kwargs):
            result = await handle(*args, **kwargs)
            done.put_nowait(result)
            return result

        monkeypatch.setattr(server, "handle_raw", observe)
        await server.start()
        try:
            port = server._server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://127.0.0.1:{port}", additional_headers={
                "Authorization": "Bearer offline", "X-Self-ID": RECEIVER,
            }) as socket:
                async def post(mid, parts, *steps, sender=SENDER, room=GROUP):
                    endpoint.requests.clear()
                    endpoint.script[:] = [*steps, _answer("null")]
                    await socket.send(json.dumps({
                        **_message(mid, "", group=room), "time": int(time.time()),
                        "user_id": sender, "message": parts,
                    }))
                    result = await asyncio.wait_for(done.get(), timeout=30)
                    assert result and result["accepted"], result
                    return result

                yield SimpleNamespace(post=post, sent=sent, fetched=fetched, calls=endpoint.requests)
        finally:
            await server.stop()


@pytest.mark.parametrize("choice", [LISTEN, "<<<SILENCE/>>>", REPLY])
async def test_bound_group_read_is_independent_of_speaking(group, choice):
    outcome = await group.post(21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(choice))
    assert group.fetched == ["photo.png"]
    decisions = group.calls[2]["messages"]
    assert decisions[-1]["role"] == "tool" and BLUE in decisions[-1]["content"]
    assert any("<<<SILENCE/>>>" in m["content"] and "<<<LISTEN/>>>" in m["content"]
               for m in decisions if m["role"] == "system")
    assert outcome["delivered"] is (choice == REPLY)
    assert outcome["decision"] == ("reply" if choice == REPLY else "silence")
    assert len(group.sent) == int(choice == REPLY)
    if group.sent:
        assert "这把伞是蓝色的" in json.dumps(group.sent, ensure_ascii=False)

    async with session_scope() as db:
        attachment = (await db.scalars(select(MessageAttachment))).one()
        window = await db.get_one(Window, attachment.window_id)
        assert window.platform_account_ref is None
        ctx = await db.scalar(select(WindowContext).where(WindowContext.window_id == window.id))
        assert ctx and ctx.read_observations
        [note] = ctx.read_observations
        assert (note["message_id"], note["attachment_id"], note["platform_id"]) == (
            attachment.message_id, attachment.id, "21437",
        )
        assert BLUE not in str(note)


async def test_read_requires_the_current_group_receipt_and_receiver(group):
    await group.post(21437, [pic()], _open(21437, 1), _answer(BLUE), _answer(LISTEN))
    async with session_scope() as db:
        source = (await db.scalars(select(Message).where(Message.role == "user"))).one()
        window = await db.get_one(Window, source.window_id)
        binding = (await db.scalars(select(OneBotRecoveryReceiver))).one()
        receipt = (await db.scalars(select(OneBotRecoveryInput))).one()
        ctx = await db.scalar(select(WindowContext).where(WindowContext.window_id == window.id))

        async def reads():
            await db.flush()
            return await recent_reads(
                db, window=window, subject_id=source.sender_subject_id, context=ctx,
                history_message_ids={source.id}, history_turn_ids=set(),
            )

        [read] = await reads()
        assert BLUE in read.body
        for row, key, invalid in (
            (binding, "account_digest", "f" * 64),
            (binding, "epoch", binding.epoch + 1),
            (receipt, "platform_id", "21438"),
            (source, "memory_hidden_at", source.created_at),
            (source, "retracted_at", source.created_at),
            (window, "platform_account_ref", "100200300"),
        ):
            original = getattr(row, key)
            setattr(row, key, invalid)
            assert not await reads(), key
            setattr(row, key, original)
            assert await reads(), key
        ctx.read_observations = [{**ctx.read_observations[0], "platform_id": "21439"}]
        assert not await reads()
