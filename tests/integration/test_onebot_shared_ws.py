"""A real Web upgrade, real intake and dispatch, and a synthetic OneBot peer."""

import asyncio
import json

import httpx
import pytest
import websockets

from tests.integration.test_onebot_loop import CFG, GROUP, QQ_USER, _bind, _event_body
from tests.integration.test_onebot_recovery import _real_http


@pytest.mark.usefixtures("enabled_group_replies")
async def test_one_socket_for_private_group_and_replies(logged_in):
    env = logged_in
    settings = "/v1/settings/connectors/onebot"
    directory = await env.client.post(settings + "/instances", json={
        "instance_id": "default", "display_name": "日常账号", "enabled": True
    })
    assert directory.status_code in (201, 409), directory.text
    saved = await env.client.put(settings + "?instance_id=default", headers={"If-Match": "0"}, json={
        "set": {"LING_ONEBOT_TRANSPORT": "reverse_ws", "LING_ONEBOT_WS_LISTENER": "shared",
                "LING_ONEBOT_INSTANCE_ID": CFG.instance_id, "LING_ONEBOT_SELF_ID": CFG.self_id}
    })
    assert saved.status_code == 202 and saved.json()["state"] == "active", saved.text
    await _bind(env)
    runtime = env.app.state.connector_runtime
    connector = runtime.connector("onebot", "default")
    assert connector.single_ws
    server = runtime.components("onebot", "default")["onebot_ws_server"]
    http_actions = []

    def trap(request):
        http_actions.append(request.url.path)
        return httpx.Response(400)

    async with _real_http(env.app) as api, httpx.AsyncClient(transport=httpx.MockTransport(trap)) as http:
        connector._http = http
        url = f"ws://127.0.0.1:{api.base_url.port}/v1/onebot/instances/default/ws"
        async with websockets.connect(url, proxy=None) as peer, asyncio.timeout(30):
            received = []

            async def respond():
                async for frame in peer:
                    body = json.loads(frame)
                    action = body["action"]
                    data = {"user_id": int(CFG.self_id)}
                    if action in {"send_group_msg", "send_private_msg"}:
                        received.append((action, body["params"]))
                        data = {"message_id": 8000 + len(received)}
                    await peer.send(json.dumps({"status": "ok", "retcode": 0, "data": data, "echo": body["echo"]}))

            task = asyncio.create_task(respond())
            try:
                await connector.ws_transport.verified.wait()
                assert connector.ws_transport.ready
                await peer.send(_event_body().decode())
                await peer.send(_event_body(message_id=778, message_type="group", group_id=int(GROUP),
                                            sub_type="normal", message="[CQ:at,qq=10001] 你好").decode())
                while server.received < 2 or server.status()["listener_history"]["processing_frames"]:
                    await asyncio.sleep(0.02)
                # A natural reply may consist of several ordered segments.
                private = [body for name, body in received if name == "send_private_msg"]
                group = [body for name, body in received if name == "send_group_msg"]
                assert private and group
                assert [body for _, body in received] == private + group
                assert all(str(body["user_id"]) == QQ_USER and "group_id" not in body for body in private)
                assert all(str(body["group_id"]) == GROUP and "user_id" not in body for body in group)
                assert not http_actions and server.clients == 1
                assert connector.ws_transport.status()["actions"]["last_confirmed_send_at"]
            finally:
                await peer.close()
                await task
