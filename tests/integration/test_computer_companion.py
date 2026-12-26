"""Full desktop WS exchange against an isolated application and a deterministic model."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from connectors.desktop.computer import Journal, session
from connectors.desktop.computer_artifacts import ArtifactWitness
from connectors.desktop.computer_surface import CopyWitness
from connectors.desktop.computer_windows import Window, WindowsSurface
from PIL import Image

from ling.contracts import computer_use as c
from ling.kernel import solitude
from ling.ports.config import ProfileBinding
from tests.fixtures.computer_use.verify import verify
from tests.integration.test_computer_use import DESK, MATERIAL, Scripted, Wire
from tests.unit.test_computer_surface import Field

pytestmark = pytest.mark.w0_web
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "computer_use"
CONSOLE = FIXTURES.parents[2] / "clients" / "web-console"


class Socket:
    def __init__(self, wire):
        self.wire = wire
        self.images = 0

    async def send(self, raw):
        if isinstance(raw, str):
            await self.wire.sent.put(dict(type="websocket.receive", text=raw))
        else:
            self.images += 1
            await self.wire.sent.put(dict(type="websocket.receive", bytes=raw))

    async def recv(self):
        msg = await self.wire.received.get()
        assert msg["type"] == "websocket.send", msg
        return msg["text"]


@asynccontextmanager
async def linked(env, surface, tmp_path, router, *, frames=False, existing_token=None):
    env.app.state.router = router
    if not existing_token:
        pair = await env.client.put(DESK + "/pair", json={"name": "本机演练"})
        existing_token = pair.json()["token"]
    wire = Wire(env, existing_token, surface.scope.model_dump())
    protocols = [c.V2_PROTOCOL] if surface.scope.artifact else []
    if frames:
        protocols = [c.V2_FRAMES, c.V2_PROTOCOL]
    opening = await wire.open(protocols=protocols)
    assert opening["type"] == "websocket.accept"
    sock = Socket(wire)
    sock.subprotocol = opening.get("subprotocol")
    if protocols:
        wire.http.headers["Accept"] = c.V2_MEDIA
    journal = Journal(tmp_path / "actions.sqlite3")
    with ThreadPoolExecutor(max_workers=1) as executor:
        companion = asyncio.create_task(session(sock, surface, journal, executor))
        try:
            await wire.until(lambda s: s["ready"])
            response = await env.client.put(DESK + "/control", json={"paused": False})
            assert response.status_code == 200
            yield wire, sock
        finally:
            companion.cancel()
            try:
                await companion
            except asyncio.CancelledError:
                pass
            finally:
                await wire.close()


async def done(wire, run):
    async with asyncio.timeout(12):
        while True:
            status = await wire.detail(run)
            if status["state"] not in {"running", "queued"}:
                return status
            await asyncio.sleep(0.04)


@pytest.mark.parametrize("lost", [False, True])
async def test_companion_field_once_even_on_application_timeout(logged_in, tmp_path, lost):
    field = Field()
    field.failure = lost
    router = Scripted()
    router.choices = [dict(kind="set_value", target_ref="edit", material="selected")]
    async with linked(logged_in, field, tmp_path, router) as (wire, socket):
        await wire.grant()
        run = await wire.start()
        result = await done(wire, run)
        assert result["state"] == "ended", result
        assert result["outcome"] == ("already_satisfied" if lost else "achieved")
        assert field.value == MATERIAL and field.calls == 1
        assert not socket.images and len(router.requests) == 1


class Browser(WindowsSurface):
    """Drive the real Windows surface using offline stand-ins for UIA and Win32."""

    origin = (-1170, 41)

    def __init__(self, directory, flags, *, original=None):
        scope = c.Scope(
            scope_ref="ferry",
            kind="window",
            label="渡口路线图",
            actions=["invoke", "click"],
            pixels=True,
            verify_copy=original is None,
            artifact="json" if original else None,
        )
        self.process = subprocess.Popen(
            ["node", str(FIXTURES / "browser.cjs"), flags, str(directory)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.actions = []
        self.human = False
        self.win = Window(42, 79, 1.25, (1, 3), Path("offline.exe"))
        native = SimpleNamespace(
            available=lambda: True,
            taken=lambda: self.human,
            monitor=lambda active: None,
            foreground=lambda: self.win.hwnd,
            ready_for_input=lambda handle: handle == self.win.hwnd,
            capture=self._image,
            pointer=self._pointer,
        )
        output = (directory / "ferry-copy.json").resolve()
        witness = ArtifactWitness(original, output, "json") if original else CopyWitness(output)
        super().__init__(native, {"local": self.win}, scope, None, witness, {})

    def close(self):
        # Request Playwright shutdown and drain the child before checking its exit.
        # Leave time for Chromium to flush downloads and remove its temporary profile.
        try:
            self.process.communicate('{"kind":"end"}\n', timeout=30)
            assert self.process.returncode == 0
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.communicate()

    def exchange(self, request):
        print(json.dumps(request), file=self.process.stdin, flush=True)
        return json.loads(self.process.stdout.readline())

    def _issue(self, command):
        self.actions.append(command)
        self.exchange(command)

    def _pointer(self, handle, action, points, allowed):
        assert handle == self.win.hwnd and action.kind == "click" and allowed()
        ((x, y),) = points
        self._issue(dict(kind="click", x=x - self.origin[0], y=y - self.origin[1]))

    def _image(self, handle):
        assert handle == self.win.hwnd
        result = self.exchange(dict(kind="read", pixels=True))
        return Image.open(io.BytesIO(base64.b64decode(result["image"]))).convert("RGB"), self.origin

    def _node(self, role, name):
        # Only wrap the same labels a user can read. The production driver handles
        # target identity, allowed operations, freshness, invocation and readback.
        info = SimpleNamespace(
            name=name,
            control_type=role,
            automation_id="",
            runtime_id=(role, name),
            element=SimpleNamespace(CurrentIsPassword=False),
        )
        node = SimpleNamespace(
            element_info=info,
            is_enabled=lambda: True,
            is_visible=lambda: True,
            has_keyboard_focus=lambda: False,
        )
        if role == "Button":
            node.iface_invoke = SimpleNamespace(
                Invoke=lambda: self._issue(dict(kind="invoke", name=name))
            )
        return node

    def resolve(self, win):
        assert win == self.win
        return self.root_node

    def foreground(self):
        result = self.exchange(dict(kind="read"))
        children = [self._node("Button", name) for name in result["names"]]
        children.append(self._node("Text", result["text"]))
        if modal := result["modal"]:
            dialog = self._node("Window", modal["title"])
            dialog.is_dialog = lambda: True
            dialog.iface_window = SimpleNamespace(CurrentIsModal=True)
            inside = [self._node("Button", title) for title in modal["names"]]
            inside.append(self._node("Text", modal["text"]))
            dialog.descendants = lambda: inside
            children.extend([dialog, *inside])
        self.root_node = self._node("Window", self.scope.label)
        self.root_node.descendants = lambda: children
        return self.win, self.root_node


class FerryModel(Scripted):
    async def stream(self, cfg, **kwargs):
        current = kwargs["messages"][-1]
        payload = json.loads(current.content)
        controls = {t["name"]: t["target_ref"] for t in payload["控件"]}
        if "保存副本" in controls:
            choice = dict(kind="invoke", target_ref=controls["保存副本"])
        elif any("东岸渡口 · 已标记" in label for label in controls):
            choice = dict(kind="invoke", target_ref=controls["另存副本"])
        elif any(label.startswith("东岸 · 渡口") for label in controls):
            ref = next(ref for name, ref in controls.items() if name.startswith("东岸 · 渡口"))
            choice = dict(kind="invoke", target_ref=ref)
        elif not current.images:
            choice = dict(kind="observe")
        else:
            # Locate the blue ferry symbol east of the river from the PNG, never the DOM.
            data = base64.b64decode(current.images[0].url.split(",", 1)[1])
            picture = Image.open(io.BytesIO(data)).convert("RGB")
            assert list(picture.size) == payload["图像宽高"]
            if picture.width > 500:
                choice = dict(
                    kind="observe",
                    crop=dict(
                        x=picture.width // 2, y=0, width=picture.width // 2, height=picture.height
                    ),
                )
            else:
                points = [
                    (i % picture.width, i // picture.width)
                    for i, rgb in enumerate(
                        picture.get_flattened_data()
                        if hasattr(picture, "get_flattened_data")
                        else picture.getdata()
                    )
                    if rgb == (0, 100, 160)
                ]
                assert points
                x, y = (sum(axis) // len(points) for axis in zip(*points, strict=True))
                choice = dict(kind="click", point={"x": x, "y": y})
        self.choices = [choice]
        async for item in super().stream(cfg, **kwargs):
            yield item


def allow_test_vision(monkeypatch):
    original_config = solitude.config

    async def visual(db, settings):
        cfg = await original_config(db, settings)
        action = cfg.resolve_profile("life.action")
        binding = ProfileBinding("perception.vision", action.provider_id, action.model_id)
        return replace(cfg, profiles={**cfg.profiles, "perception.vision": binding})

    monkeypatch.setattr(solitude, "config", visual)


@pytest.mark.skipif(
    not shutil.which("node") or not (CONSOLE / "node_modules/playwright").exists(),
    reason="requires the console Playwright and its headless Chromium",
)
@pytest.mark.parametrize("flags", ["seed=1", "reverse", "canvas&seed=1", "canvas&reverse"])
async def test_ferry_real_copy_from_controls_or_cropped_canvas(
    logged_in, tmp_path, monkeypatch, flags
):
    allow_test_vision(monkeypatch)
    router = FerryModel()
    before = (FIXTURES / "ferry.html").read_bytes()
    surface = Browser(tmp_path, flags)
    try:
        async with linked(logged_in, surface, tmp_path, router) as (wire, socket):
            status = await wire.status()
            assert status["vision_model"], status
            confirm = flags == "canvas&reverse"
            await wire.grant(
                mode="operate", vision_model=status["vision_model"]["key"], confirm_input=confirm
            )
            run = await wire.start(
                goal="只给东岸渡口加一个标记，再另存副本", check="copy", value=None
            )
            result = await done(wire, run)
            if confirm:
                for index, kind in enumerate(["click", "invoke", "invoke"]):
                    assert result["state"] == "waiting" and result["decision"]["action"] == kind, (
                        result
                    )
                    assert len(surface.actions) == index
                    if index == 0:
                        # This model clicked inside the cropped right half. The owner's
                        # preview must be in the full window, including after a refresh.
                        preview = result["decision"]["pointer"]
                        assert (preview["width"], preview["height"]) == (700, 800)
                        assert preview["points"][0]["x"] >= 350
                        assert (await wire.detail(run))["decision"]["pointer"] == preview
                    else:
                        assert result["decision"]["pointer"] is None
                    granted = await wire.command(
                        result, "approve", decision_id=result["decision"]["id"]
                    )
                    assert granted.status_code == 200, granted.text
                    result = await done(wire, run)
                    if index == 0:
                        assert surface.actions[0] == {"kind": "click", **preview["points"][0]}
            assert result["state"] == "ended" and result["outcome"] == "achieved", (
                result,
                surface.actions,
            )
            assert "未核对内容" in result["summary"]
            assert len(surface.actions) == 3
            # Approval rechecks the surface without asking the model for a different action.
            assert len(router.requests) == (5 if "canvas" in flags else 3)
            assert socket.images == (3 + int(confirm) if "canvas" in flags else 0)
            assert all("data:image" not in r["messages"][-1].content for r in router.requests)
            assert all(
                (r["profile"] == "perception.vision") == bool(r["messages"][-1].images)
                for r in router.requests
            )
    finally:
        await asyncio.to_thread(surface.close)
    assert (FIXTURES / "ferry.html").read_bytes() == before
    verify(tmp_path)


async def test_wake_while_releasing_slow_capture_keeps_the_next_task_queued(
    logged_in, tmp_path, monkeypatch
):
    entered, finish = threading.Event(), threading.Event()
    unwatch = asyncio.Event()
    pulses = asyncio.Queue()
    field = Field()
    read, send, capture = Socket.recv, Socket.send, field.capture

    def slow(watch):
        entered.set()
        assert finish.wait(10)
        return capture(watch)

    async def observe_release(self):
        raw = await read(self)
        if json.loads(raw)["type"] == "unwatch":
            unwatch.set()
        return raw

    async def observe_idle(self, raw):
        data = json.loads(raw)
        if data["type"] == "pulse" and unwatch.is_set():
            await pulses.put(data["idle"])
        await send(self, raw)

    monkeypatch.setattr(Socket, "recv", observe_release)
    monkeypatch.setattr(Socket, "send", observe_idle)
    monkeypatch.setattr(field, "capture", slow)
    model = Scripted()
    model.choices = [dict(kind="set_value", target_ref="edit", material="selected")]
    async with linked(logged_in, field, tmp_path, model) as (wire, _):
        try:
            await wire.grant()
            first = await wire.start(value="第一份")
            assert await asyncio.to_thread(entered.wait, 4)
            assert (await wire.command(first, "stop")).is_success
            await asyncio.wait_for(unwatch.wait(), 4)
            second = await wire.start()
            assert await asyncio.wait_for(pulses.get(), 4) is False
            assert (await wire.detail(second))["state"] == "queued"
        finally:
            finish.set()
        assert (await done(wire, second))["outcome"] == "achieved"
        assert field.value == MATERIAL and field.calls == 1 and len(model.requests) == 1


@pytest.mark.parametrize("frames", [False, True])
@pytest.mark.parametrize("flags", ["reverse", "canvas&reverse"])
async def test_real_download_and_version_bound_acceptance(
    logged_in, tmp_path, monkeypatch, flags, frames
):
    allow_test_vision(monkeypatch)
    router = FerryModel()
    original = (FIXTURES / "ferry.html").resolve()
    surface = Browser(tmp_path, flags, original=original)
    try:
        async with linked(logged_in, surface, tmp_path, router, frames=frames) as (wire, socket):
            assert socket.subprotocol == (c.V2_FRAMES if frames else c.V2_PROTOCOL)
            status = await wire.status()
            await wire.grant(mode="operate", vision_model=status["vision_model"]["key"])
            run = await wire.start(
                goal="只给东岸渡口加一个标记，导出并核对", check="artifact", value=None
            )
            pending = await done(wire, run)
            assert pending["state"] == "waiting", (pending, surface.actions)
            assert pending["artifact"] == dict(
                format="json",
                original="same",
                output="ready",
                version=1,
                review="waiting",
                saved=None,
                region=None,
            )
            assert len(surface.actions) == 3
            verify(tmp_path)
            response = await wire.command(pending, "approve", decision_id=pending["decision"]["id"])
            assert response.status_code == 200
            finished = await done(wire, run)
            assert (
                finished["outcome"] == "achieved" and finished["artifact"]["review"] == "accepted"
            )
            assert len(surface.actions) == 3
            assert len(router.requests) == (5 if "canvas" in flags else 3)
            dialog = json.loads(router.requests[-1]["messages"][-1].content)["控件"]
            assert {t["name"] for t in dialog if t["actions"]} == {"保存副本", "返回"}
            assert all(str(original) not in str(m["messages"]) for m in router.requests)
    finally:
        await asyncio.to_thread(surface.close)
    verify(tmp_path)


@pytest.mark.parametrize("dependency_changed", [False, True])
async def test_pixel_approval_survives_unrelated_clock_only(
    logged_in, tmp_path, monkeypatch, dependency_changed
):
    allow_test_vision(monkeypatch)
    router = FerryModel()
    surface = Browser(tmp_path, "canvas&reverse", original=(FIXTURES / "ferry.html").resolve())
    try:
        async with linked(logged_in, surface, tmp_path, router) as (wire, socket):
            status = await wire.status()
            await wire.grant(
                mode="operate", vision_model=status["vision_model"]["key"], confirm_input=True
            )
            run = await wire.start(goal="标记东岸", check="artifact", value=None)
            first = await done(wire, run)
            assert first["decision"]["action"] == "click"
            point = first["decision"]["pointer"]["points"][0]
            location = (point["x"], point["y"]) if dependency_changed else (683, 35)
            capture = surface.native.capture

            def changed(handle):
                picture, origin = capture(handle)
                pixel = picture.getpixel(location)
                picture.putpixel(location, tuple(255 - v for v in pixel))
                return picture, origin

            surface.native.capture = changed
            assert (
                await wire.command(first, "approve", decision_id=first["decision"]["id"])
            ).status_code == 200
            second = await done(wire, run)
            if dependency_changed:
                assert second["state"] == "paused" and second["reason"] == "target_changed"
                assert not surface.actions
            else:
                assert second["state"] == "waiting" and second["decision"]["action"] == "invoke", (
                    second
                )
                assert surface.actions == [{"kind": "click", **point}]
            # Approval checks only the physical footprint on the device. A fresh full
            # frame is requested only after the click actually changed the UI.
            assert socket.images == (2 if dependency_changed else 3)
    finally:
        await asyncio.to_thread(surface.close)


async def test_handover_revise_then_review_preserves_new_place(logged_in, tmp_path):
    from tests.integration.test_computer_changes import change, post

    class Corrected(FerryModel):
        async def stream(self, cfg, **kwargs):
            payload = json.loads(kwargs["messages"][-1].content)
            if payload["目标版本"] == 1:
                assert payload["目标"] == "标记西岸渡口再另存"
                west = next(t for t in payload["控件"] if t["name"].startswith("西岸 · 渡口"))
                self.choices = [{"kind": "invoke", "target_ref": west["target_ref"]}]
                async for item in Scripted.stream(self, cfg, **kwargs):
                    yield item
                return
            assert payload["目标"] == "标记东岸渡口再另存"
            assert "标记西岸渡口再另存" not in str(kwargs["messages"])
            async for item in super().stream(cfg, **kwargs):
                yield item

    model = Corrected()
    surface = Browser(tmp_path, "reverse", original=(FIXTURES / "ferry.html").resolve())
    try:
        async with linked(logged_in, surface, tmp_path, model) as (wire, socket):
            await wire.grant(mode="operate", confirm_input=True)
            run = await wire.start(goal="标记西岸渡口再另存", check="artifact", value=None)
            first = await done(wire, run)
            assert "西岸 · 渡口" in first["decision"]["target"] and not surface.actions
            surface.human = True
            await wire.until(lambda s: s["taken"])
            await asyncio.to_thread(surface.exchange, dict(kind="user", name="柳树湾"))
            paused = await wire.detail(run)
            assert paused["state"] == "paused" and not paused["decision"]
            response = await post(wire, paused, change(paused, goal="标记东岸渡口再另存"))
            assert response.is_success, response.text
            changed = response.json()
            assert changed["state"] == "paused" and changed["goal_rev"] == 2
            assert (await wire.command(changed, "resume")).status_code == 409
            assert (
                await wire.command(first, "approve", decision_id=first["decision"]["id"])
            ).status_code == 409
            surface.human = False
            await wire.until(lambda s: not s["taken"] and s["ready"])
            assert not surface.actions and len(model.requests) == 1
            assert (await wire.command(changed, "resume")).is_success
            for index, expected in enumerate(("东岸 · 渡口", "另存副本", "保存副本", "review")):
                row = await done(wire, run)
                assert row["state"] == "waiting" and row["goal_rev"] == 2
                assert len(surface.actions) == index
                decision = row["decision"]
                if expected == "review":
                    assert decision["kind"] == "review"
                    verify(tmp_path, handover=True)
                else:
                    assert decision["kind"] == "input" and expected in decision["target"]
                assert (await wire.command(row, "approve", decision_id=decision["id"])).is_success
            final = await done(wire, run)
            assert final["outcome"] == "achieved" and final["seq"] == 3 and len(model.requests) == 4
            assert not socket.images
    finally:
        await asyncio.to_thread(surface.close)
    verify(tmp_path, handover=True)


async def test_slow_click_and_unrelated_clock_need_fresh_evidence_before_continuing(
    logged_in, tmp_path, monkeypatch
):
    allow_test_vision(monkeypatch)
    router = FerryModel()
    surface = Browser(tmp_path, "canvas&reverse", original=(FIXTURES / "ferry.html").resolve())
    deferred = []

    def defer(handle, action, points, allowed):
        assert allowed() and not deferred
        deferred.append((handle, action, points))

    def clock(handle):
        picture, origin = surface._image(handle)
        if deferred:
            picture.putpixel((1, 1), (220, 50, 96))
        return picture, origin

    surface.native.pointer = defer
    surface.native.capture = clock
    try:
        async with linked(logged_in, surface, tmp_path, router, frames=True) as (wire, socket):
            status = await wire.status()
            await wire.grant(mode="operate", vision_model=status["vision_model"]["key"])
            run = await wire.start(
                goal="给东岸渡口标记一次并保存副本", check="artifact", value=None
            )
            uncertain = await done(wire, run)
            assert uncertain["decision"]["kind"] == "uncertain", uncertain
            assert len(deferred) == 1 and not surface.actions and len(router.requests) == 3
            assert not list(tmp_path.glob("*.json"))
            # The original input finally takes effect. The next turn must see it.
            await asyncio.to_thread(surface._pointer, *deferred[0], lambda: True)
            response = await wire.command(
                uncertain, "approve", decision_id=uncertain["decision"]["id"]
            )
            assert response.is_success
            ready = await done(wire, run)
            assert ready["decision"]["kind"] == "review", ready
            assert [a["kind"] for a in surface.actions] == ["click", "invoke", "invoke"]
            verify(tmp_path)
            assert (
                await wire.command(ready, "approve", decision_id=ready["decision"]["id"])
            ).is_success
            assert (await done(wire, run))["outcome"] == "achieved"
            assert len(deferred) == 1
    finally:
        await asyncio.to_thread(surface.close)
    verify(tmp_path)


@pytest.mark.parametrize("check", ["artifact", "copy"])
async def test_a_second_run_cannot_inherit_a_save_that_is_still_in_progress(
    logged_in, tmp_path, check
):
    router = FerryModel()
    original = (FIXTURES / "ferry.html").resolve() if check == "artifact" else None
    surface = Browser(tmp_path, "reverse", original=original)
    try:
        async with linked(logged_in, surface, tmp_path, router, frames=True) as (wire, socket):
            await wire.grant(mode="operate", confirm_input=True)
            first = await wire.start(goal="给东岸渡口加标记后另存", check=check, value=None)
            for _ in range(2):
                row = await done(wire, first)
                assert row["decision"]["kind"] == "input"
                assert (
                    await wire.command(row, "approve", decision_id=row["decision"]["id"])
                ).is_success
            save = await done(wire, first)
            assert save["decision"]["target"].endswith("保存副本")
            assert not list(tmp_path.glob("*.json"))
            second = await wire.start(goal="把另一条路线另存", check=check, value=None)
            blocked = await done(wire, second)
            assert blocked["state"] == "paused" and not blocked["decision"]
            assert blocked["reason"] == ("output_occupied" if original else "copy_exists")
            assert len(router.requests) == 3 and len(surface.actions) == 2
            assert (
                await wire.command(save, "approve", decision_id=save["decision"]["id"])
            ).is_success
            result = await done(wire, first)
            if original:
                assert result["decision"]["kind"] == "review"
                verify(tmp_path)
                assert (
                    await wire.command(result, "approve", decision_id=result["decision"]["id"])
                ).is_success
                result = await done(wire, first)
            assert result["outcome"] == "achieved"
            assert (await wire.command(blocked, "resume")).is_success
            assert (await done(wire, second))["state"] == "paused"
            assert len(surface.actions) == 3 and len(router.requests) == 3
    finally:
        await asyncio.to_thread(surface.close)
    verify(tmp_path)
