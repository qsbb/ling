"""Loopback transport, browser download, human takeover and a lost save receipt."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
from contextlib import asynccontextmanager, suppress

import httpx
import pytest
import uvicorn
from connectors.desktop.__main__ import computer_url
from connectors.desktop.computer import Journal, run

from tests.integration.test_computer_companion import CONSOLE, FIXTURES, Browser, FerryModel, done
from tests.integration.test_computer_use import DESK, Wire

pytestmark = pytest.mark.w0_web


class LoseSaveReceipt:
    """The application has written the file but Ling never received that frame."""

    def __init__(self, app):
        self.app = app
        self.lost = None
        self.reports = []
        self.dropped = asyncio.Event()
        self.recovered = asyncio.Event()

    async def __call__(self, scope, receive, send):
        async def intercept():
            message = await receive()
            if message["type"] == "websocket.receive" and message.get("text"):
                data = json.loads(message["text"])
                if data["type"] == "receipt" and data["proof"] == "copy_created" and not self.lost:
                    self.lost = data
                    await send({"type": "websocket.close", "code": 1012})
                    self.dropped.set()
                    return {"type": "websocket.disconnect", "code": 1012}
                if data["type"] == "status":
                    self.reports.append(data)
                    self.recovered.set()
            return message

        await self.app(scope, intercept, send)


@asynccontextmanager
async def serve(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        config = uvicorn.Config(app, lifespan="off", log_config=None, access_log=False)
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if serving.done():
                        serving.result()
                        pytest.fail("API stopped before accepting connections")
                    await asyncio.sleep(0.01)
            yield computer_url(httpx.URL(f"http://127.0.0.1:{port}"))
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 5)


class Thinking(FerryModel):
    """The user takes over during model IO, after the first marker appeared."""

    def __init__(self):
        super().__init__()
        self.thinking = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def stream(self, cfg, **kwargs):
        if len(self.requests) == 1 and not self.thinking.is_set():
            self.thinking.set()
            try:
                await asyncio.Future()
            finally:
                self.cancelled.set()
        async for item in super().stream(cfg, **kwargs):
            yield item


@pytest.mark.skipif(
    not shutil.which("node") or not (CONSOLE / "node_modules/playwright").exists(),
    reason="requires the console Playwright and its headless Chromium",
)
async def test_real_socket_preserves_human_edit_and_recovers_lost_download(logged_in, tmp_path):
    env = logged_in
    model = Thinking()
    env.app.state.router = model
    token = (await env.client.put(DESK + "/pair", json={"name": "离线演练"})).json()["token"]
    proxy = LoseSaveReceipt(env.app)
    journal = Journal(tmp_path / "journal.db")
    before = (FIXTURES / "ferry.html").read_bytes()
    surface = Browser(tmp_path, "reverse")
    wire = Wire(env, token, surface.scope.model_dump())
    try:
        async with serve(proxy) as url:
            companion = asyncio.create_task(run(url, token, surface, journal))
            try:
                await wire.until(lambda s: s["ready"])
                assert (await env.client.put(DESK + "/control", json={"paused": False})).is_success
                await wire.grant(mode="operate")
                task = await wire.start(
                    goal="只给东岸渡口加一个标记，再另存副本", check="copy", value=None
                )
                await asyncio.wait_for(model.thinking.wait(), 10)
                surface.human = True
                await asyncio.wait_for(model.cancelled.wait(), 5)
                paused = await done(wire, task)
                assert paused["state"] == "paused" and paused["reason"] == "taken"
                assert len(surface.actions) == 1
                await asyncio.to_thread(surface.exchange, dict(kind="user", name="柳树湾"))
                assert (await wire.command(paused, "resume")).status_code == 409
                surface.human = False
                await wire.until(lambda s: not s["taken"])
                assert (await wire.command(paused, "resume")).is_success

                await asyncio.wait_for(proxy.dropped.wait(), 10)
                paused = await done(wire, task)
                assert paused["state"] == "paused" and paused["reason"] == "connection_lost"
                assert paused["seq"] == 3 and "尚待核实" in paused["summary"]
                assert (await wire.command(paused, "resume")).status_code == 409
                # Use the real lease, reconnect interval and on-disk receipt.
                await asyncio.wait_for(proxy.recovered.wait(), 20)
                assert len(proxy.reports) == 1 and proxy.reports[0]["receipt"] == proxy.lost
                assert proxy.reports[0]["epoch"] != proxy.lost["epoch"]
                status = await wire.until(lambda s: "未核对内容" in s["runs"][0]["summary"])
                assert (await wire.command(status["runs"][0], "resume")).is_success
                result = await done(wire, task)
                assert result["outcome"] == "already_satisfied"
                assert result["seq"] == 3 and len(surface.actions) == 3
                assert len(model.requests) == 3 and not companion.done()
            finally:
                companion.cancel()
                with suppress(asyncio.CancelledError):
                    await companion
    finally:
        await asyncio.to_thread(surface.close)
    assert (FIXTURES / "ferry.html").read_bytes() == before
    assert [p.name for p in tmp_path.glob("*.json")] == ["ferry-copy.json"]
    assert json.loads((tmp_path / "ferry-copy.json").read_bytes()) == [
        dict(bank="西岸", place="渡口", marks=0),
        dict(bank="东岸", place="渡口", marks=1),
        dict(bank="东岸", place="旧桥", marks=1),
        dict(bank="西岸", place="柳树湾", marks=0),
    ]
