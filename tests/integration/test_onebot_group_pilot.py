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


async def test_archive_reconnect_and_multiple_groups_use_stock_dispatch(logged_in, monkeypatch):
    env = logged_in
    actions, inputs, processed = [], [], []
    provider = FastAPI()
    unknown = False
    respond = True
    choices = []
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
            "group_reply_delivery_enabled": True,
            "direct_inbound_debug": enabled, "group_mention_requires_reply": False,
            "group_attention_deferred": not enabled}})
        assert draft.status_code == 200
        assert (await env.client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})).status_code == 200

    await debug(True)
    from ling.models.router import StreamOutcome
    from ling.ports.model import ModelChunk

    async def counted(*args, **kwargs):
        nonlocal http_account
        inputs.append(str(kwargs.get("messages", "")))
        choosing = kwargs["profile"] == "dialogue.group"
        if choosing:
            choices.append(respond)
        if not choosing and change_account:
            http_account = "9912345"
            # Silent account switch: only the actual sending boundary can observe it.
        if not choosing and disable_while_generating:
            env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        answer = json.dumps({"respond": respond, "reason": "测试选择", "length": "normal"}) if choosing else "收到了"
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
        server = OneBotWsServer(host="127.0.0.1", port=0, token="test-ws", app=env.app,
                                connector=connector, trusted_instance_key=("onebot", "default"))
        handle = server.handle_raw

        async def observed(*args, **kwargs):
            result = await handle(*args, **kwargs)
            processed.append(result)
            return result

        async def event(socket, mid, words=None, group=GROUP):
            if words is None:
                words = f"[CQ:at,qq={RECEIVER}]今天下午开会吗？"
            n = len(processed)
            await socket.send(json.dumps({**_message(mid, words), "time": int(time.time()), "group_id": group}))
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
                assert (await event(socket, 447))["duplicate"]
                assert (await event(socket, 448))["duplicate"]
                assert not inputs
                logins = sum(a == "get_login_info" for a, _ in actions)
                other = GROUP + 1
                for mid, group in ((442, GROUP), (443, other)):
                    got = await event(socket, mid, group=group)
                    assert got.get("delivered") is True, got
                    from ling.kernel.onebot_recovery import _account_digest

                    def status(account, epoch=2):
                        return server.recovery_status(scope=(env.app.state.settings.actor_id, "default"),
                                                      epoch=epoch, account_digest=_account_digest(account))
                    assert status(RECEIVER)["normal_group_verified"] is True
                    assert status(RECEIVER)["current_binding"]["last_group_frame_at"]
                    assert status("100200300")["normal_group_verified"] is False
                    assert status(RECEIVER, 3)["normal_group_verified"] is False
                    assert (await event(socket, f"0{mid}", group=group))["duplicate"]
                assert len(inputs) >= 2 and "old-secret" not in "".join(inputs)
                # Each of the two sends revalidates, duplicates do not contact the sender.
                assert sum(a == "get_login_info" for a, _ in actions) == logins + 2
                sends = [data for a, data in actions if a == "send_group_msg"]
                assert len(sends) == 2 and {str(s["group_id"]) for s in sends} == {str(GROUP), str(other)}
                assert not any(a == "send_private_msg" for a, _ in actions)
                async with session_scope() as db:
                    turns = list((await db.scalars(select(Turn))).all())
                    assert len(turns) == 2 and turns[0].window_id != turns[1].window_id
                    windows = [await db.get(Window, turn.window_id) for turn in turns]
                    assert all(w.origin_status == "known" and w.origin_instance_id == "default" for w in windows)
                    assert {w.platform_reference for w in windows} == {
                        f"onebot-synthetic:group:{GROUP}", f"onebot-synthetic:group:{other}",
                    }
                assert choices == [True, True]
                respond = False
                ordinary = await event(socket, 450, "hello everyone", group=other)
                assert ordinary["decision"] == "silence" and choices == [True, True, False]
                assert ordinary["accepted"] and "pilot_claim" not in ordinary and ordinary.get("status") != "saved", ordinary
                # Existing permissions can still restrict a real @ in a different group.
                prior_settings = env.app.state.settings
                env.app.state.settings = replace(prior_settings, access_mode="whitelist",
                                                 access_list=frozenset(), access_groups=frozenset({str(GROUP)}))
                restricted = await event(socket, 452, group=other)
                assert restricted["accepted"] and not restricted.get("delivered"), restricted
                assert restricted["decision"] == "deferred_attention", restricted
                env.app.state.settings = prior_settings
                # Uncertain receipt is neither success nor permission to send again.
                respond = True
                unknown = True
                before = sum(a == "send_group_msg" for a, _ in actions)
                result = await event(socket, 461)
                assert result["delivered"] is False and "未确认" in result["reason"], result
                assert (await event(socket, 461))["duplicate"]
                assert sum(a == "send_group_msg" for a, _ in actions) == before + 1
                unknown = False

                respond = False
                await debug(False)
                result = await event(socket, 462)
                assert result["decision"] == "silence" and not result["delivered"], result
                ambient = await event(socket, 465, "another ordinary group message", group=other)
                assert ambient["accepted"] and ambient["decision"] == "deferred_attention", ambient
                from ling.infra.models import OneBotRecoveryInput, OneBotRecoveryReceiver
                from ling.kernel.onebot_group_pilot import current_worker_source

                async with session_scope() as db:
                    receipt = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.platform_id == "465"))
                    message = await db.get(Message, receipt.message_id)
                    window = await db.get(Window, message.window_id)
                    assert message.attention_state == "unseen"
                    assert message.platform_mentions == []
                    addressed = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.platform_id == "462"))
                    assert addressed is not None and addressed.message_id is not None
                    assert (await db.get(Message, addressed.message_id)).platform_mentions == [RECEIVER]
                    assert await current_worker_source(db, window, message.id)
                    assert not await current_worker_source(db, window, "different-message")
                    binding = await db.get(OneBotRecoveryReceiver, (env.settings.actor_id, "default"))
                    binding.epoch += 1
                    await db.flush()
                    assert not await current_worker_source(db, window, message.id)
                    await db.rollback()
                respond = True
                await debug(True)
                before = sum(a == "send_group_msg" for a, _ in actions)
                change_account = True
                result = await event(socket, 466)
                assert not result["delivered"] and sum(a == "send_group_msg" for a, _ in actions) == before
            # Restoring the HTTP account does not reauthorize the stale socket.
            # Reconnect (fresh proof), then pause the connector during generation.
            change_account = False
            http_account = RECEIVER
            async with websockets.connect(url, additional_headers=headers) as socket:
                disable_while_generating = True
                result = await event(socket, 463)
                assert not result["delivered"], result
                assert (await event(socket, 464))["reason"] == "bound_group_intake_paused"
                assert sum(a == "send_group_msg" for a, _ in actions) == before
        finally:
            await server.stop()
