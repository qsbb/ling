"""Driver boundaries without a live desktop or real user input."""

from __future__ import annotations

import ctypes
import io
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from connectors.desktop.__main__ import computer_url
from connectors.desktop.computer import Computer, Journal, operation
from connectors.desktop.computer_surface import (
    CopyWitness,
    NotCalled,
    Partial,
    Scene,
    Unavailable,
    encode,
    signature,
)
from connectors.desktop.computer_win32 import Native, _Input, absolute
from connectors.desktop.computer_windows import WindowsSurface, public
from connectors.sdk.desktop_input import idle, input_slot
from PIL import Image

from ling.contracts import computer_use as c
from ling.domains.desktop.execution import confirmation, pointer_preview


def test_transport_requires_encryption_outside_loopback():
    assert (
        computer_url(httpx.URL("https://ling.example:8443"))
        == "wss://ling.example:8443/v1/desktop/companion/computer"
    )
    for host in ("127.0.0.1", "[::1]", "localhost"):
        assert computer_url(httpx.URL(f"http://{host}:8080")).startswith("ws://")
    for host in ("localhost.other.example", "192.0.2.1", "ling.example"):
        with pytest.raises(ValueError):
            computer_url(httpx.URL(f"http://{host}"))


def test_downsample_crop_and_negative_second_monitor(monkeypatch):
    monkeypatch.setattr(c, "MAX_PIXELS", 100 * 50)
    canvas = Image.new("RGB", (200, 100), "blue")
    canvas.info["comment"] = "local"
    projection, png = encode(canvas, (-1680, -240))
    assert Image.open(io.BytesIO(png)).size == (100, 50)
    assert projection.physical(c.Point(x=0, y=0)) == (-1679, -239)
    assert projection.physical(c.Point(x=99, y=49)) == (-1481, -141)
    with pytest.raises(NotCalled):
        projection.physical(c.Point(x=100, y=0))
    with pytest.raises(Unavailable):
        projection.crop(c.Crop(x=99, y=0, width=2, height=1))
    area = projection.crop(c.Crop(x=30, y=15, width=40, height=20))
    detail, _ = encode(canvas, (-1680, -240), area)
    assert detail.sent == (80, 40)
    assert detail.physical(c.Point(x=0, y=0)) == (-1620, -210)
    assert detail.physical(c.Point(x=79, y=39)) == (-1541, -171)
    assert detail.crop(c.Crop(x=5, y=1, width=10, height=30)) == (65, 31, 10, 30)
    for x in [-1920, -1, 0, 1919]:
        assert absolute(x, -1920, 3840) * 3840 // 65536 == x + 1920
    with pytest.raises(NotCalled):
        absolute(1920, -1920, 3840)


@pytest.mark.parametrize("kind", ["click", "drag", "scroll"])
def test_approval_and_actual_window_points_agree_without_exposing_monitor(kind):
    from connectors.desktop.computer_surface import Projection

    projection = Projection(-2100, -750, 900, 600, (510, 117, 341, 279), (157, 98))
    frame = c.Frame(
        frame_id="a",
        width=157,
        height=98,
        format="png",
        byte_length=20,
        window=c.WindowRegion(width=900, height=600, area=projection.area),
    )
    first, last = c.Point(x=0, y=0), c.Point(x=156, y=97)
    if kind == "drag":
        action = c.Drag(kind="drag", points=[first, c.Point(x=87, y=66), last])
    elif kind == "click":
        action = c.Click(kind="click", point=last, button="right")
    else:
        action = c.Scroll(kind="scroll", point=first, ticks=-2)
    preview, text = pointer_preview(frame, action)
    assert "窗口 900 × 600" in text
    assert "-2100" not in text and "-750" not in preview.model_dump_json()
    scene = Scene("document", [], projection=projection)
    assert [(p.x - 2100, p.y - 750) for p in preview.points] == scene.points(action)
    # The same image from a new offset cannot consume approval for the old location.
    obs = SimpleNamespace(frame=frame, scene_ref="same", targets=[])
    before = confirmation(obs, action)
    shifted = projection.area.model_copy(update={"x": 500})
    frame.window = c.WindowRegion(width=900, height=600, area=shifted)
    assert confirmation(obs, action) != before
    frame.window = None
    preview, text = pointer_preview(frame, action)
    assert preview is None and "图像 157 × 98" in text


