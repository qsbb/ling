"""UIA-shaped controls exercise the Windows driver without ever using the host desktop."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest
from connectors.desktop import computer_windows
from connectors.desktop.computer_surface import NotCalled, Partial, Unavailable
from connectors.desktop.computer_win32 import Native
from connectors.desktop.computer_windows import (
    Window,
    WindowsSurface,
    controls,
    document,
    stable_id,
)

from ling.contracts import computer_use as c


def test_lock_after_pairing_stops_before_initializing_uia(monkeypatch):
    monkeypatch.setattr(computer_windows, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        computer_windows, "Native", lambda: SimpleNamespace(available=lambda: False)
    )
    monkeypatch.setitem(sys.modules, "pywinauto", None)
    with pytest.raises(Unavailable):
        WindowsSurface.select("window", False, None, [])


@pytest.mark.parametrize("lock_at", ["choose_field", "confirm", None])
def test_check_interactive_desktop_again_after_local_prompts(monkeypatch, tmp_path, lock_at):
    info = SimpleNamespace(name="渡口", element=SimpleNamespace(CurrentIsPassword=False))
    root = SimpleNamespace(element_info=info)
    desk = SimpleNamespace(windows=lambda **kwargs: [root])
    target = Window(7, 9, 1.0, (11,), tmp_path / "map.exe")
    native = SimpleNamespace(physical_thread=lambda: None, minimized=lambda hwnd: False)
    native.available = lambda: True
    answers = iter(["1", "渡口", "YES"])

    def reply(prompt):
        answer = next(answers)
        if (lock_at == "choose_field" and answer == "1") or (
            lock_at == "confirm" and answer == "YES"
        ):
            native.available = lambda: False
        return answer

    monkeypatch.setattr(computer_windows, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(computer_windows, "Native", lambda: native)
    monkeypatch.setattr(computer_windows, "controls", lambda root: pytest.fail("read fields"))
    monkeypatch.setattr(Window, "of", lambda root: target)
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=lambda backend: desk))
    monkeypatch.setattr("builtins.input", reply)
    if lock_at:
        with pytest.raises(Unavailable):
            WindowsSurface.select(
                "field" if lock_at == "choose_field" else "window", False, None, []
            )
    else:
        assert WindowsSurface.select("window", False, None, []).scope.label == "渡口"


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


def window_node(number, *children, modal=False):
    return SimpleNamespace(
        element_info=SimpleNamespace(
            element=SimpleNamespace(CurrentIsPassword=False),
            name=f"控件 {number}",
            runtime_id=(number,),
            control_type="Window" if children else "Button",
            automation_id="",
        ),
        is_visible=lambda: True,
        is_dialog=lambda: True,
        iface_window=SimpleNamespace(CurrentIsModal=modal),
        descendants=lambda: [item for child in children for item in [child, *child.descendants()]],
    )


def test_embedded_modal_fences_the_background_and_recovers_after_closing(tmp_path):
    normal = window_node(2)
    confirm = window_node(4)
    pane = window_node(3, confirm)
    root = window_node(1, normal, pane)
    win = Window(4, 18, 125.25, (17,), tmp_path / "demo.exe")
    initial = controls(root)
    assert initial == [root, normal, pane, confirm]
    original = document(win, root, initial)
    pane.iface_window.CurrentIsModal = True
    assert controls(root) == [pane, confirm]
    assert document(win, root, controls(root)) != original
    normal.element_info.element.CurrentIsPassword = True
    normal.is_visible = lambda: False
    with pytest.raises(Unavailable) as failure:
        controls(root)
    assert failure.value.reason == "private"
    normal.element_info.element.CurrentIsPassword = False
    normal.is_visible = lambda: True
    pane.iface_window.CurrentIsModal = False
    assert controls(root) == initial and document(win, root, initial) == original


def test_innermost_dialog_wins_but_ambiguous_or_closing_dialog_stops():
    confirm = window_node(8)
    inner = window_node(7, confirm, modal=True)
    outer = window_node(5, window_node(6), inner, modal=True)
    second = window_node(3, window_node(4), modal=True)
    assert controls(window_node(1, outer)) == [inner, confirm]
    with pytest.raises(Unavailable):
        controls(window_node(1, outer, second))
    inner.is_visible = iter((True, True, False)).__next__
    with pytest.raises(Unavailable):
        controls(window_node(1, outer))


@pytest.mark.parametrize(
    "event", ["composition", "replaced", "focus", "locked", "disabled", "disconnected", "complete"]
)
def test_typing_rechecks_the_editor_between_characters(editor, event):
    surface, node, watch, original = editor
    surface.fixed = None
    watch = watch.model_copy(update={"mode": "operate", "check": "review", "value": None})
    before = surface.capture(watch)
    typing = c.Edit(kind="type_text", target_ref=original.target_ref, text="东岸")
    sent = []

    def input_events(events):
        down, up = events
        assert (down.body.key.flags, up.body.key.flags) == (4, 6)
        char = chr(down.body.key.scan)
        sent.append(char)
        if hasattr(node, "iface_value"):
            node.iface_value.CurrentValue += char
        if event == "composition":
            node.composing = True
        if event == "replaced":
            # A same-named control can take over before the next character.
            node.element_info.runtime_id = (14, 8)
        if event == "focus":
            node.focused = False
        if event == "locked":
            node.iface_value.CurrentIsReadOnly = True
        if event == "disabled":
            node.is_enabled = lambda: False
        if event == "disconnected" and hasattr(node, "iface_value"):
            del node.iface_value
        return len(events)

    surface.native._send = input_events
    surface.native.keys = Native.keys.__get__(surface.native)
    if event == "complete":
        surface.execute(before, typing, watch, lambda: True)
        assert sent == ["东", "岸"]
        return
    with pytest.raises(Partial):
        surface.execute(before, typing, watch, lambda: True)
    assert sent == ["东"]


@pytest.mark.parametrize("accepted", [0, 1, 2, 3, 4])
def test_unicode_pair_is_one_submission_and_only_a_missing_release_is_repaired(accepted):
    native = object.__new__(Native)
    native.ready_for_input = lambda _handle: True
    calls = []

    def send(events):
        calls.append([(e.body.key.scan, e.body.key.flags) for e in events])
        return accepted if len(calls) == 1 else len(events)

    native._send = send
    action = c.Edit(kind="type_text", target_ref="t", text="🌙西")
    with pytest.raises(Partial):
        native.keys(4, action, lambda: not calls)
    expected = [(0xD83C, 4), (0xD83C, 6), (0xDF19, 4), (0xDF19, 6)]
    assert calls == [expected] + ([[expected[accepted]]] if accepted in (1, 3) else [])


@pytest.mark.parametrize(
    "name, value, partial",
    [
        ("图" * 160, "文" * 1024, False),
        ("图" * 160 + "另有一页", "内容", True),
        ("公告", "文" * 1024 + "已撤回", True),
        ("公告", "第一行\0不可拼在一起", True),
    ],
    ids=["exact_limit", "name", "value", "nul"],
)
def test_text_limits_do_not_claim_the_entire_control_or_block_other_inputs(
    editor, name, value, partial
):
    surface, node, watch, action = editor
    node.element_info.name = name
    node.iface_value.CurrentValue = value
    surface.fixed = None
    watch = watch.model_copy(update={"mode": "operate", "check": "review", "value": None})
    captured = surface.capture(watch)
    message, _ = captured.message(watch, 1)
    assert message.truncated is partial
    assert message.targets[0].name == name[:160]
    assert message.targets[0].value == value.partition("\0")[0][:1024]
    assert not captured.truncated  # An omitted string suffix is not a missing control.
    assert captured.unchanged(surface.capture(watch), action)
    node.iface_value.CurrentValue = value + "新"
    assert not captured.unchanged(surface.capture(watch), action)


def test_local_field_comparison_never_discloses_long_source_or_its_length(editor):
    surface, node, watch, _ = editor
    body = "原件" * 650
    node.iface_value.CurrentValue = body
    watch = watch.model_copy(update={"value": body})
    message, _ = surface.capture(watch).message(watch, 1)
    assert not message.truncated and message.targets[0].value == ""
    assert message.check_result == "value_matches"
    assert "原件" not in message.model_dump_json()


def share_window(surface, watch, mode):
    surface.fixed = None
    surface.scope = c.Scope(
        scope_ref="selected",
        label="公告板",
        kind="window",
        actions=["type_text", "key", "set_value"],
    )
    return watch.model_copy(update={"mode": mode, "check": "review", "value": None})


@pytest.mark.parametrize("mode", ["read", "operate"])
@pytest.mark.parametrize("role", ["Edit", "Document"])
def test_shared_read_only_value_is_visible_without_offering_to_write(editor, mode, role):
    surface, node, watch, _ = editor
    watch = share_window(surface, watch, mode)
    node.element_info.control_type = role
    node.iface_value.CurrentValue = "西岸今日停航"
    node.iface_value.CurrentIsReadOnly = True
    message, _ = surface.capture(watch).message(watch, 1)
    (target,) = message.targets
    assert target.value == "西岸今日停航"
    assert target.actions == (["key"] if mode == "operate" else [])


def test_read_only_password_or_fixed_field_never_reads_or_exposes_body(editor):
    surface, node, watch, action = editor
    scene = surface.capture(watch)

    class Private:
        CurrentIsReadOnly = True

        @property
        def CurrentValue(self):
            pytest.fail("the body must not be fetched")

    node.iface_value = Private()
    with pytest.raises(NotCalled):
        surface.execute(scene, action, watch, lambda: True)
    with pytest.raises(Unavailable) as fixed:
        surface.capture(watch)
    assert fixed.value.reason == "target_changed" and not node.written
    watch = share_window(surface, watch, "read")
    node.element_info.element.CurrentIsPassword = True
    with pytest.raises(Unavailable) as private:
        surface.capture(watch)
    assert private.value.reason == "private"


def test_missing_value_pattern_allows_typing_but_indeterminate_write_access_does_not(editor):
    surface, node, watch, _ = editor
    watch = share_window(surface, watch, "operate")
    del node.iface_value
    (target,) = surface.capture(watch).targets
    assert target.actions == ["key", "type_text"] and target.value == ""
    node.iface_value = SimpleNamespace(CurrentValue="渡口公告")
    (target,) = surface.capture(watch).targets
    assert target.actions == ["key"] and target.value == "渡口公告"
    node.iface_value.CurrentIsReadOnly = None
    assert surface.capture(watch).targets[0].actions == ["key"]


def test_editor_without_value_pattern_can_type_but_cannot_certify_the_result(editor, monkeypatch):
    surface, node, watch, original = editor
    watch = share_window(surface, watch, "operate")

    def no_pattern(self):
        raise sys.modules["pywinauto.uia_defines"].NoPatternInterfaceError()

    monkeypatch.setattr(type(node), "iface_value", property(no_pattern), raising=False)
    before = surface.capture(watch)
    assert before.targets[0].actions == ["key", "type_text"]
    sent = []

    def input_events(events):
        sent.append(chr(events[0].body.key.scan))
        return len(events)

    surface.native._send = input_events
    surface.native.keys = Native.keys.__get__(surface.native)
    typing = c.Edit(kind="type_text", target_ref=original.target_ref, text="东岸")
    assert surface.execute(before, typing, watch, lambda: True) == ("unknown", "")
    assert sent == ["东", "岸"]


def test_field_disabled_immediately_before_input_keeps_its_original_text(editor):
    surface, node, watch, action = editor
    before = surface.capture(watch)
    node.is_enabled = lambda: False
    with pytest.raises(NotCalled):
        surface.execute(before, action, watch, lambda: True)
    assert not node.written and node.iface_value.CurrentValue == "原稿"


@pytest.mark.parametrize("flag", [True, -1, False, None, "true", "changes", "error"])
def test_only_known_read_only_documents_are_identified_as_quotable_after_navigation(editor, flag):
    surface, node, watch, _ = editor
    watch = share_window(surface, watch, "read")
    node.element_info.control_type = "Document"

    class Body:
        count = 0
        CurrentValue = "闭馆期间请走东门"

        @property
        def CurrentIsReadOnly(self):
            self.count += 1
            if flag == "error":
                raise RuntimeError
            if flag == "changes":
                return self.count == 1
            return flag

    node.iface_value = Body()
    (item,) = surface.capture(watch).message(watch, 1)[0].targets
    assert item.value == Body.CurrentValue and item.actions == []
    assert item.role == ("ReadOnlyDocument" if flag in (True, -1) else "Document")
    node.element_info.control_type = "Edit"
    node.iface_value = Body()
    assert surface.capture(watch).targets[0].role == "Edit"


@pytest.mark.parametrize("flag", [False, 0, True, 1, -1, None, ""])
def test_only_an_explicit_public_flag_allows_a_control_read(editor, flag):
    surface, node, watch, _ = editor
    watch = share_window(surface, watch, "read")
    node.element_info.element.CurrentIsPassword = flag
    if flag == 0 and isinstance(flag, int):
        assert surface.capture(watch).targets[0].value == "原稿"
    else:
        with pytest.raises(Unavailable) as raised:
            surface.capture(watch)
        assert raised.value.reason == "private"


def test_control_turns_private_while_the_provider_reads_the_value(editor):
    surface, node, watch, _ = editor
    watch = share_window(surface, watch, "read")

    class Changing:
        CurrentIsReadOnly = True

        @property
        def CurrentValue(self):
            node.element_info.element.CurrentIsPassword = True
            return "未公开的文字"

    node.iface_value = Changing()
    with pytest.raises(Unavailable) as raised:
        surface.capture(watch)
    assert raised.value.reason == "private"


@pytest.mark.parametrize("change", ["none", "private", "title"])
def test_screenshot_rechecks_window_after_capture_including_new_children(editor, change):
    from PIL import Image

    surface, node, watch, _ = editor
    watch = share_window(surface, watch, "read").model_copy(update={"pixels": True})
    image = Image.new("RGB", (100, 100), "white")

    def capture(handle):
        child = window_node(2)
        child.element_info.element.CurrentIsPassword = change == "private"
        node.descendants = lambda: [child]
        if change == "title":
            node.element_info.name = "另一个文档"
        return image, (0, 0)

    surface.native.capture = capture
    if change == "none":
        assert surface.capture(watch).image is image
        return
    with pytest.raises(Unavailable) as raised:
        surface.capture(watch)
    assert raised.value.reason == ("private" if change == "private" else "target_changed")


@pytest.mark.parametrize("change", ["private", "read_only", "disabled", "replaced"])
def test_field_protection_changes_during_the_last_local_readback(editor, change):
    surface, node, watch, action = editor
    before = surface.capture(watch)

    class FinalCheck:
        CurrentIsReadOnly = False

        @property
        def CurrentValue(self):
            if change == "private":
                node.element_info.element.CurrentIsPassword = True
            elif change == "disabled":
                node.is_enabled = lambda: False
            elif change == "replaced":
                node.element_info.runtime_id = (17, 7)
            else:
                self.CurrentIsReadOnly = True
            return "原稿"

        def SetValue(self, value):
            pytest.fail("the provider no longer permits writing")

    node.iface_value = FinalCheck()
    with pytest.raises(NotCalled):
        surface.execute(before, action, watch, lambda: True)
    assert not node.written


@pytest.mark.parametrize("stop_at", ["window", "tree", "value", "picture", "none"])
def test_slow_window_returns_to_current_permission_before_taking_the_next_step(editor, stop_at):
    from PIL import Image

    surface, node, watch, _ = editor
    watch = share_window(surface, watch, "read").model_copy(update={"pixels": True})
    checked = []
    stages = ["window", "tree", "value", "picture", "resolve"]

    def visit(name):
        checked.append(name)

    original = surface.foreground

    def window():
        visit("window")
        return original()

    def tree():
        visit("tree")
        return []

    def visible():
        assert stop_at not in checked
        return True

    class Document:
        CurrentIsReadOnly = True

        @property
        def CurrentValue(self):
            visit("value")
            return "公告"

    def picture(hwnd):
        visit("picture")
        return Image.new("RGB", (100, 100), "white"), (0, 0)

    def resolve(win):
        visit("resolve")
        return node

    monitored = []
    surface.native.monitor = monitored.append
    surface.foreground = window
    node.descendants = tree
    node.is_visible = visible
    node.iface_value = Document()
    surface.native.capture = picture
    surface.resolve = resolve
    surface.monitor(lambda: stop_at not in checked)
    try:
        if stop_at == "none":
            scene = surface.capture(watch)
            assert scene.targets[0].value == "公告" and scene.image
            assert checked[:5] == stages
        else:
            with pytest.raises(Unavailable):
                surface.capture(watch)
            assert checked == stages[: stages.index(stop_at) + 1]
    finally:
        surface.monitor(None)
    assert monitored == [True, False]


def test_takeover_during_the_final_field_observation_cannot_verify_input(editor):
    surface, node, watch, action = editor
    before = surface.capture(watch)
    original = surface.capture
    active = True

    def stalled(request):
        nonlocal active
        after = original(request)
        active = False
        return after

    surface.capture = stalled
    assert surface.execute(before, action, watch, lambda: active) == ("unknown", "")
    assert node.written == [watch.value]


@pytest.mark.parametrize("enabled", [True, False])
def test_partial_edit_uses_only_the_snapshot_that_passed_its_protection_checks(editor, enabled):
    surface, node, watch, action = editor
    before = surface.capture(watch)
    reads = []

    class ShortWrite:
        CurrentIsReadOnly = False
        text = "原稿"

        @property
        def CurrentValue(self):
            reads.append(self.text)
            return self.text

        def SetValue(self, value):
            self.text = value[:1]
            node.is_enabled = lambda: enabled

    node.iface_value = ShortWrite()
    with pytest.raises(Partial):
        surface.execute(before, action, watch, lambda: True)
    assert reads == ["原稿", watch.value[:1]]


@pytest.mark.parametrize("kind", ["type_text", "key"])
def test_focus_moves_during_ime_query_before_first_key(editor, kind):
    surface, node, watch, original = editor
    watch = share_window(surface, watch, "operate")
    before = surface.capture(watch)

    def composition():
        node.focused = False
        return None

    node.GetActiveComposition = composition
    surface.native._send = lambda events: pytest.fail("input went to a different control")
    surface.native._keys = Native._keys.__get__(surface.native)
    surface.native.keys = Native.keys.__get__(surface.native)
    action = (
        c.Edit(kind="type_text", target_ref=original.target_ref, text="东")
        if kind == "type_text"
        else c.Key(kind="key", key="Enter", target_ref=original.target_ref)
    )
    with pytest.raises(NotCalled):
        surface.execute(before, action, watch, lambda: True)


@pytest.mark.parametrize("change", ["disabled", "replaced", "private", "renamed", None])
def test_invoke_rechecks_button_after_provider_lookup(editor, monkeypatch, change):
    surface, node, watch, _ = editor
    watch = share_window(surface, watch, "operate")
    surface.scope = surface.scope.model_copy(update={"actions": ["invoke"]})
    node.element_info.control_type = "Button"
    node.element_info.name = "选" * 161 + "预览"
    calls = []
    button = SimpleNamespace(Invoke=lambda: calls.append(1))
    node.iface_invoke = button
    before = surface.capture(watch)
    target = before.targets[0]
    assert "invoke" in target.actions
    action = c.Invoke(kind="invoke", target_ref=target.target_ref)

    def lookup(self):
        if change == "disabled":
            node.is_enabled = lambda: False
        if change == "replaced":
            node.element_info.runtime_id = (14, 9)
        if change == "private":
            node.element_info.element.CurrentIsPassword = True
        if change == "renamed":
            node.element_info.name = "选" * 161 + "保存"
        return button

    monkeypatch.setattr(type(node), "iface_invoke", property(lookup), raising=False)
    if change:
        with pytest.raises(NotCalled):
            surface.execute(before, action, watch, lambda: True)
        assert not calls
    else:
        surface.execute(before, action, watch, lambda: True)
        assert calls == [1]


@pytest.mark.parametrize("changed", [True, False])
def test_enter_requires_same_text_after_ime_lookup(editor, changed):
    surface, node, watch, original = editor
    watch = share_window(surface, watch, "operate")
    node.iface_value.CurrentValue = "岸" * 1024 + "东"
    before = surface.capture(watch)
    sent = []

    def composition():
        if changed:
            node.iface_value.CurrentValue = "岸" * 1024 + "西"
        return None

    node.GetActiveComposition = composition
    surface.native.keys = Native.keys.__get__(surface.native)
    surface.native._keys = lambda pairs: sent.append(1)
    key = c.Key(kind="key", key="Enter", target_ref=original.target_ref)
    if changed:
        with pytest.raises(NotCalled):
            surface.execute(before, key, watch, lambda: True)
        assert not sent
    else:
        surface.execute(before, key, watch, lambda: True)
        assert sent == [1]
