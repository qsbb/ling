"""Owner migrates a live legacy socket in-place. Simulated NapCat, real API, worker IPC and PG."""

from __future__ import annotations

import asyncio
import contextlib
import json

import httpx
import websockets

from ling.kernel import onebot_ipc
from ling.ports.channel import OutboundMessage

SETTINGS = "/v1/settings/connectors/onebot"
ROOT = "/v1/onebot/instances/daily"
ACCOUNT = "100200300"
MODE = {"LING_ONEBOT_TRANSPORT": "reverse_ws", "LING_ONEBOT_WS_LISTENER": "dedicated"}


async def test_legacy_migration_requires_current_route_and_preserves_port(logged_in, unused_tcp_port):
    env = logged_in
    api = env.client
    root = "/v1/onebot/instances/migrating"
    runtime = env.app.state.connector_runtime
    created = await api.post(SETTINGS + "/instances", json={
        "instance_id": "migrating", "display_name": "日常", "enabled": True
    })
    assert created.status_code == 201, created.text
    url = SETTINGS + "?instance_id=migrating"

    async def save(generation, values, **extra):
        return await api.put(url, headers={"If-Match": str(generation)}, json={"set": values, **extra})

    port = unused_tcp_port
    saved = await save(0, {"LING_ONEBOT_WS_PORT": str(port), "LING_ONEBOT_SELF_ID": ACCOUNT,
                           "LING_ONEBOT_API_BASE": "http://onebot.test:5700",
                           "LING_ONEBOT_WS_HOST": "127.0.0.1"})
    assert saved.status_code == 202 and saved.json()["state"] == "active", saved.text
    legacy = runtime.connector("onebot", "migrating")
    assert (await save(1, MODE)).status_code == 409
    assert (await api.get(root + "/transport")).json()["mode"] == "legacy"
    http_log, ws_log = [], []
    response_id = "99999"

    def http(request):
        http_log.append(request.url.path)
        return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": {"user_id": response_id}})

    async def napcat():
        while True:
            try:
                async with websockets.connect(f"ws://127.0.0.1:{port}", proxy=None,
                        additional_headers={"X-Client-Role": "Universal", "X-Self-ID": ACCOUNT}) as peer:
                    async for raw in peer:
                        frame = json.loads(raw)
                        ws_log.append(frame["action"])
                        await peer.send(json.dumps({
                            "echo": frame["echo"], "retcode": 0, "status": "ok",
                            "stream": "normal-action",
                            "data": {"message_id": 42} if frame["action"] == "send_private_msg"
                                    else {"user_id": ACCOUNT},
                        }))
            except (OSError, websockets.ConnectionClosed):
                pass
            await asyncio.sleep(0.03)

    async def check():
        return await api.post(root + "/transport/check",
                              json={"expected_generation": 1, "target_mode": "reverse_ws",
                                    "listener": "dedicated"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        legacy._http = client
        tasks = [asyncio.create_task(napcat()), asyncio.create_task(onebot_ipc.report_worker(env.settings))]
        try:
            async with asyncio.timeout(3):
                while not legacy.ws_transport.ready:
                    await asyncio.sleep(0.02)
            assert not ws_log
            assert (await check()).json()["ok"] is False
            assert runtime.connector("onebot", "migrating") is legacy
            response_id = ACCOUNT
            good = await check()
            assert good.json()["ok"], good.text
            proof = good.json()["transport_check_id"]
            assert set(ws_log) == {"get_login_info"} and http_log == ["/get_login_info"] * 2
            previous = legacy.ws_transport.connection_id
            await legacy.ws_transport.current.socket.close()
            async with asyncio.timeout(3):
                while not legacy.ws_transport.ready or legacy.ws_transport.connection_id == previous:
                    await asyncio.sleep(0.02)
            assert (await save(1, MODE, transport_check_id=proof)).status_code == 409
            fresh = await check()
            assert fresh.json()["ok"], fresh.text
            activated = await save(1, MODE, transport_check_id=fresh.json()["transport_check_id"])
            assert activated.status_code == 202 and activated.json()["state"] == "active", activated.text
            connector = runtime.connector("onebot", "migrating")
            assert connector.single_ws and connector.ws_transport.ready
            assert (await api.post(root + "/events", json={})).status_code == 404
            msg = OutboundMessage(operation_id="op_single", window_ref=f"{connector.instance_id}:private:111222333",
                                  text="在", is_group=False)
            assert (await connector.send(msg)).platform_message_id == "42"
            state = (await api.get(root + "/transport")).json()
            assert state["generation"] == 2 and state["identity"] == "matched"
            assert state["actions"]["last_confirmed_send_at"]
            assert ws_log.count("send_private_msg") == 1 and set(http_log) == {"/get_login_info"}
        finally:
            for task in tasks:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


async def test_default_and_instance_http_inputs_disabled_in_single_ws(logged_in):
    api = logged_in.client
    created = await api.post(SETTINGS + "/instances", json={
        "instance_id": "default", "display_name": "原账号", "enabled": True
    })
    assert created.status_code in {201, 409}, created.text
    values = {**MODE, "LING_ONEBOT_WS_LISTENER": "shared", "LING_ONEBOT_SELF_ID": ACCOUNT}
    saved = await api.put(SETTINGS + "?instance_id=default", headers={"If-Match": "0"}, json={"set": values})
    assert saved.status_code == 202 and saved.json()["state"] == "active", saved.text
    for url in ("/v1/onebot/events", "/v1/onebot/instances/default/events"):
        assert (await api.post(url, json={})).status_code == 404
    status = (await api.get("/v1/onebot/instances/default/transport")).json()
    assert status["phase"] == "listening" and status["listener"] == "shared"



async def test_stopped_instance_reports_saved_mode(logged_in):
    api = logged_in.client
    created = await api.post(SETTINGS + "/instances", json={
        "instance_id": "daily", "display_name": "日常", "enabled": False
    })
    assert created.status_code == 201
    saved = await api.put(SETTINGS + "?instance_id=daily", headers={"If-Match": "0"}, json={
        "set": {**MODE, "LING_ONEBOT_WS_LISTENER": "shared", "LING_ONEBOT_SELF_ID": ACCOUNT},
    })
    assert saved.status_code == 202
    result = (await api.get(ROOT + "/transport")).json()
    assert result["mode"] == "reverse_ws" and result["phase"] == "disabled"
    assert result["generation"] == 1 and result["listener"] == "shared"


async def test_candidate_is_read_only_until_publication(logged_in, monkeypatch, unused_tcp_port):
    from ling.kernel import inbound_intake
    from ling.settings.connector_service import ConnectorConfigService

    api = logged_in.client
    created = await api.post(SETTINGS + "/instances", json={
        "instance_id": "daily", "display_name": "日常", "enabled": True
    })
    assert created.status_code == 201
    mark = ConnectorConfigService._mark_active
    entered = asyncio.Event()
    release = asyncio.Event()
    received = asyncio.Event()
    seen = []

    async def pause(self, *args, **kwargs):
        entered.set()
        await release.wait()
        return await mark(self, *args, **kwargs)

    async def incoming(app, connector, payload, **kwargs):
        seen.append(payload["message"])
        received.set()
        return {"accepted": True}

    monkeypatch.setattr(ConnectorConfigService, "_mark_active", pause)
    monkeypatch.setattr(inbound_intake, "process_inbound_payload", incoming)
    saving = asyncio.create_task(api.put(SETTINGS + "?instance_id=daily", headers={"If-Match": "0"}, json={
        "set": {**MODE, "LING_ONEBOT_WS_HOST": "127.0.0.1", "LING_ONEBOT_SELF_ID": ACCOUNT,
                "LING_ONEBOT_WS_PORT": str(unused_tcp_port)},
    }))
    try:
        async with asyncio.timeout(8):
            await entered.wait()
            async with websockets.connect(f"ws://127.0.0.1:{unused_tcp_port}", proxy=None) as peer:
                login = json.loads(await peer.recv())
                await peer.send(json.dumps({"echo": login["echo"], "retcode": 0, "status": "ok",
                                            "data": {"user_id": ACCOUNT}}))
                event = {"post_type": "message", "message_type": "private", "self_id": ACCOUNT}
                await peer.send(json.dumps({**event, "message": "pending"}))
                transport = logged_in.app.state.connector_runtime.connector("onebot", "daily").ws_transport
                await transport.verified.wait()
                assert not transport.ready
                release.set()
                assert (await saving).json()["state"] == "active"
                await peer.send(json.dumps({**event, "message": "published"}))
                await received.wait()
                assert seen == ["published"]
    finally:
        release.set()
        await saving


async def test_missing_api_ownership_cannot_start_a_second_listener(logged_in, monkeypatch):
    api = logged_in.client
    created = await api.post(SETTINGS + "/instances", json={
        "instance_id": "daily", "display_name": "日常", "enabled": True
    })
    assert created.status_code == 201
    monkeypatch.setattr(logged_in.app.state.onebot_ipc, "server", None)
    result = await api.put(SETTINGS + "?instance_id=daily", headers={"If-Match": "0"}, json={
        "set": {**MODE, "LING_ONEBOT_WS_LISTENER": "shared", "LING_ONEBOT_SELF_ID": ACCOUNT},
    })
    assert result.json()["state"] == "rolled_back", result.text
    assert not logged_in.app.state.connector_runtime.components("onebot", "daily").get("onebot_ws_server")
