"""Local UIA selection. The service cannot enumerate applications or supply a command line."""

from __future__ import annotations

import contextlib
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from connectors.desktop.computer_artifacts import ArtifactWitness
from connectors.desktop.computer_surface import (
    CopyWitness,
    NotCalled,
    Partial,
    Scene,
    Unavailable,
    ref,
    signature,
)
from connectors.desktop.computer_win32 import Native
from ling.contracts import computer_use as c

# Known account and secure surfaces require their dedicated channel or local user.
PRIVATE = {
    "qq.exe",
    "tim.exe",
    "wechat.exe",
    "weixin.exe",
    "credentialuibroker.exe",
    "consent.exe",
    "logonui.exe",
    "lockapp.exe",
    "lsass.exe",
    "windowssecurity.exe",
    "windowsterminal.exe",
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "conhost.exe",
    "python.exe",
    "pythonw.exe",
    "wscript.exe",
    "cscript.exe",
    "mshta.exe",
}


@dataclass(frozen=True)
class Window:
    hwnd: int
    pid: int
    started: float
    runtime: tuple
    executable: Path

    @classmethod
    def of(cls, wrapper) -> Window:
        import psutil

        info = wrapper.element_info
        process = psutil.Process(info.process_id)
        path = Path(process.exe()).resolve(strict=True)
        rid = info.runtime_id
        if not rid or not info.handle or path.name.casefold() in PRIVATE:
            raise Unavailable("private")
        return cls(int(info.handle), process.pid, process.create_time(), tuple(rid), path)


def public(info) -> bool:
    # Check before reading the name or value. Unknown protection is not consent.
    try:
        flag = info.element.CurrentIsPassword
        return isinstance(flag, int) and flag == 0
    except Exception:
        return False


def stable_id(win: Window, node) -> str:
    info = node.element_info
    rid = info.runtime_id
    if not rid or not public(info):
        raise Unavailable("private")
    return signature(win, tuple(rid), info.automation_id, info.control_type)


def _visible(root, check):
    # Include private children even when off screen or beyond the UI tree limit.
    visible = []
    for node in [root, *root.descendants()]:
        if check:
            check()
        if not public(node.element_info):
            raise Unavailable("private")
        if node.is_visible():
            visible.append(node)
    return visible


def _modal(node) -> bool:
    return (
        node.element_info.control_type == "Window"
        and node.is_dialog()
        and bool(node.iface_window.CurrentIsModal)
    )


def controls(root, check: Callable[[], None] | None = None):
    # Some UIA providers leave the owning surface enabled and visible behind an
    # embedded modal. Restrict the tree to the innermost blocking dialog. The
    # password check still covers the whole window, including its background.
    nodes = _visible(root, check)
    modals = [node for node in nodes if node is not root and _modal(node)]
    if not modals:
        return nodes
    candidates = []
    for modal in modals:
        subtree = _visible(modal, check)
        if not subtree or subtree[0] is not modal or not _modal(modal):
            raise Unavailable("target_changed")
        if not any(_modal(n) for n in subtree[1:]):
            candidates.append(subtree)
    if len(candidates) != 1:
        raise Unavailable("target_changed")
    return candidates[0]


def document(win, root, nodes) -> str:
    tabs = []
    for node in nodes:
        if (
            node.element_info.control_type == "TabItem"
            and node.iface_selection_item.CurrentIsSelected
        ):
            tabs.append((stable_id(win, node), node.element_info.name))
    if nodes and nodes[0] is not root and _modal(nodes[0]):
        tabs.append((stable_id(win, nodes[0]), nodes[0].element_info.name))
    return signature(win, root.element_info.name, tabs)


def composing(info) -> bool:
    """Check for an IME range when supported. Never request its contents."""
    if info.control_type not in {"Edit", "Document"}:
        return False
    from pywinauto.uia_defines import NoPatternInterfaceError, get_elem_interface, pattern_ids

    if "TextEdit" not in pattern_ids:
        return False
    try:
        editor = get_elem_interface(info.element, "TextEdit")
    except NoPatternInterfaceError:
        return False
    return bool(editor.GetActiveComposition())


def _writable(interface) -> bool | None:
    """Absence of a write permission is not evidence of a read-only document."""
    try:
        flag = interface.CurrentIsReadOnly
    except Exception:
        return None
    # UIA BOOL can arrive as a Python bool or a signed integer.
    return flag == 0 if isinstance(flag, int) and flag in (-1, 0, 1) else None


