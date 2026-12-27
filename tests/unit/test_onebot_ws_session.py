"""Exercise the public connector over real loopback sockets, with no HTTP action server."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
import websockets
from connectors.onebot import business
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.onebot.ws_client import OneBotWsClient
from connectors.onebot.ws_server import OneBotWsServer
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ling.api.routes.onebot import router
from ling.contracts.v1 import DeliveryState
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

ACCOUNT = "100200300"
EVENT = {"post_type": "message", "self_id": ACCOUNT, "message_type": "private", "message": "在吗"}
MSG = OutboundMessage(operation_id="op_1", window_ref="daily:private:111222333", is_group=False, text="在")


async def _receive(peer):
    return json.loads(await asyncio.wait_for(peer.recv(), 2))


async def _answer(peer, frame, data, **extra):
    await peer.send(json.dumps({"echo": frame["echo"], "status": "ok", "retcode": 0, "data": data, **extra}))


def _no_http(request):
    pytest.fail("单连接不得调用 HTTP API")


def _connector(**kwargs):
    cfg = dict(transport="reverse_ws", self_id=ACCOUNT, timeout_seconds=2, instance_id="daily")
    return OneBotV11Connector(OneBotConfig(**{**cfg, **kwargs}),
                               http=httpx.AsyncClient(transport=httpx.MockTransport(_no_http)))


@asynccontextmanager
async def _reverse(**config):
    connector = _connector(**config)
    server = OneBotWsServer(host="127.0.0.1", port=0, app=SimpleNamespace(), connector=connector)
    await server.start()
    url = f"ws://127.0.0.1:{server._server.sockets[0].getsockname()[1]}"
    try:
        async with websockets.connect(url, proxy=None) as peer:
            request = await _receive(peer)
            assert request["action"] == "get_login_info"
            await _answer(peer, request, {"user_id": int(ACCOUNT)})
            if config.get("self_id", ACCOUNT) == ACCOUNT:
                await asyncio.wait_for(server.transport.verified.wait(), 2)
            yield connector, server, peer, url
    finally:
        await server.stop()


async def test_inbound_can_await_actions_and_out_of_order_replies(monkeypatch):
    from ling.kernel import inbound_intake

    receipt = asyncio.get_running_loop().create_future()
    seen = []

    async def process(app, connector, payload, **kwargs):
        seen.append(payload)
        receipt.set_result(await connector.send(MSG))
        return {"accepted": True}

    monkeypatch.setattr(inbound_intake, "process_inbound_payload", process)
    async with _reverse() as (connector, server, peer, _):
        await peer.send(json.dumps(EVENT))
        first = await _receive(peer)
        assert first["action"] == "send_private_msg"
        read = asyncio.create_task(connector._call("get_friend_list", {}))
        second = await _receive(peer)
        assert first["echo"] != second["echo"]
        await _answer(peer, first, {"message_id": 12}, echo="unknown")
        await _answer(peer, first, {"message_id": 13}, post_type="message")
        await _answer(peer, second, [{"user_id": 123}])
        assert await read == [{"user_id": 123}]
        assert not receipt.done()
        await _answer(peer, first, {"message_id": 14})
        result = await asyncio.wait_for(receipt, 2)
        assert result.state == DeliveryState.delivered and result.platform_message_id == "14"
        assert seen == [EVENT]
        status = server.transport.status()
        assert status["inbound"]["last_private_at"]
        assert status["actions"]["last_confirmed_send_at"]


@pytest.mark.parametrize(("extra", "kind"), [
    ({"stream": "stream-action"}, ChannelErrorKind.uncertain),
    ({"stream": "unknown"}, ChannelErrorKind.uncertain),
    ({"stream": None}, ChannelErrorKind.uncertain),
    ({"stream": "normal-action", "action": "get_msg"}, ChannelErrorKind.uncertain),
    ({"stream": "normal-action", "data": {}}, ChannelErrorKind.uncertain),
    ({"status": "async", "retcode": 1}, ChannelErrorKind.uncertain),
    ({"retcode": False}, ChannelErrorKind.uncertain),
    ({"retcode": 1404, "status": "failed"}, ChannelErrorKind.unsupported),
    ({"retcode": 1400, "status": "failed"}, ChannelErrorKind.rejected),
    ({"retcode": 1200, "status": "failed"}, ChannelErrorKind.uncertain),
    ({"retcode": 200, "status": "failed"}, ChannelErrorKind.uncertain),
    ({"data": {"message_id": True}}, ChannelErrorKind.uncertain),
    ({"data": {}}, ChannelErrorKind.uncertain),
])
async def test_send_requires_an_actual_receipt(extra, kind):
    async with _reverse() as (connector, server, peer, _):
        pending = asyncio.create_task(connector.send(MSG))
        frame = await _receive(peer)
        await _answer(peer, frame, extra.get("data", {"message_id": 12}),
                      **{k: v for k, v in extra.items() if k != "data"})
        with pytest.raises(ChannelError) as failure:
            await pending
        assert failure.value.kind == kind
        assert not server.transport.status()["actions"]["last_confirmed_send_at"]


async def test_duplicate_socket_wrong_account_and_disconnect():
    async with _reverse() as (connector, server, peer, url):
        key = server.transport.connection_id
        async with websockets.connect(url, proxy=None) as other:
            await asyncio.wait_for(other.wait_closed(), 2)
            assert other.close_code == 1008
        assert key == server.transport.connection_id
        pending = asyncio.create_task(connector.send(MSG))
        await _receive(peer)
        await peer.close()
        with pytest.raises(ChannelError) as failure:
            await pending
        assert failure.value.kind == ChannelErrorKind.uncertain
        assert not server.transport.ready
        with pytest.raises(ChannelError) as failure:
            await connector.send(MSG)
        assert failure.value.kind == ChannelErrorKind.unreachable


@pytest.mark.parametrize("account", [None, "12345"])
async def test_unconfirmed_or_mismatched_account_is_never_active(account):
    async with _reverse(self_id=account) as (connector, server, peer, _):
        async with asyncio.timeout(2):
            while server.transport.phase == "verifying" or server.transport.phase == "listening":
                await asyncio.sleep(0.01)
        assert server.transport.phase == ("blocked" if account else "awaiting_owner")
        if not account:
            assert server.transport.status()["account_id"] == ACCOUNT
            await peer.send(json.dumps(EVENT))
        with pytest.raises(ChannelError):
            await connector.send(MSG)
        assert server.received == 0


async def test_cancelled_and_timed_out_calls_never_own_later_replies():
    async with _reverse() as (_, server, peer, _):
        transport = server.transport
        task = asyncio.create_task(transport.call("send_group_msg", {}, timeout=0.1))
        frame = await _receive(peer)
        with pytest.raises(ChannelError) as failure:
            await task
        assert failure.value.kind == ChannelErrorKind.uncertain
        read = asyncio.create_task(transport.call("get_version_info", {}, timeout=2))
        cancelled = await _receive(peer)
        read.cancel()
        with pytest.raises(asyncio.CancelledError):
            await read
        assert not transport.current.pending
        read = asyncio.create_task(transport.call("get_version_info", {}, timeout=2))
        current = await _receive(peer)
        for old in (frame, cancelled):
            await _answer(peer, old, {"message_id": 1})
        await _answer(peer, current, {"version": "1"})
        assert (await read)["data"] == {"version": "1"}
        assert not transport.status()["actions"]["last_confirmed_send_at"]


async def test_each_upload_frame_is_one_receipt_and_cannot_complete_another_call():
    async with _reverse() as (connector, _, peer, _):
        for state in ("chunk_received", "file_complete"):
            pending = asyncio.create_task(connector._call("upload_file_stream", {"stream_id": "example"}))
            frame = await _receive(peer)
            await _answer(peer, frame, {"status": state, "stream_id": "example"}, stream="stream-action")
            assert await pending == {"status": state, "stream_id": "example"}
        unrelated = asyncio.create_task(connector._call("get_msg", {"message_id": 12}))
        await _answer(peer, await _receive(peer), {}, stream="stream-action")
        with pytest.raises(ChannelError):
            await unrelated


async def test_stream_receipt_validates_sequence_and_concurrent_call():
    async with _reverse() as (connector, _, peer, _):
        for index in (1, 0):
            token = business.bounded_business.set(True)
            try:
                pending = asyncio.create_task(connector._call("download_file_stream", {}))
            finally:
                business.bounded_business.reset(token)
            frame = await _receive(peer)
            await _answer(peer, frame, {"data_type": "file_info", "file_size": 1}, stream="stream-action")
            read = asyncio.create_task(connector._call("get_msg", {"message_id": 1}))
            await _answer(peer, await _receive(peer), {"message_id": 1}, stream="normal-action")
            assert await read == {"message_id": 1}
            assert not pending.done()
            await _answer(peer, frame, {"data_type": "file_chunk", "index": index,
                                        "size": 1, "data": "YQ=="}, stream="stream-action")
            await _answer(peer, frame, {"data_type": "file_complete", "total_chunks": 1,
                                        "total_bytes": 1}, stream="stream-action")
            if index:
                with pytest.raises(ChannelError):
                    await pending
            else:
                assert (await pending)["file_size"] == 1


async def test_forward_ws_uses_client_token_and_universal_socket():
    async def napcat(peer):
        assert peer.request.headers["Authorization"] == "Bearer test"
        await _answer(peer, await _receive(peer), {"user_id": ACCOUNT})
        request = await _receive(peer)
        assert request["action"] == "send_private_msg"
        await _answer(peer, request, {"message_id": -18})
        await peer.wait_closed()

    async with websockets.serve(napcat, "127.0.0.1", 0) as server:
        connector = _connector(transport="forward_ws", ws_client_token="test")
        client = OneBotWsClient(url=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                                app=SimpleNamespace(), connector=connector)
        client.start()
        try:
            await asyncio.wait_for(client.transport.verified.wait(), 2)
            assert (await connector.send(MSG)).platform_message_id == "-18"
            assert not await connector.verify_inbound({"x-self-id": ACCOUNT}, b"{}", peer="127.0.0.1")
        finally:
            await client.stop()


def test_shared_ws_has_one_instance_and_no_http_post():
    app = FastAPI()
    app.include_router(router)
    connector = _connector()
    server = OneBotWsServer(host="", port=0, shared=True, token="test", app=app, connector=connector)
    app.state.connector_runtime = SimpleNamespace(
        components=lambda scope, name: {"onebot_ws_server": server} if name == "daily" else {},
        connector=lambda scope, name: connector if name == "daily" else None,
    )
    path = "/v1/onebot/instances/daily/ws"
    auth = {"Authorization": "Bearer test"}
    with TestClient(app) as client:
        for addr, headers in [(path, {}), (path + "?access_token=test", {}),
                              (path.replace("daily", "other"), auth)]:
            with pytest.raises(WebSocketDisconnect), client.websocket_connect(addr, headers=headers):
                pytest.fail("未授权连接不得建立")
        with client.websocket_connect(path, headers=auth) as peer:
            login = peer.receive_json()
            assert login["action"] == "get_login_info"
            peer.send_json({"status": "ok", "retcode": 0, "echo": login["echo"],
                            "data": {"user_id": ACCOUNT}})
            assert client.portal.call(asyncio.wait_for, server.transport.verified.wait(), 2)
            task = client.portal.start_task_soon(connector.send, MSG)
            send = peer.receive_json()
            peer.send_json({"status": "ok", "retcode": 0, "echo": send["echo"],
                            "data": {"message_id": 4}})
            assert task.result(timeout=2).platform_message_id == "4"
        assert not server.transport.ready



@pytest.mark.parametrize("is_group", [True, False, None])
async def test_receipt_must_prove_sender_destination_and_content(is_group):
    from datetime import UTC, datetime

    from ling.ports.channel import ReceiptQuery, delivery_text_digest

    async with _reverse() as (connector, _, peer, _):
        now = datetime.now(UTC)
        # Make explicit scope contradict the legacy inference.
        marker = "private" if is_group else "group"
        group = is_group is not False
        query = ReceiptQuery(operation_id="op", platform_message_id="45", is_group=is_group,
                             window_ref=f"daily:{marker}:123", sent_at=now, text_digest=delivery_text_digest("在"))
        target = "group_id" if group else "target_id"
        valid = {"sender": {"user_id": ACCOUNT}, "message_id": 45, "time": int(now.timestamp()),
                 "message_type": "group" if group else "private", target: 123, "message": "在"}
        for defect in ({"message_id": 46}, {"sender": {"user_id": 999}},
                       {target: 456}, {"message": "另一条"}, {}):
            task = asyncio.create_task(connector.query_receipt(query))
            await _answer(peer, await _receive(peer), {**valid, **defect})
            result = await task
            assert result.state == (DeliveryState.uncertain if defect else DeliveryState.delivered)


async def test_account_change_invalidates_connection_with_pending_write():
    async with _reverse() as (connector, server, peer, _):
        write = asyncio.create_task(connector.send(MSG))
        await _receive(peer)
        await peer.send(json.dumps({**EVENT, "self_id": 9876}))
        with pytest.raises(ChannelError) as failure:
            await write
        assert failure.value.kind == ChannelErrorKind.uncertain
        assert not server.transport.ready
        assert server.transport.identity == "mismatch"
        assert server.received == 0


@pytest.mark.parametrize("self_id", [int(ACCOUNT), "300400500"])
async def test_explicit_reply_account_must_match_the_login(self_id):
    async with _reverse() as (connector, server, peer, _):
        pending = asyncio.create_task(connector.send(MSG))
        frame = await _receive(peer)
        await _answer(peer, frame, {"message_id": 12}, self_id=self_id, stream="normal-action")
        if str(self_id) == ACCOUNT:
            assert (await pending).state == DeliveryState.delivered
            assert server.transport.ready
        else:
            with pytest.raises(ChannelError) as failure:
                await pending
            assert failure.value.kind == ChannelErrorKind.uncertain
            assert server.transport.status()["reason"] == "account_mismatch"
            assert not server.transport.status()["actions"]["last_confirmed_send_at"]
            assert not server.transport.ready



async def test_reverse_group_intake_waits_for_registration_but_not_generation(monkeypatch):
    from ling.kernel.group_arrivals import group_registered

    entered, durable, finish, following = (asyncio.Event() for _ in range(4))
    order = []

    async def process(app, connector, payload, **kwargs):
        index = payload["message_id"]
        order.append(index)
        if index == 1:
            entered.set()
            await durable.wait()
            group_registered()
            await finish.wait()
        else:
            following.set()
        return {"accepted": True}

    async def events():
        for number in (1, 2):
            yield json.dumps({**EVENT, "message_type": "group", "message_id": number})

    monkeypatch.setattr("ling.kernel.inbound_intake.process_inbound_payload", process)
    server = OneBotWsServer(host="127.0.0.1", port=0, app=object(), connector=_connector())
    running = asyncio.create_task(server._ingest(object(), events(), None, None))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(0)
        assert order == [1]
        durable.set()
        await asyncio.wait_for(following.wait(), 2)
        assert order == [1, 2] and not running.done()
    finally:
        finish.set()
        durable.set()
        await asyncio.wait_for(running, 2)
    assert server.clients == 0
