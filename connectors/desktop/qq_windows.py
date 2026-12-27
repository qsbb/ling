"""Foreground-only Windows UI Automation backend for the QQ companion.

A *reviewed QQ build + accessibility profile* must be supplied by the operator.
No guessed text/coordinates/hotkeys, arbitrary commands, credential handling, or
unscoped UI tree dumps. A changed build or ambiguous control is not executable.
Start with: python -m connectors.desktop.qq_windows --help
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import getpass
import hashlib
import json
import os
import sys
from pathlib import Path
from time import monotonic
from typing import Any, Literal

import httpx
from pydantic import Field, model_validator

from connectors.sdk.qq_contract import (
    ARGUMENTS,
    CALL_WORK,
    OPEN_MINIAPP,
    OUTCOMES,
    Assignment,
    CallMedia,
    CallState,
    Heartbeat,
    Strict,
)
from connectors.sdk.qq_extended import (
    eligible_call_page,
    extension_frame,
    profile_schema,
    validate_extension,
)
from connectors.sdk.qq_host import Frame, QQCompanion, input_deadline

Control = Literal["Text", "Edit", "Button", "CheckBox", "Pane", "Group", "ListItem", "Window"]
Command = Literal[
    "open_lookup",
    "enter_target",
    "search_exact",
    "open_exact",
    "open_form",
    "open_settings",
    "open_preference",
    "enter_answer",
    "commit",
]
Page = Literal[
    "home",
    "search",
    "query_ready",
    "result",
    "profile",
    "settings_home",
    "form",
    "ready",
    "evidence",
    "results",
    "call_record",
]


class Locator(Strict):
    automation_id: str = Field(min_length=1, max_length=160)
    control_type: Control


class Screen(Strict):
    candidate_row: Locator | None = None
    candidate_name: Locator | None = None
    candidate_number: Locator | None = None
    empty: Locator | None = None
    end: Locator | None = None
    call_state: CallState | None = None
    call_media: CallMedia | None = None
    page: Page
    # This must uniquely identify this page AND its action-specific state (e.g.
    # a pending record vs. a membership view), never a transient generic toast.
    marker: Locator
    target: Locator | None = None
    target_prefix: str = Field(default="", max_length=32)
    setting_value: Locator | None = None
    native_record_id: Locator | None = None
    question_label: Locator | None = None
    answer_needed: bool = False
    code: str | None = None
    controls: dict[Command, Locator] = Field(default_factory=dict, max_length=4)

    @model_validator(mode="after")
    def valid(self) -> Screen:
        if (
            self.page
            in {"results", "call_record", "result", "profile", "form", "ready", "evidence"}
            and not self.target
        ):
            raise ValueError("需要可独立回读的目标准确编号或偏好键")
        if (self.page == "evidence") != (self.code in OUTCOMES):
            raise ValueError("回执页需要专属证据码")
        if self.page == "evidence" and self.controls:
            raise ValueError("回执页不可写")
        if self.page == "results" and (
            not all((self.candidate_row, self.candidate_name, self.candidate_number))
            or self.controls
        ):
            raise ValueError("结果必须可分行独立核对且不可点击")
        if self.page == "call_record" and not all(
            (self.call_state, self.call_media, self.native_record_id)
        ):
            raise ValueError("通话需提供可读原生会话号、媒体和状态")
        return self


class Profile(Strict):
    executable: str = Field(min_length=1, max_length=512)
    executable_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    window_class: str = Field(min_length=1, max_length=160)
    account: Locator
    account_prefix: str = Field(default="", max_length=32)
    setting_labels: dict[str, str] = Field(default_factory=dict)
    # Markers only; the companion never reads the contents of these surfaces.
    human_only: list[Locator] = Field(min_length=1, max_length=32)
    availability: dict[str, Locator] = Field(min_length=1, max_length=len(ARGUMENTS))
    screens: dict[str, list[Screen]] = Field(min_length=1, max_length=len(ARGUMENTS))

    @model_validator(mode="after")
    def valid(self) -> Profile:
        if (
            Path(self.executable).name.lower() != "qq.exe"
            or not Path(self.executable).is_absolute()
        ):
            raise ValueError("需要已复核的 QQ.exe 绝对路径")
        if (
            self.screens.keys() != self.availability.keys()
            or not set(self.screens) <= ARGUMENTS.keys()
        ):
            raise ValueError("不认识的客户端动作")
        if not self.setting_labels.keys() <= {"notification_sound", "message_preview"}:
            raise ValueError("不认识的偏好键")
        for action, screens in self.screens.items():
            if not screens or len(screens) > 32:
                raise ValueError("无界或空页面合同")
            validate_extension(action, screens)
            for s in screens:
                if s.code and action not in OUTCOMES[s.code].actions:
                    raise ValueError("动作与证据不匹配")
        return self


class WindowsQQ:
    profile: Profile
    foreground: Any
    desktop: Any
    automation: Any
    wrap: Any

    def __init__(self, profile: Profile):
        if sys.platform != "win32":
            raise OSError("需要已登录的 Windows QQ 桌面")
        from pywinauto import Desktop
        from pywinauto.controls.uiawrapper import UIAWrapper
        from pywinauto.uia_defines import IUIA
        from pywinauto.uia_element_info import UIAElementInfo

        self.profile = profile
        self.desktop = Desktop(backend="uia")
        self.automation = IUIA().iuia
        self.wrap = lambda native: UIAWrapper(UIAElementInfo(native))
        self.foreground = ctypes.windll.user32.GetForegroundWindow  # type: ignore[attr-defined]
        self.foreground.restype = ctypes.c_void_p
        self._verified_file: tuple | None = None

    def _root(self):
        import psutil

        hwnd = self.foreground()
        if not hwnd:
            return None
        root = self.desktop.window(handle=hwnd).wrapper_object()
        if root.element_info.class_name != self.profile.window_class:
            return None
        path = Path(psutil.Process(root.process_id()).exe()).resolve(strict=True)
        if path != Path(self.profile.executable).resolve(strict=True):
            return None
        st = path.stat()
        identity = (path, st.st_ino, st.st_size, st.st_mtime_ns)
        if identity != self._verified_file:
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != self.profile.executable_sha256:
                    return None
            self._verified_file = identity
        return root if self.foreground() == hwnd else None

    def _matches(self, root, loc: Locator, *, limit=2):
        # Filter on the native AutomationIdPropertyId BEFORE enumerating results.
        # UIAWrapper.descendants does not promise an auto_id filter across versions.
        condition = self.automation.CreatePropertyCondition(30011, loc.automation_id)
        items = root.element_info.element.FindAll(4, condition)  # TreeScope_Descendants
        if items.Length > 64:
            raise RuntimeError("ambiguous control")
        matches = []
        for i in range(items.Length):
            c = self.wrap(items.GetElement(i))
            if (
                c.element_info.control_type == loc.control_type
                and c.is_visible()
                and c.process_id() == root.process_id()
            ):
                matches.append(c)
                if len(matches) == limit:
                    break
        return matches

    def _many_rows(self, root, loc):
        rows = self._matches(root, loc, limit=7)
        return rows[:6], len(rows) > 6

    def _call_visible(self, a, root):
        if a not in CALL_WORK:
            return True
        pages = [
            (s, c)
            for s in self.profile.screens[a]
            if (c := self._control(root, s.marker)) is not None
        ]
        if len(pages) != 1:
            return False
        s, c = pages[0]
        return bool(
            eligible_call_page(a, s.call_state)
            and self._control(c, s.target)
            and self._control(c, s.native_record_id)
            and (a == "qq.call.inspect" or self._control(c, s.controls.get("commit")))
        )

    def _control(self, root, loc):
        matches = self._matches(root, loc) if loc is not None else []
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _text(control):
        if control is None or control.element_info.control_type != "Text":
            return None
        value = control.element_info.name
        return value if isinstance(value, str) and len(value) <= 64 else None

    def _account(self, root):
        text = self._text(self._control(root, self.profile.account))
        prefix = self.profile.account_prefix
        return text.removeprefix(prefix) if text is not None and text.startswith(prefix) else None

    def _human(self, root):
        # Multiple matching security markers are still blockers.
        return any(self._matches(root, loc) for loc in self.profile.human_only)

    def capabilities(self) -> Heartbeat:
        try:
            root = self._root()
            if root is not None and not self._human(root):
                return Heartbeat(
                    receiver=self._account(root),
                    capabilities=[
                        a
                        for a, loc in self.profile.availability.items()
                        if self._control(root, loc) is not None and self._call_visible(a, root)
                    ],
                )
        except Exception:  # UIA process / element may disappear between any two reads
            pass
        return Heartbeat()

    def _frame(self, task: Assignment):
        root = self._root()
        if root is None:
            return Frame("unavailable"), None, None
        if self._human(root):
            return Frame("human"), None, None
        who = self._account(root)
        if who != task.receiver:
            return Frame("changed", who), None, None
        pages = []
        for screen in self.profile.screens.get(task.capability_id, []):
            matches = self._matches(root, screen.marker)
            if len(matches) > 1:
                return Frame("unavailable"), None, None
            if matches:
                pages.append((screen, matches[0]))
        if len(pages) != 1:
            return Frame("unavailable"), None, None
        page, container = pages[0]
        # Lookup is *within the current matched card/page*, never pair a number
        # from one search result with a button in another.
        target = self._text(self._control(container, page.target))
        if target is not None:
            target = (
                target.removeprefix(page.target_prefix)
                if target.startswith(page.target_prefix)
                else None
            )
        if (
            task.capability_id in {"qq.client.read_setting", "qq.client.set_setting"}
            and task.target in self.profile.setting_labels
        ):
            label = self.profile.setting_labels[task.target]
            target = (
                task.target
                if target == label and list(self.profile.setting_labels.values()).count(label) == 1
                else None
            )
        val = self._control(container, page.setting_value)
        value = val.iface_toggle.CurrentToggleState if val is not None else None
        frame = Frame(
            page.page,
            who,
            target,
            page.code,
            (bool(value) if value in (0, 1) else None),
            page.answer_needed,
            self._text(self._control(container, page.native_record_id))
            if task.capability_id not in CALL_WORK or target == task.target
            else None,
            self._text(self._control(container, page.question_label))
            if page.answer_needed
            else None,
        )
        frame = extension_frame(
            task,
            page,
            container,
            frame,
            text=lambda loc, par: self._text(self._control(par, loc)),
            locate=self._control,
            many=self._many_rows,
        )
        if (
            page.page in {"results", "call_record"} or task.capability_id == OPEN_MINIAPP
        ) and target == task.target:
            now = self._root()
            if (
                now is None
                or now.handle != root.handle
                or self._human(now)
                or self._account(now) != who
            ):
                return Frame("changed"), None, None
            live = self._control(now, page.marker)
            if (
                not live
                or self._text(self._control(live, page.target)) != page.target_prefix + task.target
            ):
                return Frame("changed"), None, None
            if (
                page.page == "call_record"
                and self._text(self._control(live, page.native_record_id)) != frame.record_ref
            ):
                return Frame("changed"), None, None
        return frame, page, container

    def observe(self, task: Assignment) -> Frame:
        try:
            return self._frame(task)[0]
        except Exception:
            return Frame("unavailable")

    def operate(self, task: Assignment, frame: Frame, command: str) -> bool:
        # Never retry an Invoke, even if UIA throws after the action was sent.
        try:
            fresh, page, container = self._frame(task)
            if page is None or fresh != frame or fresh.account != task.receiver:
                return False
            if page.target and fresh.target != task.target:
                return False
            ctrl = self._control(container, page.controls.get(command))
            if (
                not ctrl
                or not ctrl.is_enabled()
                or ctrl.element_info.process_id != container.element_info.process_id
            ):
                return False
            if (
                monotonic() >= input_deadline.get()
                or self.foreground() != container.top_level_parent().handle
            ):
                return False
            if command in {"enter_target", "enter_answer"}:
                if (
                    ctrl.element_info.control_type != "Edit"
                    or ctrl.element_info.element.CurrentIsPassword
                ):
                    return False
                ctrl.iface_value.SetValue(
                    task.target if command == "enter_target" else task.args["verification_answer"]
                )
            elif (
                command == "commit"
                and task.capability_id == "qq.client.set_setting"
                and ctrl.element_info.control_type == "CheckBox"
            ):
                expected = task.args.get("enabled")
                previous = ctrl.iface_toggle.CurrentToggleState
                if (
                    type(expected) is not bool
                    or previous not in (0, 1)
                    or bool(previous) == expected
                ):
                    return False
                ctrl.iface_toggle.Toggle()
            elif ctrl.element_info.control_type == "Button":
                ctrl.iface_invoke.Invoke()
            else:
                return False
            return True
        except Exception:
            return False


async def run(client: httpx.AsyncClient, profile: Profile) -> None:
    host = QQCompanion(client, WindowsQQ(profile))
    while True:
        try:
            await host.tick()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:  # unpair / bad authentication stops the host
                raise
        except (httpx.TransportError, TimeoutError):
            # Poll for new work after a disconnect. Never replay a previous GUI command.
            await asyncio.sleep(1)
        await asyncio.sleep(0.5)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="已配对的 QQ Windows 前台操作端，不自动登录或猜测控件。"
    )
    if sys.argv[1:] == ["--profile-schema"]:

        def example(name, role):
            return {
                "automation_id": name,
                "control_type": {"marker": "Pane", "text": "Text", "button": "Button"}[role],
            }

        print(json.dumps(profile_schema(Profile, example), ensure_ascii=False, indent=2))
        return
    parser.epilog = (
        "仅在 Windows 安装 Ling 的 qq-desktop extra。用 --profile-schema 可离线导出合同格式。"
        "合同必须按当前 QQ 构建实机核准；没有核准样本时不要猜控件或启动自动操作。"
    )
    parser.add_argument("--url", required=True, help="Ling HTTPS 根地址；仅本机可用 HTTP")
    parser.add_argument(
        "--profile", type=Path, required=True, help="该 QQ 版本经人工核准的无障碍控件合同 JSON"
    )
    parser.add_argument(
        "--profile-sha256", required=True, help="单独核准的合同 SHA256，不接受在线下载"
    )
    args = parser.parse_args()
    data = args.profile.read_bytes()
    if len(data) > 128 * 1024 or hashlib.sha256(data).hexdigest() != args.profile_sha256:
        parser.error("合同摘要不符或过大")
    url = httpx.URL(args.url)
    if (
        (
            url.scheme != "https"
            and (url.scheme != "http" or url.host not in {"localhost", "127.0.0.1", "::1"})
        )
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or url.path not in ("/", "")
    ):
        parser.error("请使用 HTTPS（或回环 HTTP）根地址")
    profile = Profile.model_validate_json(data)
    token = os.environ.get("LING_DESKTOP_TOKEN") or getpass.getpass("已有桌面配对令牌：")
    if len(token) != 43 or not token.isascii() or any(c.isspace() for c in token):
        parser.error("已有配对令牌无效")

    async def start():
        async with httpx.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
            trust_env=False,
        ) as client:
            await run(client, profile)

    asyncio.run(start())


if __name__ == "__main__":
    main()
