"""Native PostgreSQL + loopback reverse WS and OneBot HTTP; no real account or model."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace

import pytest
import websockets
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.onebot.ws_server import OneBotWsServer
from fastapi import FastAPI, Request
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, Turn, Window
from ling.kernel.onebot_group_pilot import window_target
from tests.integration.test_onebot_recovery import (
    GROUP,
    RECEIVER,
    SECRET,
    _bind,
    _message,
    _real_http,
    _recall,
    _send,
)

pytestmark = pytest.mark.w0_web


async def test_archive_reconnect_and_cutover_into_stock_dispatch(logged_in, monkeypatch):
    env = logged_in
    actions, inputs, processed = [], [], []
    provider = FastAPI()
    unknown = False
    disable_while_generating = False
    change_account = False
    http_account = RECEIVER

    @provider.post("/{action}")
    async def adapter(action: str, request: Request):
        actions.append((action, await request.json()))
        data = {"user_id": http_account} if action == "get_login_info" else {"message_id": 990011}
        if action == "send_group_msg" and unknown:
            data = {}
        return {"retcode": 0, "status": "ok", "data": data}

    async def debug(enabled):
        draft = await env.client.put("/v1/settings/draft", json={"dialogue": {
            "direct_inbound_debug": enabled, "group_mention_requires_reply": False,
            "group_attention_deferred": False}})
        assert draft.status_code == 200
        assert (await env.client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})).status_code == 200

    await debug(True)
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk

    async def counted(*args, **kwargs):
        nonlocal http_account
        inputs.append(str(kwargs.get("messages", "")))
        if change_account:
            http_account = "9912345"
            assert await connector.verified_recovery_receiver(refresh=True) is None
        if disable_while_generating:
            env.app.state.settings = replace(env.app.state.settings, onebot_group_pilot="")
        from tests.integration.test_reply_failure_diagnosis import _is_choice_call

        answer = json.dumps({"respond": False, "reason": "听到了但这句不接", "length": "normal"}) if _is_choice_call(
            kwargs["messages"]) else "收到了"
        yield ModelChunk(delta=answer), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text=answer)

    monkeypatch.setattr(env.app.state.router, "stream", counted)
    async with _real_http(provider) as http:
        connector = OneBotV11Connector(OneBotConfig(api_base=str(http.base_url), secret=SECRET,
                                       self_id=RECEIVER, instance_id="onebot-synthetic"), http=http)
        env.app.state.onebot_connector = connector
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset({"default"}))
        assert await _bind(env, 0) == 1
        old = _message("000441", f"[CQ:at,qq={RECEIVER}]old-secret-archive")
        assert (await _send(env.client, old)).json()["status"] == "saved"
        assert (await _send(env.client, _recall(445))).json()["status"] == "withdrawn"
        from ling.kernel.onebot_recovery import drain

        await drain(env.app)
        rotate = await env.client.put("/v1/onebot/instances/default/recovery/binding", json={
            "expected_epoch": 1, "rotate_generation": True})
        assert rotate.json().get("epoch") == 2
        async with session_scope() as db:
            legacy = Window(id="old_unverified_window", actor_id="actor_ling", persona_id="persona_ling",
                            subject_id=env.subject_id, title=f"onebot-synthetic:group:{GROUP}",
                            channel="onebot", visibility="group_scope", origin_status="unknown")
            db.add(legacy)
            await db.flush()
            from ling.domains.conversation.service import ConversationService
            from ling.infra.models import IdempotencyKey
            from ling.infra.platform_messages import PLATFORM_MESSAGE_ID_SCOPE

            await ConversationService(db).claim_event(scope="connector:onebot:default:recall",
                                                      key="onebot-synthetic:recall:00447")
            db.add(IdempotencyKey(id="test_local_map", scope=PLATFORM_MESSAGE_ID_SCOPE,
                                  key="old_secret_message", result_ref="00448"))
            db.add(Message(id="old_secret_message", window_id=legacy.id, role="user", state="completed",
                           sequence=1, text="old-secret-legacy"))
        env.app.state.settings = replace(env.app.state.settings,
            onebot_group_pilot=f"default/{RECEIVER}/{GROUP}/{int(time.time())-3}")
        server = OneBotWsServer(host="127.0.0.1", port=0, token="test-ws", app=env.app,
                                connector=connector, trusted_instance_key=("onebot", "default"))
        handle = server.handle_raw

        async def observed(*args, **kwargs):
            result = await handle(*args, **kwargs)
            processed.append(result)
            return result

        async def event(socket, mid, words=None):
            if words is None:
                words = f"[CQ:at,qq={RECEIVER}]今天下午开会吗？"
            n = len(processed)
            await socket.send(json.dumps({**_message(mid, words), "time": int(time.time())}))
            async with asyncio.timeout(12):
                while len(processed) == n:
                    await asyncio.sleep(.01)
            return processed[-1]

        monkeypatch.setattr(server, "handle_raw", observed)
        await server.start()
        try:
            url = f"ws://127.0.0.1:{server._server.sockets[0].getsockname()[1]}"
            headers = {"Authorization": "Bearer test-ws", "X-Self-ID": RECEIVER}
            async with websockets.connect(url, additional_headers=headers) as socket:
                assert (await event(socket, 441))["duplicate"]
            async with websockets.connect(url, additional_headers=headers) as socket:
                assert (await event(socket, "0445"))["duplicate"]
                assert (await event(socket, 441))["duplicate"]
                for mid, msg in [(450, "hello everyone"), (451, "[CQ:at,qq=98888]hi")]:
                    assert (await event(socket, mid, msg))["status"] == "saved"
                assert (await event(socket, 447))["duplicate"]
                assert (await event(socket, 448))["duplicate"]
                assert not inputs
                logins = sum(a == "get_login_info" for a, _ in actions)
                for mid in (442, 443):
                    got = await event(socket, mid)
                    assert got.get("delivered") is True, got
                    assert (await event(socket, f"0{mid}"))["duplicate"]
                assert len(inputs) >= 2 and "old-secret" not in "".join(inputs)
                assert sum(a == "get_login_info" for a, _ in actions) == logins
                sends = [data for a, data in actions if a == "send_group_msg"]
                assert len(sends) == 2 and all(str(s["group_id"]) == str(GROUP) for s in sends)
                assert not any(a == "send_private_msg" for a, _ in actions)
                async with session_scope() as db:
                    turns = list((await db.scalars(select(Turn))).all())
                    assert len(turns) == 2 and turns[0].window_id == turns[1].window_id
                    window = await db.get(Window, turns[0].window_id)
                    assert window.origin_status == "known" and window.origin_instance_id == "default"
                    assert window.platform_reference == window_target("default", RECEIVER, str(GROUP))
                # Uncertain receipt is neither success nor permission to send again.
                unknown = True
                before = sum(a == "send_group_msg" for a, _ in actions)
                result = await event(socket, 461)
                assert result["delivered"] is False and "未确认" in result["reason"], result
                assert (await event(socket, 461))["duplicate"]
                assert sum(a == "send_group_msg" for a, _ in actions) == before + 1
                unknown = False

                await debug(False)
                result = await event(socket, 462)
                assert result["decision"] == "silence" and not result["delivered"], result
                await debug(True)
                before = sum(a == "send_group_msg" for a, _ in actions)
                change_account = True
                result = await event(socket, 466)
                assert not result["delivered"] and sum(a == "send_group_msg" for a, _ in actions) == before
            # Restoring the HTTP account does not reauthorize the stale socket.
            # Reconnect (fresh proof), then roll back the group setting during generation.
            change_account = False
            http_account = RECEIVER
            async with websockets.connect(url, additional_headers=headers) as socket:
                disable_while_generating = True
                result = await event(socket, 463)
                assert not result["delivered"], result
                assert (await event(socket, 464))["status"] == "saved"
                assert sum(a == "send_group_msg" for a, _ in actions) == before
        finally:
            await server.stop()
