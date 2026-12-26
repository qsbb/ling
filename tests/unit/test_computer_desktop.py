"""A dedicated desktop with fake window handles. Never switch real windows or launch apps."""

from __future__ import annotations

import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from connectors.desktop import computer_windows
from connectors.desktop.computer_surface import NotCalled, Unavailable
from connectors.desktop.computer_windows import Window, WindowsSurface, file_id

from ling.contracts import computer_use as c


def item(kind, name, rid):
    info = SimpleNamespace(
        element=SimpleNamespace(CurrentIsPassword=False),
        name=name,
        control_type=kind,
        automation_id="",
        runtime_id=(rid,),
    )
    return SimpleNamespace(
        element_info=info,
        is_visible=lambda: True,
        is_enabled=lambda: True,
        has_keyboard_focus=lambda: False,
        descendants=lambda: [],
    )


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    roots = {}
    for hwnd, title in enumerate(["公告栏", "路线图", "临时说明", "绘图板"], 1):
        root = item("Window", title, hwnd)
        root.win = Window(hwnd, 120 + hwnd, 10.0 + hwnd, (hwnd,), tmp_path / f"local{hwnd}.exe")
        roots[hwnd] = root
    roots[1].descendants = lambda: [item("Text", "东岸首班 08:40", 11)]
    roots[2].descendants = lambda: [item("Text", "西岸首班 08:05", 22)]
    monkeypatch.setattr(Window, "of", lambda root: root.win)
    selected = {"map": roots[2].win, "board": roots[1].win}
    calls = []

    def activate(handle):
        calls.append(handle)
        native.active = handle
        return True

    native = SimpleNamespace(
        active=1,
        activate=activate,
        available=lambda: True,
        foreground=lambda: native.active,
        visible=lambda hwnd: hwnd in roots,
        taken=lambda: False,
        monitor=lambda active: None,
        ready_for_input=lambda hwnd: native.active == hwnd,
        top=lambda hwnd, mode: hwnd,
    )
    scope = c.Scope(scope_ref="local", label="渡口", kind="desktop", actions=["switch", "launch"])
    surface = WindowsSurface(native, selected, scope, None, None, {})
    surface.root = roots.__getitem__
    return SimpleNamespace(surface=surface, native=native, roots=roots, calls=calls)


@pytest.fixture
def watch():
    return c.Watch(
        type="watch",
        watch_id="watch",
        request_ref="request",
        epoch=1,
        scope_ref="local",
        run_id="run",
        run_revision=1,
        grant_revision=1,
        remaining_ms=30000,
        mode="operate",
        check="review",
        pixels=False,
    )


SWITCH = c.Invoke(kind="switch", target_ref="map")
LAUNCH = c.Invoke(kind="launch", target_ref="draw")


def test_only_shared_titles_are_available_before_switching(workspace, watch):
    surface = workspace.surface
    before = surface.capture(watch.model_copy(update={"mode": "read"}))
    assert before.target("map").actions == []
    assert {t.name for t in before.targets} == {"公告栏", "路线图", "东岸首班 08:40"}
    current = surface.capture(watch)
    assert current.target("map").actions == ["switch"]
    assert surface.execute(current, SWITCH, watch, lambda: True) == ("observed", "scene_changed")
    assert workspace.calls == [2]
    assert {t.name for t in surface.capture(watch).targets} == {
        "公告栏",
        "路线图",
        "西岸首班 08:05",
    }
    workspace.native.active = 3
    with pytest.raises(Unavailable):
        surface.capture(watch)


def test_switch_binds_full_title_even_if_displayed_prefix_did_not_change(workspace, watch):
    surface = workspace.surface
    target = workspace.roots[2].element_info
    target.name = "渡口" * 81 + "今天"
    before = surface.capture(watch)
    target.name = "渡口" * 81 + "明天"
    after = surface.capture(watch)
    assert before.target("map").name == after.target("map").name
    assert not before.unchanged(after, SWITCH)