def value_access(node):
    """Return the UIA value interface and whether the editor permits text input."""
    if node.element_info.control_type not in {"Edit", "Document"}:
        return None, False
    try:
        interface = node.iface_value
    except AttributeError:
        return None, True
    except Exception as exc:
        from pywinauto.uia_defines import NoPatternInterfaceError

        # Editors without ValuePattern may still take ordinary keyboard input.
        return None, isinstance(exc, NoPatternInterfaceError)
    return interface, _writable(interface)


def value_of(node, *, allow_read_only: bool = False) -> tuple[str | None, bool | None]:
    interface, writable = value_access(node)
    if interface is not None and (writable or allow_read_only):
        try:
            value = interface.CurrentValue
            if isinstance(value, str):
                if writable is False and _writable(interface) is not False:
                    # A change during capture gives no authority to write or cite it later.
                    return value, None
                return value, writable
        except Exception:
            pass
    return None, writable


def display(text: str | None, limit=160, *, scene: Scene | None = None) -> str:
    # A bounded prefix is still verbatim. Never splice text across a NUL.
    raw = text or ""
    prefix = raw[:limit].partition("\x00")[0]
    if scene is not None and len(prefix) < len(raw):
        scene.clipped = True
    return prefix


def choose_index(label: str, length: int) -> int:
    if not length:
        raise ValueError("没有可用对象")
    selected = int(input(label)) - 1
    if not 0 <= selected < length:
        raise ValueError("选择无效")
    return selected