def test_invalid_window_region_cannot_create_an_approval():
    with pytest.raises(ValueError):
        c.WindowRegion(width=900, height=300, area=c.Crop(x=100, y=60, width=801, height=80))
    with pytest.raises(ValueError):
        c.WindowRegion(width=900, height=300, area=c.Crop(x=100, y=60, width=800, height=241))


def test_visual_target_rechecks_origin_roi_and_document_but_not_clock():
    canvas = Image.new("RGB", (200, 100), "blue")
    old = Scene("map", [], image=canvas, projection=encode(canvas, (0, 0))[0])
    action = c.Click(kind="click", point=c.Point(x=2, y=30))
    assert not old.unchanged(replace(old, document="map2"), action)
    assert not old.unchanged(replace(old, origin=(-200, 0)), action)
    assert not old.unchanged(replace(old, image=canvas.resize((100, 50))), action)
    new = replace(old, image=canvas.copy())
    new.image.putpixel((199, 99), (200, 0, 0))
    assert old.unchanged(new, action)
    new.image.putpixel((2, 31), (200, 0, 0))
    assert not old.unchanged(new, action)


def fake_native():
    native = object.__new__(Native)
    native.foreground = lambda: 4
    native.pressed = lambda _: 0
    native.top = lambda handle, mode: handle
    native.hit = lambda point: 4
    native.metric = {76: -1920, 77: -1080, 78: 3840, 79: 2160}.get
    return native


def test_drag_takeover_releases_only_our_button_and_never_moves_again():
    native = fake_native()
    assert ctypes.sizeof(_Input) == (40 if ctypes.sizeof(ctypes.c_size_t) == 8 else 28)
    sent = []

    def record(events):
        sent.extend(event.body.mouse.flags for event in events)
        return len(events)

    native._send = record
    points = [(0, 0), (1, 1), (2, 2)]
    action = c.Drag(kind="drag", points=[c.Point(x=x, y=y) for x, y in points])
    native.hit = lambda point: 7 if point.x == 2 else 4
    with pytest.raises(NotCalled):
        native.pointer(4, action, points, lambda: True)
    assert sent == []
    native.hit = lambda point: 4
    with pytest.raises(Partial):
        native.pointer(4, action, points, lambda: len(sent) < 3)
    assert sent == [0xC001, 2, 0xC001, 4]


def test_keys_release_own_modifiers_on_partial_and_never_append_enter():
    native = fake_native()
    sent = []

    def send(events):
        sent.extend((e.body.key.vk, e.body.key.scan, e.body.key.flags) for e in events)
        return len(events)

    native._send = send
    native.keys(4, c.Edit(kind="type_text", target_ref="t", text="东🌱"), lambda: True)
    assert len(sent) == 6 and all(vk == 0 for vk, _, _ in sent)
    assert [flags for _, _, flags in sent] == [4, 6] * 3
    with pytest.raises(NotCalled):
        native.keys(4, c.Edit(kind="type_text", target_ref="t", text="x\n"), lambda: True)
    sent.clear()
    native._send = lambda events: send(events[:1])
    with pytest.raises(Partial):
        native.keys(4, c.Key(kind="key", key="Ctrl+S", target_ref="t"), lambda: True)
    assert sent == [(17, 0, 0), (17, 0, 2)]


def test_copy_witness_never_follows_links_or_credits_preexisting_files(tmp_path):
    target = tmp_path / "副本.json"
    existing = tmp_path / "原件.json"
    existing.write_text("old")
    with pytest.raises(ValueError):
        CopyWitness(existing)
    check = CopyWitness(target)
    assert check.output_ref == CopyWitness(target).output_ref
    assert check.output_ref != CopyWitness(tmp_path / "另存.json").output_ref
    assert "副本" not in check.output_ref
    assert not check.read("run_a")
    target.symlink_to(existing)
    assert check.read("run_a") == "copy_exists"
    target.unlink()
    target.touch()
    assert check.read("run_a") == "copy_exists"
    target.write_text("new")
    assert check.read("run_a") == "copy_created"
    assert check.read("run_b") == "copy_exists"


