"""UIA-shaped controls exercise the Windows driver without ever using the host desktop."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from connectors.desktop.computer_surface import NotCalled, Unavailable
from connectors.desktop.computer_windows import Window, WindowsSurface, document, stable_id

from ling.contracts import computer_use as c


@pytest.fixture
def editor(tmp_path, monkeypatch):
    class Unsupported(Exception):
        pass

    class Edit:
        element_info = SimpleNamespace(
            element=SimpleNamespace(CurrentIsPassword=False),
            name="框",
            runtime_id=(14, 7),
            control_type="Edit",
            automation_id="field",
        )
        focused = True
        composing = False
        supported = True
        written = []

        def __init__(self):
            self.iface_value = SimpleNamespace(
                CurrentValue="原稿", CurrentIsReadOnly=False, SetValue=self.write
            )

        def write(self, value):
            self.written.append(value)
            self.iface_value.CurrentValue = value

        def descendants(self):
            return []

        def is_visible(self):
            return True

        def is_enabled(self):
            return True

        def has_keyboard_focus(self):
            return self.focused

        def GetActiveComposition(self):
            return object() if self.composing else None

    node = Edit()

    def interface(element, name):
        assert element is node.element_info.element and name == "TextEdit"
        if not node.supported:
            raise Unsupported()
        return node

    monkeypatch.setitem(
        sys.modules,
        "pywinauto.uia_defines",
        SimpleNamespace(
            NoPatternInterfaceError=Unsupported,
            pattern_ids={"TextEdit": 1},
            get_elem_interface=interface,
        ),
    )
    native = SimpleNamespace(
        available=lambda: True,
        taken=lambda: False,
        foreground=lambda: 4,
        ready_for_input=lambda _hwnd: True,
    )
    window = Window(4, 18, 125.25, (17,), tmp_path / "demo.exe")
    key = stable_id(window, node)
    fixed = (document(window, node, [node]), key)
    scope = c.Scope(scope_ref="selected", kind="field", label="说明", actions=["set_value"])
    surface = WindowsSurface(native, {"local": window}, scope, fixed, None, {})
    surface.foreground = lambda: (window, node)
    surface.resolve = lambda _win: node
    watch = c.Watch(
        type="watch",
        watch_id="watch",
        request_ref="request",
        epoch=1,
        scope_ref="selected",
        run_id="run",
        run_revision=3,
        grant_revision=1,
        remaining_ms=10000,
        mode="field",
        check="value",
        value="本次稿",
        pixels=False,
    )
    action = c.Edit(kind="set_value", target_ref=key, material="selected")
    return surface, node, watch, action


@pytest.mark.parametrize("supported", [True, False])
def test_unfocused_field_keeps_exact_value_binding_and_supported_controls_work(editor, supported):
    surface, node, watch, action = editor
    node.supported = supported
    before = surface.capture(watch)
    node.focused = False
    current = surface.capture(watch)
    assert before.unchanged(current, action)
    message, _ = current.message(watch, 1)
    assert "原稿" not in message.model_dump_json()
    assert surface.execute(current, action, watch, lambda: True) == ("verified", "value_matches")
    assert node.written == ["本次稿"]


def test_composition_is_not_a_committed_value_or_a_write_target(editor):
    surface, node, watch, action = editor
    scene = surface.capture(watch)
    node.composing = True
    with pytest.raises(NotCalled):
        surface.execute(scene, action, watch, lambda: True)
    node.iface_value.CurrentValue = watch.value
    with pytest.raises(Unavailable) as error:
        surface.capture(watch)
    assert error.value.reason == "composing" and not node.written
    node.composing = False
    assert surface.capture(watch).check_result == "value_matches"


def test_field_altered_after_last_capture_is_not_overwritten(editor):
    surface, node, watch, action = editor
    scene = surface.capture(watch)
    node.iface_value.CurrentValue = "同一应用在本机刚改过"
    with pytest.raises(NotCalled):
        surface.execute(scene, action, watch, lambda: True)
    assert not node.written


def test_same_window_new_focus_stops_subsequent_key_input(editor):
    surface, node, watch, action = editor
    surface.fixed = None
    scene = surface.capture(watch)

    def press(_handle, _action, allowed):
        assert allowed()
        node.focused = False
        assert not allowed()

    surface.native.keys = press
    key = c.Key(kind="key", key="Enter", target_ref=action.target_ref)
    surface.execute(scene, key, watch, lambda: True)