@pytest.mark.parametrize("change", ["replaced", "hidden", "private", "renamed"])
def test_switch_rechecks_selected_destination_before_activation(workspace, watch, change):
    surface = workspace.surface
    before = surface.capture(watch)
    root = workspace.roots[2]
    if change == "replaced":
        root.win = replace(root.win, started=100.0)
    elif change == "hidden":
        workspace.native.visible = lambda hwnd: hwnd != 2
    elif change == "private":
        root.element_info.element.CurrentIsPassword = True
    else:
        root.element_info.name = "另一张图"
    with pytest.raises(NotCalled):
        surface.execute(before, SWITCH, watch, lambda: True)
    assert not workspace.calls


def test_protection_change_while_reading_a_background_title(workspace, watch):
    class Protected:
        element = SimpleNamespace(CurrentIsPassword=False)

        @property
        def name(self):
            self.element.CurrentIsPassword = True
            return "不应传递的标题"

    workspace.roots[2].element_info = Protected()
    scene = workspace.surface.capture(watch)
    assert {t.name for t in scene.targets} == {"公告栏", "东岸首班 08:40"}


@pytest.mark.parametrize("destination", ["another_app", "sibling", "owned_dialog"])
def test_switch_verifies_the_requested_window_or_its_own_dialog(workspace, watch, destination):
    surface = workspace.surface
    other = workspace.roots[3]
    target = surface.windows["map"]
    if destination != "another_app":
        other.win = replace(
            other.win, pid=target.pid, started=target.started, executable=target.executable
        )
    if destination == "owned_dialog":
        workspace.native.top = lambda hwnd, mode: 2 if hwnd == 3 and mode == 3 else hwnd
    else:
        surface.windows["note"] = other.win
    before = surface.capture(watch)
    activate = workspace.native.activate
    workspace.native.activate = lambda handle: activate(3)
    result = surface.execute(before, SWITCH, watch, lambda: True)
    assert result == (
        ("observed", "scene_changed") if destination == "owned_dialog" else ("unknown", "")
    )


@pytest.mark.parametrize("event", ["new", "other", "changed", "closed"])
def test_launch_only_attributes_the_selected_new_process(
    workspace, watch, tmp_path, monkeypatch, event
):
    surface = workspace.surface
    executable = tmp_path / "画板.exe"
    executable.write_bytes(b"demo")
    surface.apps["draw"] = (executable, file_id(executable))
    before = surface.capture(watch)
    assert before.target("draw").name == "画板"
    opened = workspace.roots[4]
    opened.win = replace(opened.win, executable=executable)
    calls = []

    def launch(argv, *, cwd, shell):
        assert argv == [str(executable)] and cwd == tmp_path and shell is False
        calls.append(argv)
        workspace.native.active = 2 if event == "other" else 4
        return SimpleNamespace(pid=opened.win.pid)

    monkeypatch.setattr(computer_windows, "subprocess", SimpleNamespace(Popen=launch))
    monkeypatch.setitem(
        sys.modules,
        "psutil",
        SimpleNamespace(
            Process=lambda pid: SimpleNamespace(create_time=lambda: opened.win.started)
        ),
    )
    if event in ("changed", "closed"):
        if event == "changed":
            executable.write_bytes(b"substitute")
        else:
            executable.unlink()
        with pytest.raises(NotCalled):
            surface.execute(before, LAUNCH, watch, lambda: True)
        assert not calls
    else:
        result = surface.execute(before, LAUNCH, watch, lambda: True)
        assert len(calls) == 1
        assert result == (("observed", "scene_changed") if event == "new" else ("unknown", ""))
        if event == "new":
            assert opened.win in surface.windows.values()
            opened.win = replace(opened.win, started=110.0)
            with pytest.raises(Unavailable):
                surface.capture(watch)


@pytest.mark.parametrize("kind", ["window", "application"])
def test_navigation_entries_respect_the_wire_limit(workspace, watch, tmp_path, kind):
    surface = workspace.surface
    if kind == "window":
        for i in range(10, 267):
            root = item("Window", f"图 {i}", i)
            root.win = replace(workspace.roots[2].win, hwnd=i, runtime=(i,))
            workspace.roots[i] = root
            surface.windows[f"w{i}"] = root.win
    else:
        surface.apps.update({f"a{i}": (tmp_path / "draw.exe", f"f{i}") for i in range(257)})
    scene = surface.capture(watch)
    assert scene.truncated and len(scene.targets) == 256
    assert scene.message(watch, 1)[0].truncated
