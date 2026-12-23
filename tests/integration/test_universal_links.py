"""Loopback clients exercise the actual application and the standalone SDK."""

import asyncio
from contextlib import asynccontextmanager

import pytest
import uvicorn
from connectors.sdk.universal import Client

from tests.integration.test_universal_dispatch import MOTION, issue
from tests.regression.chat_fixture import new_window

pytestmark = pytest.mark.w0_web
ROOT = "/v1/universal/instances"


@asynccontextmanager
async def serving(app):
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=0,
            log_level="error",
            interface="asgi3",
            lifespan="off",
            proxy_headers=False,
            ws="websockets-sansio",
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(6):
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        yield "127.0.0.1:" + str(server.servers[0].sockets[0].getsockname()[1])
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 8)


async def state(env, check=lambda x: True, timeout=8):
    async with asyncio.timeout(timeout):
        while True:
            response = await env.client.get(ROOT)
            assert response.status_code == 200, response.text
            data = response.json()
            if check(data):
                return data
            await asyncio.sleep(0.1)


async def register(env, client, transport, url=""):
    body = dict(
        name=client.device,
        device=client.device,
        token=client.token,
        transport=transport,
        url=url,
        enabled=True,
    )
    r = await env.client.post(ROOT, json=body)
    assert r.status_code == 201, r.text
    assert "token" not in r.json()
    return r.json()["id"]


async def grant(env, key, source, capability, policy="allow", mode="exact"):
    data = await state(env)
    ep = next(e for e in data["instances"] if e["id"] == key)
    rule = next(
        (
            r
            for r in data["rules"]
            if (r["endpoint"], r["source"], r["capability"]) == (key, source, capability)
        ),
        None,
    )
    r = await env.client.put(
        f"{ROOT}/{key}/grant",
        json=dict(
            source=source,
            capability=capability,
            mode=mode,
            policy=policy,
            version=rule["version"] if rule else 0,
            revision=ep["catalog"].get("revision"),
            snapshot=ep["snapshot"],
        ),
    )
    assert r.status_code == 200, r.text


@asynccontextmanager
async def mixed(env, peers):
    a, b, c, d = peers
    server = await b.serve_ws("127.0.0.1", 0)
    async with server, serving(env.app) as host, serving(c.http) as service:
        keys = [
            await register(env, a, "reverse_ws"),
            await register(
                env, b, "forward_ws", "ws://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
            ),
            await register(env, c, "http", "http://" + service),
            await register(env, d, "poll"),
        ]
        tasks = [
            asyncio.create_task(a.reverse(f"ws://{host}/v1/universal/{keys[0]}/ws")),
            asyncio.create_task(d.poll(f"http://{host}/v1/universal/{keys[3]}/frames")),
        ]
        try:
            await state(env, lambda data: all(e["ready"] for e in data["instances"]))
            yield keys
        finally:
            for t in tasks:
                t.cancel()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            for result in outcomes:
                if isinstance(result, Exception):
                    raise result


async def test_transports(logged_in):
    env = logged_in
    source = await new_window(env)
    peers = [Client(f"device{i}", f"avatar{i}", "example" if i % 2 else "") for i in range(4)]
    results = []

    async def motion(frame, progress):
        results.append((frame["resource"], frame["args"]))
        return {"actual": "点头"}

    for peer in peers:
        peer.register(MOTION, motion)
    async with mixed(env, peers) as keys:
        for k in keys:
            await grant(env, k, source, "motion")
            await issue(env, k, "test")
        data = await state(env, lambda d: sum(c["state"] == "completed" for c in d["calls"]) == 4)
        assert all(c["evidence"] == {"actual": "点头"} for c in data["calls"])
        assert sorted(results) == [(p.resource, {"name": "点头"}) for p in peers]
        peers[0].remove("motion")
        await state(
            env, lambda d: any(e["ready"] and not e["catalog"]["items"] for e in d["instances"])
        )
        await grant(env, keys[0], source, "motion", "off")
    for k in keys:
        response = await env.client.delete(f"{ROOT}/{k}?version=1")
        assert response.status_code == 200, response.text
    assert not (await state(env))["instances"]


async def test_optional_checks(logged_in):
    env = logged_in
    peer = Client("example", "room", "sample-value")
    key = await register(env, peer, "poll")
    url = f"/v1/universal/{key}/frames"
    for token, code in [("", 403), ("wrong", 403), ("sample-value", 200)]:
        r = await env.client.post(
            url, json=peer.hello(), headers={"Authorization": "Bearer " + token}
        )
        assert r.status_code == code, r.text
    assert "sample-value" not in (await env.client.get(ROOT)).text
    assert (
        await env.client.post(url, json={"type": "claim"}, headers=peer.headers())
    ).status_code == 403
