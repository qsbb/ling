"""普通群消息从受信入站到后台查看、发言、平台确认。"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    OneBotEffectAttempt,
    OneBotRecoveryInput,
    OneBotRecoveryReceiver,
    Window,
)
from ling.infra.platform_messages import ONEBOT_VIEW_SOURCE_SCOPE
from ling.kernel.onebot_group_pilot import current_worker_source
from ling.kernel.onebot_intake import socket_server, synchronize
from tests.integration.test_onebot_ipc import ACCOUNT, INSTANCE, _live, _peer
from tests.integration.test_onebot_recovery import GROUP, _message
from tests.integration.test_phone_attention import LOOK
from tests.integration.test_tools_turn_wiring import _bind_model, _draft, _publish
from tests.integration.test_tools_turn_wiring import endpoint as endpoint  # noqa: F401

pytestmark = pytest.mark.w0_web
TOKEN = "local-group-fixture"


@pytest.fixture
async def group_peer(logged_in, endpoint, unused_tcp_port, monkeypatch):
    env = logged_in
    await _bind_model(env, enabled=False)
    await _publish(env, await _draft(env, {
        "test_mode": False,
        "profiles": [
            {"profile": role, "provider_id": "fixture", "model_id": "fixture-chat"}
            for role in ("life.action", "dialogue.fast", "dialogue.group", "memory.extract")
        ],
        "dialogue": {"group_attention_deferred": True, "group_reply_delivery_enabled": True,
                     "inbound_merge_enabled": False, "direct_inbound_debug": False},
    }))
    endpoint.script.extend([LOOK, ({"content": "<<<REPLY>>>我也看过这本书。<<<REPLY/>>>"}, "stop"),
                            ({"content": "{}"}, "stop")])
    env.settings = env.app.state.settings = replace(env.settings, onebot_recovery_instances=frozenset({INSTANCE}))
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    async with _live(env, unused_tcp_port, token=TOKEN) as (connector, _):
        result = await env.client.put(f"/v1/onebot/instances/{INSTANCE}/recovery/binding", json={"expected_epoch": 0})
        assert result.status_code == 200
    async with session_scope() as db:
        receiver = await db.get(OneBotRecoveryReceiver, (env.settings.actor_id, INSTANCE))
        receiver.intake_enabled = receiver.intake_live = True
        receiver.intake_revision = 2
    env.settings = env.app.state.settings = replace(env.settings, onebot_recovery_instances=frozenset())
    await synchronize(env.settings, "worker")
    await synchronize(env.settings, getattr(env.app.state, "onebot_intake_node", "api"), env.app)
    server = socket_server(env.app, INSTANCE)
    accepted = asyncio.Queue()
    original = server.handle_raw

    async def observe(*args, **kwargs):
        result = await original(*args, **kwargs)
        accepted.put_nowait(result["decision"])
        return result

    monkeypatch.setattr(server, "handle_raw", observe)

    @asynccontextmanager
    async def connection():
        async with asyncio.timeout(5):
            while server.clients or connector.ws_transport.ready:
                await asyncio.sleep(0.01)
        async with _peer(connector, unused_tcp_port, token=TOKEN) as (socket, frames):
            async with asyncio.timeout(5):
                while not server.verified_since:
                    await asyncio.sleep(0.01)
            await synchronize(env.settings, "worker")
            await synchronize(env.settings, env.app.state.onebot_intake_node, env.app)
            # OneBot 的事件时间只有秒精度，确保消息严格晚于连接建立。
            await asyncio.sleep(int(time.time()) + 1 - time.time())

            async def receive(mid):
                event = _message(mid, f"大家有看过第{mid}页吗", account=ACCOUNT)
                await socket.send(json.dumps(event | {"time": int(time.time())}))
                assert await asyncio.wait_for(accepted.get(), timeout=6) == "deferred_attention"
                async with session_scope() as db:
                    receipt = await db.scalar(select(OneBotRecoveryInput).where(
                        OneBotRecoveryInput.platform_id == str(mid),
                    ))
                    assert receipt.status == "ordinary_claimed"
                    return receipt.message_id

            yield receive, frames

    return connection


@pytest.mark.parametrize("proof", ["valid", "other_account", "other_event", "missing", "binding_changed"])
async def test_pilot_delivery_requires_exact_receiving_account_and_event(group_peer, proof):
    async with group_peer() as (receive, frames):
        mid = await receive(1011)
        async with session_scope() as db:
            message = await db.get(Message, mid)
            window = await db.get(Window, message.window_id)
            assert window.platform_account_ref is None and await current_worker_source(db, window, mid)
            row = await db.scalar(select(IdempotencyKey).where(
                IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE, IdempotencyKey.key == mid,
            ))
            assert row.result_ref.startswith(f"{ACCOUNT}:1011:")
            if proof == "other_account":
                row.result_ref = row.result_ref.replace(ACCOUNT, "100200301", 1)
            elif proof == "other_event":
                row.result_ref = row.result_ref.replace(":1011:", ":1012:", 1)
            elif proof == "missing":
                await db.delete(row)
            elif proof == "binding_changed":
                window.platform_account_ref = "100200301"
        await worker.handle_attention_tick({})
        sent = [frame for frame in frames if frame["action"] == "send_group_msg"]
        async with session_scope() as db:
            attempts = list(await db.scalars(select(OneBotEffectAttempt.state)))
            receipts = list(await db.scalars(select(DeliveryReceiptRow.state)))
            if proof == "valid":
                assert attempts == ["confirmed"] and receipts == ["delivered"]
                assert len(sent) == 1 and str(sent[0]["params"]["group_id"]) == str(GROUP)
                assert (await db.get(Message, mid)).handled_as == "replied"
            else:
                assert not sent and not attempts and "delivered" not in receipts