class Field:
    scope = c.Scope(scope_ref="local", kind="field", label="示例", actions=["set_value"])

    def __init__(self):
        self.value = "original"
        self.calls = 0
        self.human = False
        self.document = "map"
        self.failure = False
        self.captures = 0

    def taken(self):
        return self.human

    def monitor(self, active):
        self.active = active

    def available(self):
        return True

    def capture(self, watch):
        self.captures += 1
        target = c.Target(
            target_ref="edit",
            state_ref=signature(self.value),
            role="Edit",
            name="示例",
            actions=["set_value"],
        )
        return Scene(
            self.document,
            [target],
            check_result="value_matches" if self.value == watch.value else "",
        )

    def execute(self, scene, action, watch, allowed):
        assert allowed() and not idle()
        self.calls += 1
        self.value = watch.value
        if self.failure:
            raise TimeoutError
        return "verified", "value_matches"


def driver(tmp_path):
    return Computer(
        Field(),
        Journal(tmp_path / "local.db"),
        c.Welcome(type="welcome", version="computer.v1", epoch=5, pairing_rev=2),
    )


def request(computer, **kw):
    values = dict(
        type="watch",
        run_id="map",
        run_revision=2,
        epoch=5,
        watch_id="watch",
        scope_ref="local",
        grant_revision=1,
        request_ref=computer.pulse().request_ref,
        remaining_ms=10000,
        pixels=False,
        check="value",
        value="东岸·新内容",
        mode="field",
    )
    return c.Watch.model_validate({**values, **kw})


def prepare(computer):
    obs, frame = computer.capture(request(computer))
    assert not frame and not obs.issue
    assert computer.surface.value not in obs.model_dump_json()
    return c.Prepare(
        type="prepare",
        op_id="write",
        run_id="map",
        run_revision=2,
        epoch=5,
        seq=1,
        obs_id=obs.obs_id,
        watch_id=obs.watch_id,
        action=c.Edit(kind="set_value", target_ref="edit", material="selected"),
    )


def permit(computer):
    ready = computer.prepare(prepare(computer))
    assert not ready.problem
    return c.Permit(type="permit", **operation(ready), ready_id=ready.ready_id, remaining_ms=10000)


@pytest.mark.parametrize(
    "invalid",
    [
        dict(scope_ref="other"),
        dict(epoch=6),
        dict(pixels=True),
        dict(mode="operate"),
        dict(mode="read"),
        dict(request_ref="unknown"),
        dict(check="review"),
    ],
)
def test_bad_watch_cannot_acquire_a_frame(tmp_path, invalid):
    computer = driver(tmp_path)
    with pytest.raises(ValueError):
        computer.capture(request(computer, **invalid))
    assert not computer.surface.captures


def test_private_controls_and_unequal_target(tmp_path):
    assert not public(SimpleNamespace())
    assert not public(SimpleNamespace(element=SimpleNamespace(CurrentIsPassword=True)))
    computer = driver(tmp_path)
    p = prepare(computer)
    assert (
        computer.prepare(
            p.model_copy(
                update={"action": c.Edit(kind="set_value", target_ref="edit", text="other")}
            )
        ).problem
        == "stale"
    )
    computer.surface.value = "接管时改过"
    assert computer.prepare(p).problem == "stale"
    assert not computer.surface.calls


@pytest.mark.parametrize(
    "change", ["taken", "stop", "busy", "same_title", "edit", "expired", "ready"]
)
def test_last_moment_change_prevents_input(tmp_path, change):
    computer = driver(tmp_path)
    msg = permit(computer)
    if change == "taken":
        computer.surface.human = True
    if change == "stop":
        computer.stop.set()
    if change == "same_title":
        computer.surface.document = "different_id"
    if change == "edit":
        computer.surface.value = "已更新"
    if change == "expired":
        computer.ready_at -= 20
    if change == "ready":
        msg.ready_id = "other"
    if change == "busy":
        with input_slot() as first, input_slot() as second:
            assert first and not second
            result = computer.perform(msg)
    else:
        result = computer.perform(msg)
    assert result.dispatch == "not_called" and not computer.surface.calls
    assert idle()