class WindowsSurface:
    def __init__(
        self,
        native: Native,
        windows: dict[str, Window],
        scope: c.Scope,
        fixed: tuple[str, str] | None,
        output: CopyWitness | ArtifactWitness | None,
        apps: dict[str, tuple[Path, str]],
    ):
        self.native = native
        self.windows = windows
        self.scope = scope
        self.fixed = fixed
        self.output = output
        self.apps = apps
        self.started: dict[int, float] = {}
        self._thread = threading.local()
        self._current: Callable[[], bool] | None = None

    @classmethod
    def select(
        cls,
        kind: str,
        pixels: bool,
        output: Path | None,
        apps: list[Path],
        *,
        original: Path | None = None,
        verify_format: c.OutputFormat | None = None,
        project: Path | None = None,
        base: int | None = None,
        prepared: ArtifactWitness | None = None,
    ):
        if sys.platform != "win32":
            raise OSError("需要 Windows 交互桌面")
        if (kind == "field" and (pixels or output)) or (apps and kind != "desktop"):
            raise ValueError("选定的选项超出共享范围")
        native = Native()
        if not native.available():
            raise Unavailable
        from pywinauto import Desktop

        native.physical_thread()
        desk = Desktop(backend="uia")
        if not native.available():
            raise Unavailable
        candidates = []
        for root in desk.windows(visible_only=True, enabled_only=True):
            with contextlib.suppress(Exception):
                win = Window.of(root)
                if native.minimized(win.hwnd) or not public(root.element_info):
                    continue
                print(
                    f"{len(candidates) + 1}. {win.executable.name} · {display(root.element_info.name)}"
                )
                candidates.append((win, root))
        if not candidates:
            raise Unavailable
        if kind == "desktop":
            print("仅在隔离会话中使用。请移开不允许操作的账号、资料和联网服务。")
            ids = [
                int(v) - 1 for v in input("本机允许切换使用的窗口编号，多个用空格分开：").split()
            ]
            if not ids or any(i < 0 or i >= len(candidates) for i in ids):
                raise ValueError("没有选定窗口")
        else:
            ids = [choose_index("共享哪个窗口？输入编号：", len(candidates))]
        windows = {ref(): candidates[i][0] for i in ids}
        fixed = None
        if kind == "field":
            win, root = candidates[ids[0]]
            if not native.available() or Window.of(root) != win:
                raise Unavailable
            nodes = controls(root)
            fields = [node for node in nodes if node.is_enabled() and value_of(node)[0] is not None]
            for i, field in enumerate(fields):
                info = field.element_info
                print(f"{i + 1}. {display(info.name) or info.control_type} {field.rectangle()}")
            chosen = fields[choose_index("允许回读和替换哪个编辑区？输入编号：", len(fields))]
            if not native.available() or Window.of(root) != win:
                raise Unavailable
            fixed = (document(win, root, nodes), stable_id(win, chosen))
        approved: dict[str, tuple[Path, str]] = {}
        for source in apps:
            path = source.resolve(strict=True)
            if (
                not source.is_absolute()
                or not path.is_file()
                or path.suffix.lower() != ".exe"
                or path.name.casefold() in PRIVATE
            ):
                raise ValueError("请指定本机普通桌面应用")
            approved[ref()] = (path, file_id(path))
        actions = ["set_value"] if fixed else ["invoke", "set_value", "key", "type_text"]
        if pixels:
            actions.extend(["click", "scroll", "drag"])
        if kind == "desktop":
            actions.append("switch")
        if approved:
            actions.append("launch")
        witness: CopyWitness | ArtifactWitness | None
        if prepared:
            if (
                kind == "field"
                or original
                or output
                or verify_format
                or project
                or base is not None
            ):
                raise ValueError("请单独使用副本引导")
            witness = prepared
            verify_format = prepared.format
            print("原件保护中。请确认选中的是工作副本所在的窗口。")
        elif original and output and verify_format:
            witness = ArtifactWitness(original, output, verify_format)
            print(
                "将读取本机已选原件与新输出，检查原件是否变化和导出格式。请只在独立工作副本中编辑。"
            )
        elif original or verify_format:
            raise ValueError("请同时指定原件、输出文件和格式")
        else:
            witness = CopyWitness(output) if output else None
        if project:
            if not isinstance(witness, ArtifactWitness):
                raise ValueError("留存版本需要指定原件和导出格式")
            print("本机版本库将明文保留原件和你验收的导出版本。撤回授权不会删除本机文件。")
        print("取一个可显示在 Ling 中的名称。不要填写原始文件路径、账号或私密信息。")
        label = input("共享名称：").strip()
        scope = c.Scope.model_validate(
            dict(
                scope_ref=ref(),
                label=label,
                kind=kind,
                pixels=pixels,
                actions=actions,
                verify_copy=isinstance(witness, CopyWitness),
                artifact=verify_format,
                guarded_copy=True if prepared else None,
                check_region=True if prepared and prepared.region else None,
                project=prepared.base if prepared else None,
            )
        )
        if kind != "field":
            print("窗口操作包括同进程的所属对话框，可以改变文件、资料和应用状态。")
        print("确认后仍需在 Ling 中授权。请将共享窗口置于前台。按 F8 接管，F9 交还，Ctrl+C 退出。")
        if input("输入 YES 开始本次共享：").strip() != "YES":
            raise ValueError("未确认")
        if not native.available():
            raise Unavailable
        if project and isinstance(witness, ArtifactWitness):
            scope.project = witness.track(project, base)
            print(f"本机项目核对起点为 v{scope.project.base}。")
        return cls(native, windows, scope, fixed, witness, approved)

    def available(self) -> bool:
        return self.native.available()

    def taken(self) -> bool:
        return self.native.taken()

    def monitor(self, current: Callable[[], bool] | None) -> None:
        self._current = current
        self.native.monitor(current is not None)

    def _check_watch(self) -> None:
        if self._current is not None and not self._current():
            raise Unavailable("timeout")

    def desktop(self):
        if not hasattr(self._thread, "desk"):
            import comtypes
            from pywinauto import Desktop

            comtypes.CoInitializeEx(0)
            self.native.physical_thread()
            self._thread.desk = Desktop(backend="uia")
        return self._thread.desk

    def root(self, hwnd: int):
        return self.desktop().window(handle=hwnd).wrapper_object()

    def resolve(self, win: Window):
        root = self.root(win.hwnd)
        if Window.of(root) != win:
            raise Unavailable("target_changed")
        return root

    def foreground(self):
        hwnd = self.native.foreground()
        if not hwnd:
            raise Unavailable
        for approved in self.windows.values():
            if approved.hwnd == hwnd:
                return approved, self.resolve(approved)
            if self.native.top(hwnd, 3) == approved.hwnd:
                self.resolve(approved)
                dialog = self.root(hwnd)
                actual = Window.of(dialog)
                if (actual.pid, actual.started) == (approved.pid, approved.started):
                    return actual, dialog
        # A newly launched app is bound to the exact process, never its title.
        if self.started:
            root = self.root(hwnd)
            win = Window.of(root)
            if self.started.get(win.pid) == win.started:
                self.windows[ref()] = win
                return win, root
        raise Unavailable("target_changed")

    def _tree(self, win: Window, root):
        self._check_watch()
        nodes = controls(root, self._check_watch)
        self._check_watch()
        doc = document(win, root, nodes)
        self._check_watch()
        return nodes, doc

    def capture(self, watch: c.Watch) -> Scene:
        try:
            if not self.available() or self.taken():
                raise Unavailable
            self._check_watch()
            win, root = self.foreground()
            nodes, doc = self._tree(win, root)
            if self.fixed and doc != self.fixed[0]:
                raise Unavailable("target_changed")
            scene = Scene(doc, [], {"window": win}, surface_ref=signature(win))
            if watch.check == "copy" and isinstance(self.output, CopyWitness):
                scene.output_ref = self.output.output_ref
                scene.check_result = self.output.read(watch.run_id)
            if watch.check == "artifact":
                if not isinstance(self.output, ArtifactWitness):
                    raise Unavailable("target_changed")
                scene.output_ref = self.output.output_ref
                scene.artifact = self.output.read(watch.run_id, watch.keep_version)
            if self.scope.kind == "desktop":
                self._navigation(scene, win, watch)
            seen: set[str] = set()
            for node in nodes:
                self._check_watch()
                if len(scene.targets) >= c.MAX_TARGETS:
                    scene.truncated = True
                    break
                info = node.element_info
                if not info.runtime_id or not info.control_type:
                    continue
                key = stable_id(win, node)
                if self.fixed and self.fixed[1] != key:
                    continue
                if key in seen:
                    raise Unavailable("target_changed")
                seen.add(key)
                enabled = node.is_enabled()
                focused = node.has_keyboard_focus()
                if watch.mode != "read" and focused and composing(info):
                    raise Unavailable("composing")
                self._check_watch()
                raw_name = self.scope.label if self.fixed else info.name
                name = self.scope.label if self.fixed else display(raw_name, scene=scene)
                self._check_watch()
                text, writable = value_of(node, allow_read_only=self.fixed is None)
                self._check_watch()
                # ValuePattern and Name are separate provider calls. Protection
                # may change while either is in progress.
                if not public(info):
                    raise Unavailable("private")
                actions: list[str] = []
                if enabled and watch.mode != "read":
                    if writable and text is not None:
                        actions.append("set_value")
                    if not self.fixed:
                        if focused:
                            actions.append("key")
                            if writable:
                                actions.append("type_text")
                        if info.control_type in {
                            "Button",
                            "MenuItem",
                            "Hyperlink",
                            "ListItem",
                            "SplitButton",
                        }:
                            with contextlib.suppress(Exception):
                                if node.iface_invoke:
                                    actions.append("invoke")
                if self.fixed and text is None:
                    raise Unavailable("target_changed")
                if watch.check == "value" and text == watch.value:
                    scene.check_result = "value_matches"
                if not name and not actions and not text and not self.fixed and not focused:
                    continue
                # SetValue is independent of keyboard focus. Check availability via actions.
                state = (
                    signature(doc, key, text)
                    if self.fixed
                    else signature(doc, key, raw_name, text, enabled, focused)
                )
                role = info.control_type
                if not self.fixed and role == "Document" and text and writable is False:
                    role = c.READ_ONLY_DOCUMENT
                # Fixed-field readback is local. Do not send the original manuscript to a model.
                scene.targets.append(
                    c.Target.model_validate(
                        dict(
                            target_ref=key,
                            state_ref=state,
                            role=role,
                            name=name,
                            value="" if self.fixed else display(text, 1024, scene=scene),
                            focused=focused,
                            actions=actions,
                        )
                    )
                )
                scene.nodes[key] = node
                if text is not None and writable and watch.mode != "read":
                    # Only retain complete editable values locally for preconditions and readback.
                    scene.nodes["before:" + key] = text
            if self.fixed and len(scene.targets) != 1:
                raise Unavailable("target_changed")
            self._check_watch()
            if watch.pixels:
                scene.image, scene.origin = self.native.capture(win.hwnd)
                self._check_watch()
            current = self.resolve(win)
            self._check_watch()
            if current is None:
                raise Unavailable("target_changed")
            # Printing the window can run application code. A private child,
            # another tab or a modal may now be part of the captured bitmap.
            if watch.pixels and self._tree(win, current)[1] != doc:
                raise Unavailable("target_changed")
            if self.native.foreground() != win.hwnd or self.taken():
                raise Unavailable("target_changed")
            return scene
        except Unavailable:
            raise
        except Exception as exc:
            raise Unavailable("target_changed") from exc

    def _switch_title(self, window: Window) -> str:
        root = self.resolve(window)
        self._check_watch()
        if not self.native.visible(window.hwnd) or not public(root.element_info):
            raise NotCalled
        title = root.element_info.name or ""
        if not public(root.element_info) or not self.native.visible(window.hwnd):
            raise NotCalled
        return title

    def _navigation(self, scene, win, watch):
        for key, window in self.windows.items():
            self._check_watch()
            if win.hwnd == window.hwnd:
                continue
            if len(scene.targets) >= c.MAX_TARGETS:
                scene.truncated = True
                return
            try:
                title = self._switch_title(window)
            except Exception:
                continue
            self._check_watch()
            scene.targets.append(
                c.Target(
                    target_ref=key,
                    state_ref=signature(window, title),
                    name=display(title, scene=scene),
                    role="Window",
                    actions=["switch"] if watch.mode == "operate" else [],
                )
            )
        for key, (app, stamp) in self.apps.items():
            if len(scene.targets) >= c.MAX_TARGETS:
                scene.truncated = True
                return
            scene.targets.append(
                c.Target(
                    target_ref=key,
                    state_ref=stamp,
                    name=display(app.stem, scene=scene),
                    role="Application",
                    actions=["launch"] if watch.mode == "operate" else [],
                )
            )

    def execute(self, scene: Scene, action: c.Action, watch: c.Watch, allowed: Callable[[], bool]):
        if watch.check in {"copy", "artifact"}:
            if self.output is None:
                raise NotCalled
            with self.output.reserve(watch.run_id):
                return self._execute(scene, action, watch, allowed)
        return self._execute(scene, action, watch, allowed)

    def _execute(self, scene: Scene, action: c.Action, watch: c.Watch, allowed: Callable[[], bool]):
        win: Window = scene.nodes["window"]
        launched: tuple[int, float] | None = None

        def current() -> bool:
            return self.native.foreground() == win.hwnd and allowed()

        if not current() or not self.native.ready_for_input(win.hwnd):
            raise NotCalled
        if isinstance(action, c.Click | c.Drag | c.Scroll):
            self.native.pointer(win.hwnd, action, scene.points(action), current)
        elif isinstance(action, c.Invoke) and action.kind == "switch":
            target = self.windows[action.target_ref]
            try:
                title = self._switch_title(target)
            except Exception as exc:
                raise NotCalled from exc
            if (
                scene.target(action.target_ref).state_ref != signature(target, title)
                or not current()
            ):
                raise NotCalled
            self.native.activate(target.hwnd)
        elif isinstance(action, c.Invoke) and action.kind == "launch":
            import psutil

            path, stamp = self.apps[action.target_ref]
            try:
                if file_id(path) != stamp or not current():
                    raise NotCalled
            except OSError as exc:
                raise NotCalled from exc
            proc = subprocess.Popen([str(path)], cwd=path.parent, shell=False)
            started = psutil.Process(proc.pid).create_time()
            self.started[proc.pid] = started
            launched = (proc.pid, started)
        else:
            node = scene.nodes[action.target_ref]

            def selected(*, check_state: bool = False) -> bool:
                # Provider lookups can block while the application replaces a control.
                try:
                    if check_state:
                        if not public(node.element_info):
                            return False
                        # Compare the full label and value, including suffixes
                        # omitted from the model view. Typed text changes as we go.
                        text, _ = value_of(node, allow_read_only=True)
                        state = signature(
                            scene.document,
                            action.target_ref,
                            node.element_info.name,
                            text,
                            node.is_enabled(),
                            node.has_keyboard_focus(),
                        )
                        if state != scene.target(action.target_ref).state_ref:
                            return False
                    return node.is_enabled() and stable_id(win, node) == action.target_ref
                except Exception:
                    return False

            if not selected():
                raise NotCalled
            if isinstance(action, c.Invoke):
                invoke = node.iface_invoke
                if not selected(check_state=True) or not current():
                    raise NotCalled
                invoke.Invoke()
            elif isinstance(action, c.Edit) and action.kind == "set_value":
                value = watch.value if action.material else action.text
                iface, writable = value_access(node)
                if (
                    value is None
                    or not writable
                    or iface is None
                    or (node.has_keyboard_focus() and composing(node.element_info))
                    or scene.nodes.get("before:" + action.target_ref) != iface.CurrentValue
                    or _writable(iface) is not True
                    or not selected()
                    or not current()
                ):
                    raise NotCalled
                iface.SetValue(value)
            else:

                def focused() -> bool:
                    # The same foreground window may now be composing or may
                    # have replaced the editor between two character events.
                    try:
                        if (
                            not node.has_keyboard_focus()
                            or not public(node.element_info)
                            or composing(node.element_info)
                        ):
                            return False
                        if isinstance(action, c.Edit):
                            interface, writable = value_access(node)
                            had_value = "before:" + action.target_ref in scene.nodes
                            if not writable or (had_value and interface is None):
                                return False
                        return (
                            selected(check_state=isinstance(action, c.Key))
                            and node.has_keyboard_focus()
                            and current()
                        )
                    except Exception:
                        # Provider errors between two events must stop a partial input.
                        return False

                self.native.keys(win.hwnd, action, focused)
        return self._verify(scene, watch, action, allowed, launched=launched)

    def _verify(self, old, watch, action, allowed, *, launched=None):
        if not allowed():
            return "unknown", ""
        try:
            after = self.capture(watch)
        except Unavailable:
            return "unknown", ""
        if not allowed():
            return "unknown", ""
        if isinstance(action, c.Invoke) and action.kind in {"switch", "launch"}:
            # Another selected window may have taken focus. Its changes cannot
            # settle a switch or show that the requested program opened.
            active: Window = after.nodes["window"]
            if action.kind == "switch":
                target = self.windows[action.target_ref]
                if active != target and not (
                    (active.pid, active.started) == (target.pid, target.started)
                    and self.native.top(active.hwnd, 3) == target.hwnd
                ):
                    return "unknown", ""
            elif (active.pid, active.started) != launched:
                return "unknown", ""
        if after.check_result == "copy_created":
            return "verified", "copy_created"
        if isinstance(action, c.Edit):
            if after.document != old.document or action.target_ref not in after.nodes:
                return "unknown", ""
            # Reuse the value from the checked capture. A second UIA read can
            # block or observe an edit made after the user has taken over.
            actual = after.nodes.get("before:" + action.target_ref)
            value = watch.value if action.material else action.text
            if action.kind == "set_value":
                if actual == value:
                    return "verified", "value_matches"
                if actual and value and value.startswith(actual):
                    raise Partial
                return "unknown", ""
            before = old.nodes.get("before:" + action.target_ref)
            if actual is None or not value or before is None or not inserted(before, actual, value):
                return "unknown", ""
        if after.document != old.document:
            return "observed", "scene_changed"
        if (
            isinstance(action, c.Invoke | c.Edit | c.Key)
            and action.target_ref in after.nodes
            and old.target(action.target_ref).state_ref != after.target(action.target_ref).state_ref
        ):
            return "observed", "control_changed"
        # An invoked button may have been replaced, or a modal dialog added a new
        # set of controls. This only proves the interface changed, never a save.
        if (
            isinstance(action, c.Invoke | c.Key)
            and not old.truncated
            and not after.truncated
            and {t.target_ref for t in old.targets if t.actions}
            != {t.target_ref for t in after.targets if t.actions}
        ):
            return "observed", "control_changed"
        # A clock, caret or animation elsewhere cannot settle this operation.
        if isinstance(action, c.Click | c.Drag | c.Scroll) and old.pixel_change(after, action):
            return "observed", "scene_changed"
        # Even an apparently unchanged application can finish a slow write after this call.
        return "unknown", ""


def inserted(before: str, after: str, value: str) -> bool:
    """A complete insertion in one position, even when the prefix repeats the value."""
    if len(after) != len(before) + len(value):
        return False
    latest = next(
        (i for i, (a, b) in enumerate(zip(before, after, strict=False)) if a != b), len(before)
    )
    suffix = next(
        (
            i
            for i, (a, b) in enumerate(zip(reversed(before), reversed(after), strict=False))
            if a != b
        ),
        len(before),
    )
    return after.find(value, len(before) - suffix, latest + len(value)) >= 0


def file_id(path: Path) -> str:
    st = path.stat()
    return signature(path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
