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
from tests.integration.test_computer_use import DESK, Scripted, Wire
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


@pytest.mark.parametrize("stage", ["capture", "encode", "block", "ack", "commit", "decode"])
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

    encoded = []
    if stage == "capture":
        capture, encode = screen.capture, computer_surface.encode

        def stalled(watch):
            scene = capture(watch)
            if watch.pixels:
                loop.call_soon_threadsafe(entered.set)
                assert unlock.wait(8)
            return scene

        def track(*args, **kwargs):
            encoded.append(True)
            return encode(*args, **kwargs)

        monkeypatch.setattr(screen, "capture", stalled)
        monkeypatch.setattr(computer_surface, "encode", track)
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
            if stage != "decode":
                # The model decoder can still drain after the device was already released.
                assert result["release"] == "pending"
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
        assert (await wire.detail(run))["release"] is None
        assert len(router.requests) == 2
        assert not any(r["messages"][-1].images for r in router.requests)
        if stage in {"capture", "block", "encode"}:
            assert socket.images == int(stage == "block")
        assert not encoded
        assert screen.calls == 0


@pytest.mark.parametrize("ack", ["matching", "forged", "missing"])
async def test_late_heartbeat_cannot_release_a_new_watch(logged_in, ack):
    pair = await logged_in.client.put(DESK + "/pair", json={"name": "本机演练"})
    wire = Wire(logged_in, pair.json()["token"])
    wire.http.headers["Accept"] = c.V2_MEDIA
    first = None
    try:
        assert (await wire.open(protocols=[c.V2_FRAMES]))["subprotocol"] == c.V2_FRAMES
        await wire.send(
            dict(type="hello", version="computer.v2", arbitration="desktop.v1", scope=wire.scope)
        )
        wire.epoch = (await wire.recv("welcome"))["epoch"]
        await wire.pulse()
        await wire.until(lambda s: s["ready"])
        assert (await logged_in.client.put(DESK + "/control", json={"paused": False})).is_success
        await wire.grant()
        first = await wire.start()
        watch = await wire.watch()
        assert (await wire.command(first, "stop")).json()["release"] == "pending"
        await wire.pulse()
        await wire.recv("unwatch")
        second = await wire.start()
        await wire.pulse()
        assert (await wire.detail(first))["release"] == "pending"
        assert (await wire.detail(second))["state"] == "queued"
        if ack != "missing":
            await wire.send(
                dict(
                    type="pulse",
                    epoch=wire.epoch,
                    request_ref="request",
                    ready=True,
                    taken=False,
                    idle=True,
                    released_watch=watch["watch_id"] if ack == "matching" else "other",
                )
            )
            if ack == "matching":
                assert (await wire.recv("watch"))["run_id"] == second["id"]
                assert (await wire.detail(first))["release"] is None
                # Replaying the first release must not acknowledge work now in flight.
                assert (await wire.command(second, "pause")).json()["release"] == "pending"
                await wire.pulse()
                await wire.recv("unwatch")
                await wire.send(
                    dict(
                        type="pulse",
                        epoch=wire.epoch,
                        request_ref="request2",
                        ready=True,
                        taken=False,
                        idle=True,
                        released_watch=watch["watch_id"],
                    )
                )
            assert (await wire.read())["type"] == "websocket.close"
    finally:
        await wire.close()
    unresolved = second if ack == "matching" else first
    assert (await wire.detail(unresolved))["release"] == "unconfirmed"
    assert (await wire.detail(first))["outcome"] == "incomplete"


async def test_local_takeover_during_stalled_heartbeat(logged_in, tmp_path, monkeypatch):
    allow_test_vision(monkeypatch)
    router, screen = Scripted(), Screen()
    router.choices = [dict(kind="observe")]
    blocked, heartbeat, sampled, drain = (asyncio.Event() for _ in range(4))
    original = Socket.send
    pulses = 0

    def taken():
        if screen.human:
            sampled.set()
        return screen.human

    async def stall(sock, raw):
        nonlocal pulses
        if isinstance(raw, bytes):
            blocked.set()
            await drain.wait()
        elif blocked.is_set() and not drain.is_set() and json.loads(raw)["type"] == "pulse":
            pulses += 1
            heartbeat.set()
            await drain.wait()
        await original(sock, raw)

    monkeypatch.setattr(screen, "taken", taken)
    monkeypatch.setattr(Socket, "send", stall)
    async with linked(logged_in, screen, tmp_path, router, frames=True) as (wire, sock):
        run = await start(wire)
        try:
            await asyncio.wait_for(heartbeat.wait(), 5)
            screen.human = True
            await asyncio.wait_for(sampled.wait(), 2)
            assert pulses == 1 and not (await wire.status())["taken"]
        finally:
            drain.set()
        await wire.until(lambda s: s["taken"] and not s["runs"][0]["release"])
        assert (await done(wire, run))["state"] == "paused"
        assert len(router.requests) == 1 and sock.images == 1 and not screen.calls


async def test_stopped_native_write_reports_actual_exit_and_late_result(
    logged_in, tmp_path, monkeypatch
):
    field, router = Field(), Scripted()
    router.choices = [dict(kind="set_value", target_ref="edit", material="selected")]
    entered, unwatch = asyncio.Event(), asyncio.Event()
    unblock = threading.Event()
    loop = asyncio.get_running_loop()
    original, recv = field.execute, Socket.recv

    def stuck(scene, action, watch, allowed):
        result = original(scene, action, watch, allowed)
        loop.call_soon_threadsafe(entered.set)
        assert unblock.wait(8)
        assert not allowed()
        return result

    async def record(sock):
        raw = await recv(sock)
        if json.loads(raw)["type"] == "unwatch":
            unwatch.set()
        return raw

    monkeypatch.setattr(field, "execute", stuck)
    monkeypatch.setattr(Socket, "recv", record)
    async with linked(logged_in, field, tmp_path, router, frames=True) as (wire, sock):
        await wire.grant()
        run = await wire.start()
        try:
            await asyncio.wait_for(entered.wait(), 5)
            stopped = (await wire.command(run, "stop")).json()
            assert stopped["state"] == "stopping" and stopped["release"] == "pending"
            await asyncio.wait_for(unwatch.wait(), 3)
            second = await wire.start()
            assert (await wire.detail(run))["release"] == "pending"
            assert (await wire.detail(second))["state"] == "queued"
        finally:
            unblock.set()
        await wire.until(
            lambda s: any(
                r["id"] == run["id"] and not r["release"] and r["state"] == "ended"
                for r in s["runs"]
            )
        )
        released = await wire.detail(run)
        assert released["outcome"] == "incomplete" and "内容一致" in released["summary"]
        assert (await done(wire, second))["outcome"] == "already_satisfied"
        assert field.calls == 1 and len(router.requests) == 1