@pytest.mark.parametrize("failure", [False, True])
def test_input_receipts_survive_restart_without_any_material_or_replay(tmp_path, failure):
    computer = driver(tmp_path)
    computer.surface.failure = failure
    msg = permit(computer)
    result = computer.perform(msg)
    assert result.effect == ("unknown" if failure else "verified")
    assert computer.perform(msg) == result
    assert computer.surface.calls == 1
    restarted = driver(tmp_path)
    query = c.Query(type="status", **{**operation(msg), "epoch": 6}, original_epoch=5)
    assert restarted.status(query).receipt == result
    assert restarted.journal.read(3, msg.op_id) is None
    assert computer.surface.value.encode() not in (tmp_path / "local.db").read_bytes()
    restarted.journal.forget(2, msg.op_id)
    assert restarted.status(query).receipt is None
    assert restarted.perform(msg).dispatch == "not_called"


def test_crash_after_reservation_is_unknown(tmp_path):
    first = driver(tmp_path)
    msg = permit(first)
    assert first.journal.reserve(2, msg)
    assert not first.journal.reserve(2, msg)
    after = driver(tmp_path)
    assert after.perform(msg).effect == "unknown"
    assert after.surface.calls == 0


def test_value_readback_stops_at_partial_or_other_document():
    watch = SimpleNamespace(value="东岸渡口")
    action = c.Edit(kind="set_value", material="selected", target_ref="field")
    driver = object.__new__(WindowsSurface)
    old = Scene("a", [], nodes={"field": object(), "before:field": "旧稿"})
    after = Scene("a", [], nodes={"field": object(), "before:field": "东岸"})
    driver.capture = lambda _: after
    with pytest.raises(Partial):
        driver._verify(old, watch, action, lambda: True)
    after.nodes["before:field"] = watch.value
    assert driver._verify(old, watch, action, lambda: True) == ("verified", "value_matches")
    driver.capture = lambda _: replace(after, document="b")
    assert driver._verify(old, watch, action, lambda: True) == ("unknown", "")


def test_insertion_verifies_the_whole_edit_not_a_repeated_truncated_preview():
    from connectors.desktop.computer_windows import inserted

    sample = "a" * 4096 + "渡口" * 128
    assert inserted(sample, sample + "渡口", "渡口")
    assert inserted("abc", "aabcbc", "abc")
    assert not inserted(sample, sample, "渡口")
    assert not inserted("abc", "aaac", "b")
    assert not inserted("abc", "axzc", "z")
    assert not inserted("abc", "abca", "b")


def test_local_handback_requires_inactive_session_and_explicit_key():
    import threading

    native = fake_native()
    native._lock = threading.RLock()
    native._active = native._taken = False
    native._ours = 0
    now = 7
    native._input_time = lambda: now
    native.monitor(True)
    assert not native.taken()
    now = 8
    native._ours = now
    assert not native.taken()
    now = 9
    assert native.taken()
    native.pressed = lambda code: 0x8000 if code == 0x78 else 0
    assert native.taken()
    native.monitor(False)
    assert not native.taken()
    native.pressed = lambda code: 0x8000 if code == 0x77 else 0
    assert native.taken()


@pytest.mark.parametrize("phase", ["observe", "prepare", "permit"])
def test_composition_at_any_preflight_is_not_a_possible_write(tmp_path, phase):
    computer = driver(tmp_path)

    def pending(_watch):
        raise Unavailable("composing")

    if phase == "observe":
        computer.surface.capture = pending
        obs, frame = computer.capture(request(computer))
        assert obs.issue == "composing" and not obs.targets and not frame
    elif phase == "prepare":
        message = prepare(computer)
        computer.surface.capture = pending
        assert computer.prepare(message).problem == "composing"
    else:
        message = permit(computer)
        computer.surface.capture = pending
        result = computer.perform(message)
        assert result.dispatch == "not_called" and computer.perform(message) == result
    assert not computer.surface.calls


