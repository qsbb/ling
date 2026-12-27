"""Attach a paired Ling host to one *already authorized* Android QQ test session.

Does not create a session, install software, unlock, start QQ, or enumerate devices/apps.
Use an already running loopback Appium UiAutomator2 session on the SAME machine as its
loopback adb server. Exact signed-off APK set, profile, device, user, native activity,
foreground account and card are required. No real QQ build/profile is shipped as verified.

Native protocol: https://appium.github.io/appium-uiautomator2-driver/latest/reference/execute-methods/
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import json
import os
import re
import socket
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal

import httpx
from pydantic import Field, model_validator

from connectors.desktop.qq_windows import Command, Page
from connectors.sdk.qq_contract import (
    ARGUMENTS,
    CALL_WORK,
    OPEN_MINIAPP,
    OUTCOMES,
    SET,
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

PACKAGE = "com.tencent.mobileqq"
EL = "element-6066-11e4-a52e-4f735466cecf"
MAX_REPLY = 65536
_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_APK_NAME = re.compile(r"(?:base|split_[A-Za-z0-9_.-]+)\.apk")
_APK = re.compile(r"/data/app/(?:[A-Za-z0-9~_+=.-]+/)+(?:base|split_[A-Za-z0-9_.-]+)\.apk")
Serial = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Element(Strict):
    resource_id: str = Field(pattern=r"^com\.tencent\.mobileqq:id/[A-Za-z0-9_]{1,100}$")
    widget: str = Field(
        pattern=r"^(android\.(widget|view)|androidx\.[A-Za-z0-9_.]+|com\.tencent\.mobileqq\.[A-Za-z0-9_.]+)\.[A-Za-z][A-Za-z0-9_$]*$"
    )


class Screen(Strict):
    candidate_row: Element | None = None
    candidate_name: Element | None = None
    candidate_number: Element | None = None
    empty: Element | None = None
    end: Element | None = None
    call_state: CallState | None = None
    call_media: CallMedia | None = None
    page: Page
    marker: Element
    target: Element | None = None
    target_prefix: str = Field(default="", max_length=24)
    question: Element | None = None
    answer_needed: bool = False
    preference: Element | None = None
    record: Element | None = None
    code: str | None = None
    controls: dict[Command, Element] = Field(default_factory=dict, max_length=4)

    @model_validator(mode="after")
    def verify(self):
        if (
            self.page
            in {"results", "call_record", "result", "profile", "form", "ready", "evidence"}
            and self.target is None
        ):
            raise ValueError("准确目标不可省略")
        if (self.page == "evidence") != (self.code in OUTCOMES) or (
            self.page == "evidence" and self.controls
        ):
            raise ValueError("回执标记必须独立、只读")
        if self.page == "results" and (
            not all((self.candidate_row, self.candidate_name, self.candidate_number))
            or self.controls
        ):
            raise ValueError("结果必须可分行独立核对且不可点击")
        if self.page == "call_record" and not all((self.call_state, self.call_media, self.record)):
            raise ValueError("通话需提供可读原生会话号、媒体和状态")
        return self


class AndroidProfile(Strict):
    serial: Serial
    android_user: Annotated[int, Field(ge=0, le=99999)]
    apk_sha256: dict[str, Hash] = Field(min_length=1, max_length=32)
    activities: list[
        Annotated[
            str, Field(pattern=r"^(\.|com\.tencent\.mobileqq\.)[A-Za-z][A-Za-z0-9_.$]{0,180}$")
        ]
    ] = Field(min_length=1, max_length=32)
    account: Element
    account_prefix: str = Field(default="", max_length=24)
    human_only: list[Element] = Field(min_length=1, max_length=24)
    availability: dict[str, Element] = Field(min_length=1, max_length=len(ARGUMENTS))
    screens: dict[str, list[Screen]] = Field(min_length=1, max_length=len(ARGUMENTS))
    setting_labels: dict[Literal["notification_sound", "message_preview"], str] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def verify(self):
        if "base.apk" not in self.apk_sha256 or not all(
            _APK_NAME.fullmatch(n) for n in self.apk_sha256
        ):
            raise ValueError("必须钉住基础 APK 和全部拆包")
        if (
            self.availability.keys() != self.screens.keys()
            or not self.availability.keys() <= ARGUMENTS.keys()
        ):
            raise ValueError("动作必须有真实的前台可见入口")
        for name, pages in self.screens.items():
            validate_extension(name, pages)
            if not 1 <= len(pages) <= 24 or any(
                s.code and name not in OUTCOMES[s.code].actions for s in pages
            ):
                raise ValueError("不匹配的屏幕合同")
        return self


def host_binding(profile: AndroidProfile) -> str:
    # Bind the effective reviewed policy, not a caller-supplied device label.
    encoded = json.dumps(
        profile.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(b"ling:qq:android:1\x00" + encoded).hexdigest()


class BuildPin:
    """Read only the registered QQ package paths + digests, via existing adb server.
    No invoking/installing ADB, shell service, general command or input path.
    """

    def __init__(self, profile: AndroidProfile):
        self.p = profile
        self._paths: tuple[str, ...] = ()
        self._checked = 0.0
        self._allowed_apks: frozenset[str] = frozenset()

    def _exec(self, command: str) -> str:
        if command not in {
            "cmd activity get-current-user",
            f"cmd package path --user {self.p.android_user} {PACKAGE}",
        } and not (
            command.startswith("sha256sum ")
            and command.removeprefix("sha256sum ") in self._allowed_apks
        ):
            raise ValueError("非包身份检查不可执行")

        def exact(sock, n):
            b = b""
            while len(b) < n:
                t = sock.recv(n - len(b))
                if not t:
                    raise OSError("设备连接已断")
                b += t
            return b

        with socket.create_connection(("127.0.0.1", 5037), timeout=3) as s:
            for service in ("host:transport:" + self.p.serial, "exec:" + command):
                raw = service.encode("ascii")
                s.sendall(f"{len(raw):04x}".encode() + raw)
                if exact(s, 4) != b"OKAY":
                    raise OSError("已授权调试设备不可用")
            b = bytearray()
            while len(b) <= 8192:
                t = s.recv(2048)
                if not t:
                    return b.decode("ascii")
                b.extend(t)
            raise ValueError("包元数据过大")

    def matches(self) -> bool:
        user = str(self.p.android_user)
        if self._exec("cmd activity get-current-user").strip() != user:
            return False
        lines = self._exec(f"cmd package path --user {user} {PACKAGE}").splitlines()
        if not 1 <= len(lines) <= 32 or any(not s.startswith("package:") for s in lines):
            return False
        paths = tuple(sorted(s.removeprefix("package:") for s in lines))
        if any(not _APK.fullmatch(p) or ".." in p.split("/") for p in paths):
            return False
        names = [Path(p).name for p in paths]
        if len(set(names)) != len(names) or set(names) != self.p.apk_sha256.keys():
            return False
        # Android assigns a new installation directory on replacement. Rehash on
        # every directory change and periodically even if it stayed unchanged.
        if paths != self._paths or monotonic() - self._checked > 60:
            self._paths = ()
            self._allowed_apks = frozenset(paths)
            for p in paths:
                # No path from the model/CLI. Only an exact path returned by
                # PackageManager with the constrained grammar above can enter here.
                fields = self._exec("sha256sum " + p).strip().split()
                if fields != [self.p.apk_sha256[Path(p).name], p]:
                    return False
            self._paths, self._checked = paths, monotonic()
        return True


class NativeSession:
    """Closed UiAutomator2 wire vocabulary, no screenshot, page source or text selectors."""

    def __init__(self, client: httpx.Client, session: str):
        if not _SAFE_ID.fullmatch(session):
            raise ValueError("需要现有会话标识")
        if str(client.base_url.host) != "127.0.0.1" or client.base_url.scheme != "http":
            raise ValueError("只接受已授权的回环测试宿主")
        self.c = client
        self.prefix = f"/session/{session}"

    def _call(self, method, suffix, body=None):
        with self.c.stream(
            method, self.prefix + suffix, json=body, follow_redirects=False, timeout=1.8
        ) as r:
            if r.status_code != 200:
                raise OSError("原生宿主拒绝此步骤")
            b = bytearray()
            for t in r.iter_bytes(8192):
                b.extend(t)
                if len(b) > MAX_REPLY:
                    raise ValueError("原生回读过大")
            return json.loads(b)["value"]

    def session_matches(self, device: str) -> bool:
        caps = self._call("GET", "/appium/capabilities")

        def cap(key):
            return caps.get("appium:" + key, caps.get(key))

        if not isinstance(caps, dict):
            return False
        # Refuse unknown/implicit hardware selection, page-source logging,
        # automatic resets/grants and remote adb or system port remapping.
        return (
            caps.get("platformName", "").lower() == "android"
            and str(cap("automationName")).lower() == "uiautomator2"
            and cap("udid") == device
            and cap("deviceUDID") in (None, device)
            and cap("appPackage") == PACKAGE
            and cap("noReset") is True
            and cap("fullReset") in (None, False)
            and cap("autoGrantPermissions") in (None, False)
            and cap("printPageSourceOnFindFailure") in (None, False)
            and cap("remoteAdbHost") in (None, "127.0.0.1", "localhost")
            and cap("adbPort") in (None, 5037)
            and self._call("GET", "/timeouts").get("implicit") == 0
        )

    def foreground(self, allowed) -> bool:
        if self._call("GET", "/context") != "NATIVE_APP":
            return False

        def observed(action):
            return self._call("POST", "/execute/sync", {"script": "mobile: " + action, "args": []})

        if observed("getCurrentPackage") != PACKAGE:
            return False
        a = observed("getCurrentActivity")

        def normalize(v):
            return PACKAGE + v if v.startswith(".") else v

        return isinstance(a, str) and normalize(a) in {normalize(i) for i in allowed}

    def find(self, loc: Element, parent: str | None = None) -> str | None:
        ids, _ = self._ids(loc, parent, unique=True)
        return ids[0] if ids else None

    def find_many(self, loc: Element, parent: str):
        return self._ids(loc, parent, unique=False)

    def _ids(self, loc, parent, *, unique):
        path = "/elements" if parent is None else f"/element/{parent}/elements"
        rows = self._call("POST", path, {"using": "id", "value": loc.resource_id})
        if not isinstance(rows, list) or (unique and len(rows) > 1):
            raise ValueError("当前对象不唯一")
        return [self._validated(row[EL], loc) for row in rows[:6]], len(rows) > 6

    def _validated(self, ident, loc):
        if not isinstance(ident, str) or not _SAFE_ID.fullmatch(ident):
            raise ValueError("控件失效")
        if (
            self.attr(ident, "package") != PACKAGE
            or self.attr(ident, "resource-id") != loc.resource_id
            or self.attr(ident, "class") != loc.widget
            or self.attr(ident, "displayed") != "true"
        ):
            raise ValueError("控件不可见、漂移或来自其他窗口")
        return ident

    def attr(self, ident, key):
        if key not in {
            "package",
            "resource-id",
            "class",
            "displayed",
            "enabled",
            "clickable",
            "text",
            "checked",
            "checkable",
            "password",
        }:
            raise ValueError("不可读取该属性")
        return self._call("GET", f"/element/{ident}/attribute/{key}")

    def click(self, ident):
        self._call("POST", f"/element/{ident}/click", {})

    def fill(self, ident, value):
        if not isinstance(value, str) or not value.isprintable() or value.endswith((r"\n", r"\r")):
            raise ValueError("不允许可触发键盘提交的文本")
        self._call(
            "POST",
            "/execute/sync",
            {
                "script": "mobile: replaceElementValue",
                "args": [{"elementId": ident, "text": value}],
            },
        )


class AndroidQQ:
    def __init__(self, profile: AndroidProfile, native: NativeSession, pin: BuildPin):
        self.p, self.binding, self.n, self.pin = profile, host_binding(profile), native, pin

    def _root(self):
        return (
            self.n.session_matches(self.p.serial)
            and self.n.foreground(self.p.activities)
            and self.pin.matches()
        )

    def _text(self, loc, parent=None, *, limit=64):
        if loc is None:
            return None
        ident = self.n.find(loc, parent)
        if (
            not ident
            or self.n.attr(ident, "password") != "false"
            or loc.widget.endswith("EditText")
        ):
            return None
        value = self.n.attr(ident, "text")
        return value if isinstance(value, str) and len(value) <= limit else None

    def _who(self):
        text = self._text(self.p.account)
        return (
            text.removeprefix(self.p.account_prefix)
            if text and text.startswith(self.p.account_prefix)
            else None
        )

    def _personal(self):
        return any(self.n.find(loc) is not None for loc in self.p.human_only)

    def _call_visible(self, a):
        if a not in CALL_WORK:
            return True
        pages = [(s, c) for s in self.p.screens[a] if (c := self.n.find(s.marker))]
        if len(pages) != 1:
            return False
        s, c = pages[0]
        return bool(
            eligible_call_page(a, s.call_state)
            and self.n.find(s.target, c)
            and self.n.find(s.record, c)
            and (
                a == "qq.call.inspect"
                or (s.controls.get("commit") and self.n.find(s.controls["commit"], c))
            )
        )

    def capabilities(self):
        host = {"client_kind": "android_uiautomator2", "host_binding": self.binding}
        try:
            if self._root() and not self._personal():
                return Heartbeat(
                    **host,
                    receiver=self._who(),
                    capabilities=[
                        a
                        for a, loc in self.p.availability.items()
                        if self.n.find(loc) and self._call_visible(a)
                    ],
                )
        except (KeyError, ValueError, OSError, httpx.HTTPError, TypeError):
            pass
        return Heartbeat(**host)

    def _frame(self, task):
        if not self._root():
            return Frame("unavailable"), None, None
        if self._personal():
            return Frame("human"), None, None
        who = self._who()
        if who != task.receiver:
            return Frame("changed", who), None, None
        pages = [
            (s, el)
            for s in self.p.screens.get(task.capability_id, [])
            if (el := self.n.find(s.marker))
        ]
        if len(pages) != 1:
            return Frame("unavailable"), None, None
        s, el = pages[0]
        target = self._text(s.target, el)
        if target is not None:
            target = (
                target.removeprefix(s.target_prefix) if target.startswith(s.target_prefix) else None
            )
        if (
            task.capability_id in {"qq.client.read_setting", "qq.client.set_setting"}
            and task.target in self.p.setting_labels
        ):
            label = self.p.setting_labels[task.target]
            target = (
                task.target
                if target == label and list(self.p.setting_labels.values()).count(label) == 1
                else None
            )
        pref = self.n.find(s.preference, el) if s.preference else None
        value = (
            {"true": True, "false": False}.get(self.n.attr(pref, "checked"))
            if pref and self.n.attr(pref, "checkable") == "true"
            else None
        )
        frame = Frame(
            s.page,
            who,
            target,
            s.code,
            value,
            s.answer_needed,
            self._text(s.record, el)
            if task.capability_id not in CALL_WORK or target == task.target
            else None,
            self._text(s.question, el, limit=160) if s.answer_needed else None,
        )
        frame = extension_frame(
            task,
            s,
            el,
            frame,
            text=self._text,
            locate=lambda page, loc: self.n.find(loc, page),
            many=lambda page, loc: self.n.find_many(loc, page),
        )
        if (
            (s.page in {"results", "call_record"} or task.capability_id == OPEN_MINIAPP)
            and target == task.target
            and (
                not self._root()
                or self._personal()
                or self._who() != who
                or self.n.find(s.marker) != el
                or self._text(s.target, el) != s.target_prefix + task.target
                or s.page == "call_record"
                and self._text(s.record, el) != frame.record_ref
            )
        ):
            return Frame("changed"), None, None
        return frame, s, el

    def observe(self, task: Assignment):
        try:
            return self._frame(task)[0]
        except (KeyError, ValueError, OSError, httpx.HTTPError, TypeError):
            return Frame("unavailable")

    def operate(self, task, frame, command):
        try:
            fresh, s, page = self._frame(task)
            if (
                not s
                or fresh != frame
                or fresh.account != task.receiver
                or (s.target and fresh.target != task.target)
            ):
                return False
            loc = s.controls.get(command)
            ident = self.n.find(loc, page) if loc else None
            if (
                not ident
                or self.n.attr(ident, "enabled") != "true"
                or self.n.attr(ident, "password") != "false"
            ):
                return False
            fill = command in {"enter_target", "enter_answer"}
            if fill:
                if loc.widget != "android.widget.EditText":
                    return False
                text = (
                    task.target if command == "enter_target" else task.args["verification_answer"]
                )
            else:
                if self.n.attr(ident, "clickable") != "true":
                    return False
                if self.n.attr(ident, "checkable") == "true" and not (
                    task.capability_id == SET
                    and command == "commit"
                    and fresh.value is not None
                    and fresh.value is not task.args["enabled"]
                ):
                    return False
            if (
                not self.n.foreground(self.p.activities)
                or self._personal()
                or self._who() != task.receiver
            ):
                return False
            # Lookup the very same current page and current target card, not an opaque
            # stale element from a recycled search list/different foreground.
            if s.target and self._frame(task) != (fresh, s, page):
                return False
            if self.n.find(loc, page) != ident or monotonic() >= input_deadline.get():
                return False
            if fill:
                self.n.fill(ident, text)
            else:
                self.n.click(ident)
            return True
        except (KeyError, ValueError, OSError, httpx.HTTPError, TypeError):
            return False


def main():
    import sys

    if sys.argv[1:] == ["--profile-schema"]:

        def example(name, role):
            return {
                "resource_id": PACKAGE + ":id/" + name,
                "widget": "android.widget."
                + {"marker": "FrameLayout", "text": "TextView", "button": "Button"}[role],
            }

        print(json.dumps(profile_schema(AndroidProfile, example), ensure_ascii=False, indent=2))
        return
    p = argparse.ArgumentParser(
        description="仅附着已经授权的本机 UiAutomator2 原生 QQ 测试会话；不安装、不登录、不发现设备。"
    )
    p.add_argument("--profile", required=True, type=Path)
    p.add_argument("--profile-sha256", required=True, help="线下核准的完整合同摘要")
    p.add_argument("--binding", action="store_true", help="仅打印应授予的设备合同摘要，不连接设备")
    p.add_argument("--session", help="操作者已启动的 NATIVE_APP UiAutomator2 会话")
    p.add_argument("--appium-port", type=int, default=4723)
    p.add_argument("--url", help="Ling HTTPS 根地址；仅回环可用 HTTP")
    args = p.parse_args()
    with args.profile.open("rb") as f:
        data = f.read(131073)
    if len(data) > 131072 or hashlib.sha256(data).hexdigest() != args.profile_sha256:
        p.error("合同过大或未经核准")
    profile = AndroidProfile.model_validate_json(data)
    binding = host_binding(profile)
    if args.binding:
        print(binding)
        return
    if (
        not args.session
        or not _SAFE_ID.fullmatch(args.session)
        or not args.url
        or not 0 < args.appium_port < 65536
    ):
        p.error("必须指定既有会话、回环宿主端口和 Ling 服务地址")
    url = httpx.URL(args.url)
    if (
        not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or not (
            url.scheme == "https"
            or (url.scheme == "http" and url.host in {"127.0.0.1", "::1", "localhost"})
        )
    ):
        p.error("需要 HTTPS 根地址或回环 HTTP")
    token = os.environ.get("LING_DESKTOP_TOKEN") or getpass.getpass(
        "受信任主机的现有桌面配对令牌："
    )
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        p.error("配对令牌无效")

    async def run():
        with httpx.Client(base_url=f"http://127.0.0.1:{args.appium_port}", trust_env=False) as ui:
            native = NativeSession(ui, args.session)
            async with httpx.AsyncClient(
                base_url=url,
                headers={"Authorization": "Bearer " + token},
                trust_env=False,
                follow_redirects=False,
            ) as c:
                host = QQCompanion(c, AndroidQQ(profile, native, BuildPin(profile)))
                while True:
                    try:
                        await host.tick()
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code != 409:
                            raise
                    except (httpx.TransportError, TimeoutError):
                        await asyncio.sleep(1)
                    await asyncio.sleep(0.5)

    asyncio.run(run())


if __name__ == "__main__":
    main()
