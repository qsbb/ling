"""普通群消息从受信入站到后台查看、发言、平台确认。"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta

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
    Operation,
    Window,
    utcnow,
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


@pytest.mark.parametrize(("backlog", "look"), [(1, True), (20, True), (2, False)])
async def test_new_notification_can_pass_pre_connection_unread(group_peer, endpoint, backlog, look):
    async with group_peer() as (receive, _):
        previous = [await receive(2100 + offset) for offset in range(backlog)]
    async with group_peer() as (receive, frames):
        new = await receive(2400)
        async with session_scope() as db:
            window = await db.get(Window, (await db.get(Message, new)).window_id)
            assert not await current_worker_source(db, window, previous[0])
            assert await current_worker_source(db, window, new)
            for mid in previous[:max(0, backlog - 16)]:
                (await db.get(Message, mid)).created_at = utcnow() - timedelta(hours=7)
            if not look:
                seen = utcnow() - timedelta(minutes=1)
                (await db.get(Message, previous[0])).seen_at = seen
                endpoint.script[0] = ({"content": '{"action":"leave"}'}, "stop")
        await worker.handle_attention_tick({})
        assert len([f for f in frames if f["action"] == "send_group_msg"]) == int(look)
        notifications = json.loads(endpoint.requests[0]["messages"][1]["content"])["群通知"]
        assert [item["未读条数"] for item in notifications] == [1]
        async with session_scope() as db:
            current = await db.get(Message, new)
            assert current.handled_as == ("replied" if look else None)
            assert current.attention_state == ("seen" if look else "unseen")
            # 打开新消息后可以看见历史。旧消息只能做上下文，不能成为本次回复目标。
            from tests.integration.test_qq_group_picture_context import _screen

            shown = {item["message_id"] for item in _screen(endpoint.requests[1]["messages"])} if look else set()
            if look:
                assert "2400" in shown
                assert await db.scalar(select(Operation.payload["attention_source_id"].as_string()).where(
                    Operation.payload["source"].as_string() == "attention.tick",
                )) == new
            for offset, mid in enumerate(previous):
                old = await db.get(Message, mid)
                assert old.handled_as == "missed" and old.turn_id is None
                if not look and offset == 0:
                    assert old.attention_state == "seen" and old.seen_at == seen
                else:
                    assert old.attention_state == "missed"
                    assert (old.seen_at is not None) == (str(2100 + offset) in shown)


@pytest.mark.parametrize("condition", ["offline", "missing_receipt", "direct", "followup"])
async def test_reconnect_does_not_consume_unproven_or_reserved_messages(group_peer, logged_in, condition):
    from ling.kernel.onebot_group_pilot import retire_previous_connection

    async with group_peer() as (receive, _):
        mid = await receive(2510)
    async with group_peer(), session_scope() as db:
        message = await db.get(Message, mid)
        window = await db.get(Window, message.window_id)
        assert not await current_worker_source(db, window, mid)
        if condition == "offline":
            receiver = await db.get(OneBotRecoveryReceiver, (window.actor_id, INSTANCE))
            receiver.intake_live = False
        elif condition == "missing_receipt":
            receipt = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.message_id == mid))
            receipt.message_id = None
        else:
            message.handled_reason = "group_direct:fixture" if condition == "direct" else "after_group_reply:fixture"
        await db.flush()
        await retire_previous_connection(db, window, logged_in.settings)
        await db.refresh(message)
        assert message.attention_state == "unseen" and message.seen_at is None and message.handled_as is None


async def test_uncertain_group_receipt_rechecks_source_without_resending(group_peer, logged_in):
    from ling.capabilities.onebot_ipc_wire import Rejected
    from ling.kernel.onebot_ipc_actions import _query

    async with group_peer() as (receive, frames):
        mid = await receive(2701)
        await worker.handle_attention_tick({})
        async with session_scope() as db:
            receipt = (await db.scalars(select(DeliveryReceiptRow))).one()
            assert receipt.state == "delivered"
            operation = await db.get(Operation, receipt.operation_id)
            assert operation.payload["attention_source_id"] == mid
            # 仅在隔离库模拟投递结果待确认。查询必须使用原群和原平台消息编号。
            operation.state = receipt.state = "uncertain"
            route = {
                "actor": logged_in.settings.actor_id, "instance": INSTANCE,
                "namespace": operation.payload["instance"], "account": ACCOUNT,
            }
        check = await _query(logged_in.settings, route, operation.id)
        assert check.is_group and check.window_ref == operation.payload["window_ref"]
        assert check.platform_message_id == "42"
        async with session_scope() as db:
            proof = await db.scalar(select(IdempotencyKey).where(
                IdempotencyKey.key == mid, IdempotencyKey.scope == ONEBOT_VIEW_SOURCE_SCOPE,
            ))
            await db.delete(proof)
        with pytest.raises(Rejected):
            await _query(logged_in.settings, route, operation.id)
        assert len([frame for frame in frames if frame["action"] == "send_group_msg"]) == 1


@pytest.mark.parametrize("sibling", [False, True])
@pytest.mark.parametrize("fail_backup", [False, True])
async def test_reconnect_with_action_model_outage(group_peer, logged_in, endpoint, monkeypatch, fail_backup, sibling):
    """完整复现新连接、旧积压、空账号窗口和上游 500 同时发生。"""
    from functools import partial
    from types import SimpleNamespace

    import httpx

    from ling.models import openai_compatible
    from tests.integration.test_speech_routes import read, save

    client = logged_in.client
    await save(client, await read(client), model_routing={
        "default_model": {
            "provider_id": "fixture", "model_id": "main",
            "fallback_provider_id": "fixture", "fallback_model_id": "backup",
        },
        "scenes": {"message": {"provider_id": "fixture", "model_id": "fixture-chat"}},
    }, profiles=[{"profile": "life.action", "mode": "default"}])
    calls = []

    def response(request):
        body = json.loads(request.content)
        if body["model"] in {"main", "backup"} and "群通知" in body["messages"][0]["content"]:
            notice = json.loads(body["messages"][-1]["content"])
            assert notice["群通知"] and notice["可选设备"]
            calls.append(body["model"])
            if fail_backup or body["model"] == "main":
                return httpx.Response(500, text="fixture unavailable")
        return endpoint.handle(request)

    mock = partial(httpx.AsyncClient, transport=httpx.MockTransport(response))
    monkeypatch.setattr(openai_compatible, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": mock})))
    async with group_peer() as (receive, _):
        previous = [await receive(3000 + n) for n in range(20)]
    async with group_peer() as (receive, frames):
        new = await receive(3100)
        if sibling:
            # A regular account window now shares the pilot's reference. Only
            # the pilot has the original receipt and the new message.
            async with session_scope() as db:
                target = await db.get_one(Window, (await db.get_one(Message, new)).window_id)
                db.add(Window(
                    id="parallel-window", actor_id=target.actor_id, persona_id=target.persona_id,
                    subject_id=target.subject_id, visibility=target.visibility, channel=target.channel,
                    origin_status="known", origin_scope="onebot", origin_instance_id=INSTANCE,
                    platform_account_ref=ACCOUNT, connector_window_ref=target.connector_window_ref,
                ))
        await worker.handle_attention_tick({})
        await worker.handle_attention_tick({})
        assert calls == ["main", "backup"]
        async with session_scope() as db:
            message = await db.get(Message, new)
            assert (await db.get(Window, message.window_id)).platform_account_ref is None
            states = list(await db.scalars(select(Message.handled_as).where(Message.id.in_(previous))))
            assert states == ["missed"] * len(previous)
            sent = [f for f in frames if f["action"] == "send_group_msg"]
            receipts = list(await db.scalars(select(DeliveryReceiptRow.state)))
            if fail_backup:
                assert not sent and not receipts
                assert message.attention_state == "unseen" and message.seen_at is None
            else:
                assert message.handled_as == "replied" and receipts == ["delivered"]
                assert len(sent) == 1 and str(sent[0]["params"]["group_id"]) == str(GROUP)
                op = (await db.scalars(select(Operation).join(
                    DeliveryReceiptRow, DeliveryReceiptRow.operation_id == Operation.id,
                ))).one()
                assert op.payload["attention_source_id"] == new
            if sibling:
                assert not await db.scalar(select(Message.id).where(Message.window_id == "parallel-window"))