@pytest.mark.parametrize(
    "effect, proof",
    [
        ("observed", "value_matches"),
        ("observed", "copy_created"),
        ("verified", "control_changed"),
        ("verified", "scene_changed"),
        ("unknown", "value_matches"),
    ],
)
def test_receipt_must_distinguish_observed_changes_from_verified_writes(effect, proof):
    with pytest.raises(ValueError):
        c.Receipt(
            type="receipt",
            op_id="edit",
            run_id="run",
            run_revision=1,
            seq=2,
            epoch=3,
            dispatch="returned",
            effect=effect,
            proof=proof,
        )


def test_drag_checks_middle_of_each_segment_but_not_rest_of_canvas():
    canvas = Image.new("RGB", (200, 140), "blue")
    old = Scene("map", [], image=canvas, projection=encode(canvas, (0, 0))[0])
    drag = c.Drag(kind="drag", points=[c.Point(x=x, y=y) for x, y in [(8, 8), (188, 80), (8, 120)]])
    new = replace(old, image=canvas.copy())
    new.image.putpixel((90, 74), (10, 0, 1))
    assert old.unchanged(new, drag)
    for xy in [(98, 44), (98, 100)]:
        middle = replace(old, image=canvas.copy())
        middle.image.putpixel(xy, (10, 0, 1))
        assert not old.unchanged(middle, drag)


def test_drag_never_presses_across_an_unselected_window_in_the_middle():
    native = fake_native()
    points = [(-100, 20), (100, 20)]
    action = c.Drag(kind="drag", points=[c.Point(x=x + 100, y=y) for x, y in points])
    native.hit = lambda p: 5 if p.x == 43 else 4
    native._send = lambda events: pytest.fail("must not press the mouse")
    with pytest.raises(NotCalled):
        native.pointer(4, action, points, lambda: True)


def test_popup_during_drag_aborts_before_next_leg_and_releases():
    native = fake_native()
    points = [(12, 24), (63, 42), (127, 42)]
    action = c.Drag(kind="drag", points=[c.Point(x=x, y=y) for x, y in points])
    sent = []

    def send(events):
        sent.extend(e.body.mouse.flags for e in events)
        return len(events)

    native._send = send
    native.hit = lambda p: 7 if len(sent) >= 3 and p.x == 81 else 4
    with pytest.raises(Partial):
        native.pointer(4, action, points, lambda: True)
    assert sent == [0xC001, 2, 0xC001, 4]


@pytest.mark.parametrize("stage", ["prepare", "perform"])
def test_expired_observation_is_never_authority_for_input(tmp_path, monkeypatch, stage):
    from connectors.desktop import computer as driver_module

    now = [1.0]
    monkeypatch.setattr(driver_module, "monotonic", lambda: now[0])
    computer = driver(tmp_path)
    message = prepare(computer)
    now[0] = 10.5
    if stage == "perform":
        ready = computer.prepare(message)
        assert not ready.problem
        msg = c.Permit(
            type="permit", **operation(ready), ready_id=ready.ready_id, remaining_ms=10000
        )
    before = computer.surface.captures
    now[0] = 11.1
    if stage == "prepare":
        assert computer.prepare(message).problem
    else:
        assert computer.perform(msg).dispatch == "not_called"
    assert computer.surface.captures == before
    assert computer.surface.calls == 0


