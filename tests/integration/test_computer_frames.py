"""A blocked visual round trip must leave takeover, stop, and the next task usable."""

import asyncio
import base64
import io
import json
import random
import threading

import pytest
from connectors.desktop import computer_surface
from connectors.desktop.computer_surface import Scene
from PIL import Image

from ling.contracts import computer_use as c
from ling.kernel import computer_link
from tests.integration.test_computer_companion import Socket, allow_test_vision, done, linked
from tests.integration.test_computer_use import Scripted
from tests.unit.test_computer_surface import Field

pytestmark = pytest.mark.w0_web


class Screen(Field):
    scope = c.Scope(
        scope_ref="drawing", label="图片演练", kind="window", actions=["click"], pixels=True
    )

    def __init__(self):
        super().__init__()
        self.picture = Image.frombytes("RGB", (320, 240), random.Random(9).randbytes(320 * 240 * 3))

    def capture(self, watch):
        return Scene("drawing", [], image=self.picture if watch.pixels else None)


async def start(wire):
    status = await wire.status()
    await wire.grant(mode="operate", vision_model=status["vision_model"]["key"])
    return await wire.start(check="explore", value=None)


async def test_complete_picture_is_seen_once_without_changing_pixels(
    logged_in, tmp_path, monkeypatch
):
    allow_test_vision(monkeypatch)
    router, screen = Scripted(), Screen()
    router.choices = [dict(kind="observe"), dict(kind="finish")]
    async with linked(logged_in, screen, tmp_path, router, frames=True) as (wire, socket):
        assert socket.subprotocol == c.V2_FRAMES
        run = await start(wire)
        assert (await done(wire, run))["outcome"] == "explored"
        assert socket.images > 1 and screen.calls == 0
        first, second = (r["messages"][-1] for r in router.requests)
        assert not first.images and len(second.images) == 1
        raw = base64.b64decode(second.images[0].url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as actual:
            assert actual.size == screen.picture.size
            assert actual.tobytes() == screen.picture.tobytes()


@pytest.mark.parametrize("stage", ["encode", "block", "ack", "commit", "decode"])
@pytest.mark.parametrize("interrupt", ["take", "stop"])
async def test_release_while_picture_in_flight_and_reuse_connection(
    logged_in, tmp_path, monkeypatch, stage, interrupt
):
    allow_test_vision(monkeypatch)
    router, screen = Scripted(), Screen()
    router.choices = [dict(kind="observe")]
    entered, resume, released = asyncio.Event(), asyncio.Event(), asyncio.Event()
    unlock = threading.Event()
    loop = asyncio.get_running_loop()
    original_send, original_recv = Socket.send, Socket.recv

    async def send(sock, raw):
        sending = (stage == "block" and isinstance(raw, bytes)) or (
            stage == "commit" and isinstance(raw, str) and json.loads(raw).get("frame")
        )
        if sending and not entered.is_set():
            entered.set()
            await resume.wait()
        await original_send(sock, raw)

    async def recv(sock):
        raw = await original_recv(sock)
        kind = json.loads(raw)["type"]
        if stage == "ack" and kind == "frame_ready":
            entered.set()
            await resume.wait()
        if kind == "unwatch" and entered.is_set():
            released.set()
        return raw

    if stage in {"encode", "decode"}:
        module, name = (
            (computer_surface, "encode") if stage == "encode" else (computer_link, "image")
        )
        encode_or_decode = getattr(module, name)

        def blocked(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert unlock.wait(8)
            return encode_or_decode(*args, **kwargs)

        monkeypatch.setattr(module, name, blocked)
    monkeypatch.setattr(Socket, "send", send)
    monkeypatch.setattr(Socket, "recv", recv)

    async with linked(logged_in, screen, tmp_path, router, frames=True) as (wire, socket):
        run = await start(wire)
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if interrupt == "take":
                screen.human = True
                await wire.until(lambda status: status["taken"])
            else:
                assert (await wire.command(run, "stop")).is_success
            result = await done(wire, run)
            assert result["state"] == ("paused" if interrupt == "take" else "ended"), result
            if stage != "ack":
                await asyncio.wait_for(released.wait(), 3)
        finally:
            resume.set()
            unlock.set()
        await asyncio.wait_for(released.wait(), 3)
        screen.human = False
        await wire.until(lambda s: s["ready"] and not s["taken"])
        assert len(router.requests) == 1
        router.choices = [dict(kind="finish")]
        second = await wire.start(check="explore", value=None)
        assert (await done(wire, second))["outcome"] == "explored"
        assert len(router.requests) == 2
        assert not any(r["messages"][-1].images for r in router.requests)
        if stage in {"block", "encode"}:
            assert socket.images == int(stage == "block")
        assert screen.calls == 0