def test_lease_renewal_is_single_use_bound_and_cannot_revive_a_stopped_watch(tmp_path, monkeypatch):
    from connectors.desktop import computer as driver_module

    now = [1.0]
    monkeypatch.setattr(driver_module, "monotonic", lambda: now[0])
    computer = Computer(
        Field(),
        Journal(tmp_path / "renew.db"),
        c.Welcome(type="welcome", version="computer.v2", epoch=5, pairing_rev=2),
    )
    watch = request(computer, goal_rev=2)
    computer.capture(watch)
    now[0] = 8.0
    msg = c.Renew(
        type="renew",
        epoch=5,
        run_id=watch.run_id,
        run_revision=watch.run_revision,
        watch_id=watch.watch_id,
        goal_rev=2,
        request_ref=computer.pulse().request_ref,
        remaining_ms=10000,
    )
    assert not computer.renew(msg.model_copy(update={"goal_rev": 1}))
    assert computer.renew(msg)
    assert not computer.renew(msg)
    now[0] = 11.5
    assert computer.valid(float("inf"))
    later = msg.model_copy(update={"request_ref": computer.pulse().request_ref})
    computer.stop.set()
    assert not computer.renew(later)
    computer.stop.clear()
    now[0] = 18.0
    assert not computer.renew(later)
    assert not computer.valid(float("inf"))


def test_point_confirmation_binds_document_state_and_every_path_pixel_but_ignores_clock():
    from connectors.desktop.computer_surface import Projection

    projection = Projection(-1920, 1, 400, 300, (20, 20, 360, 260), (360, 260))
    scene = Scene("document", [], image=Image.new("RGB", (400, 300), "blue"), projection=projection)
    action = c.Drag(kind="drag", points=[c.Point(x=10, y=60), c.Point(x=340, y=60)])
    expected = scene.dependency(action)
    fresh = replace(scene, image=scene.image.copy())
    fresh.image.putpixel((398, 299), (255, 255, 255))
    assert fresh.dependency(action) == expected
    assert scene.unchanged(fresh, action)
    assert replace(fresh, document="another").dependency(action) != expected
    assert replace(fresh, projection=replace(projection, left=0)).dependency(action) != expected
    fresh.image.putpixel((192, 80), (255, 0, 0))
    assert fresh.dependency(action) != expected
    assert not scene.unchanged(fresh, action)


def test_identical_visual_observations_drop_the_frame_and_tree_only_for_the_same_running_task(
    tmp_path,
    monkeypatch,
):
    from connectors.desktop import computer_surface

    encoded = []

    def compress(*args):
        encoded.append(True)
        return encode(*args)

    monkeypatch.setattr(computer_surface, "encode", compress)

    class Visual(Field):
        scope = c.Scope(
            scope_ref="local", kind="window", label="地图", actions=["click"], pixels=True
        )
        picture = Image.new("RGB", (800, 600), "navy")
        label = "渡口"
        origin = (0, 0)

        def capture(self, watch):
            self.captures += 1
            return Scene(
                "map",
                [
                    c.Target(
                        target_ref="place", state_ref="s", name=self.label, role="Text", actions=[]
                    )
                ],
                image=self.picture.copy(),
                origin=self.origin,
            )

    surface = Visual()
    computer = Computer(
        surface,
        Journal(tmp_path / "wait.db"),
        c.Welcome(type="welcome", version="computer.v2", epoch=5, pairing_rev=2),
    )

    def grab(**kw):
        if computer.watch:
            computer.unwatch()
            computer.stop.clear()
        return computer.capture(
            request(
                computer, goal_rev=1, mode="operate", pixels=True, check="explore", value=None, **kw
            )
        )

    first, png = grab()
    same, empty = grab(compare_previous=True, viewport=first.frame.frame_id)
    assert png and same.unchanged and not empty and not same.frame and not same.targets
    assert computer.scene is None
    assert same.scene_ref == first.scene_ref and same.capture_seq > first.capture_seq
    for _ in range(3):
        empty, data = grab(compare_previous=True, viewport=first.frame.frame_id)
        assert empty.unchanged and empty.scene_ref == first.scene_ref and not data
        assert computer.scene is None and not empty.targets and not empty.frame
    assert surface.captures == 5 and len(encoded) == 2
    surface.picture.putpixel((10, 10), (255, 0, 0))
    changed, png = grab(compare_previous=True, viewport=first.frame.frame_id)
    assert not changed.unchanged and png and changed.targets and len(encoded) == 3
    surface.label = "停运"
    labels, _ = grab(compare_previous=True, viewport=changed.frame.frame_id)
    assert labels.targets[0].name == "停运" and len(encoded) == 4
    surface.origin = (-1280, 0)
    moved, _ = grab(compare_previous=True, viewport=labels.frame.frame_id)
    assert moved.frame and not moved.unchanged and len(encoded) == 5
    revised, _ = grab(compare_previous=True, run_revision=3)
    assert revised.frame and revised.targets and len(encoded) == 6
    other, data = grab(run_id="other", compare_previous=True)
    assert len(encoded) == 7
    assert not other.unchanged and data == png.replace(
        changed.frame.frame_id.encode(), other.frame.frame_id.encode()
    )


@pytest.mark.parametrize("kind", ["click", "drag", "scroll", "invoke"])
def test_only_a_target_change_can_support_a_new_attempt_after_an_input(kind):
    canvas = Image.new("RGB", (320, 200), "white")
    projection, _ = encode(canvas, (-640, 15), (40, 20, 240, 150))
    target = c.Target(
        target_ref="button", state_ref="before", role="Button", name="保存", actions=["invoke"]
    )
    old = Scene(
        "map",
        [target],
        nodes={"button": object()},
        image=canvas,
        origin=(-640, 15),
        projection=projection,
    )
    point = c.Point(x=45, y=40)
    action = {
        "click": c.Click(kind="click", point=point),
        "drag": c.Drag(kind="drag", points=[point, c.Point(x=225, y=40)]),
        "scroll": c.Scroll(kind="scroll", point=point, ticks=1),
        "invoke": c.Invoke(kind="invoke", target_ref="button"),
    }[kind]
    driver = object.__new__(WindowsSurface)
    fresh = replace(old, image=canvas.copy(), projection=None)
    driver.capture = lambda _: fresh
    fresh.image.putpixel((310, 4), (0, 0, 0))
    assert driver._verify(old, None, action, lambda: True) == ("unknown", "")
    if kind == "invoke":
        fresh.targets = [target.model_copy(update={"state_ref": "saved"})]
        proof = "control_changed"
    else:
        fresh.image.putpixel((158 if kind == "drag" else 85, 60), (0, 0, 0))
        proof = "scene_changed"
        fresh.origin = (0, 0)
        assert driver._verify(old, None, action, lambda: True) == ("unknown", "")
        fresh.origin = old.origin
    assert driver._verify(old, None, action, lambda: True) == ("observed", proof)
    assert driver._verify(old, None, action, lambda: False) == ("unknown", "")


def test_wait_stamp_compares_the_authorized_crop_and_all_control_and_output_metadata():
    canvas = Image.new("RGB", (1080, 720), "navy")
    original = Scene("map", [], image=canvas, surface_ref="surface", output_ref="slot")
    region = (20, 30, 900, 640)
    before = original.wait_stamp(region)
    assert before
    canvas.putpixel((5, 719), (255, 0, 0))
    assert original.wait_stamp(region) == before
    for change in (
        dict(surface_ref="other"),
        dict(output_ref="another"),
        dict(check_result="copy_created"),
        dict(artifact=c.ArtifactRead(original="same", output="missing")),
        dict(document="another"),
        dict(origin=(-1, -1)),
        dict(truncated=True),
    ):
        assert replace(original, **change).wait_stamp(region) != before
    assert original.wait_stamp((20, 31, 900, 640)) != before
    assert replace(original, image=canvas.convert("P")).wait_stamp(region) is None
    canvas.putpixel((919, 669), (255, 0, 0))
    assert original.wait_stamp(region) != before


@pytest.mark.parametrize("event", ["stop", "expire"])
def test_discard_late_capture_before_processing_the_scene(tmp_path, event, monkeypatch):
    computer = driver(tmp_path)
    capture = computer.surface.capture

    def stalled(watch):
        scene = capture(watch)
        if event == "stop":
            computer.stop.set()
        else:
            computer.deadline = 0
        return scene

    def unexpected(*args, **kwargs):
        pytest.fail("the watch ended before scene preparation")

    monkeypatch.setattr(computer.surface, "capture", stalled)
    monkeypatch.setattr(Scene, "message", unexpected)
    obs, data = computer.capture(request(computer))
    assert not obs.targets and not data and obs.issue == "timeout"
    assert computer.scene is computer.obs is None
