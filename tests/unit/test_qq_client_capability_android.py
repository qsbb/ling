"""A synthetic UiAutomator2 HTTP endpoint and synthetic package metadata; never ADB/device."""

from __future__ import annotations

import json
from contextlib import contextmanager
from time import monotonic

import httpx
import pytest
from connectors.desktop.qq_android import (
    EL,
    PACKAGE,
    AndroidProfile,
    AndroidQQ,
    BuildPin,
    NativeSession,
    host_binding,
)
from connectors.sdk.qq_contract import APPLY, Grant, decode
from connectors.sdk.qq_host import input_deadline, perform
from pydantic import ValidationError

from tests.unit.test_qq_client_capability_receipts import ACCOUNT, TARGET, task


def label(id, widget="TextView"):
    return {"resource_id": PACKAGE + ":id/" + id, "widget": "android.widget." + widget}


def profile():
    return AndroidProfile.model_validate(
        {
            "serial": "emulator-5554",
            "android_user": 0,
            "apk_sha256": {"base.apk": "a" * 64},
            "activities": [".ui.Synthetic"],
            "account": label("self"),
            "account_prefix": "QQ：",
            "human_only": [label("human", "FrameLayout")],
            "availability": {APPLY: label("qqroot", "FrameLayout")},
            "screens": {
                APPLY: [
                    {
                        "page": "ready",
                        "marker": label("ready", "FrameLayout"),
                        "target": label("group"),
                        "controls": {"commit": label("apply", "Button")},
                    },
                    {
                        "page": "evidence",
                        "marker": label("sent", "FrameLayout"),
                        "target": label("group"),
                        "code": "group_pending",
                        "record": label("receipt"),
                    },
                ]
            },
        }
    )


class Synthetic:
    def __init__(self):
        self.version = "a" * 64
        self.dir = "/data/app/~~QQ-fixture/com.tencent.mobileqq-fixture/"
        self.serial = "emulator-5554"
        self.user = "0"
        self.group = TARGET
        self.account = ACCOUNT
        self.pkg = PACKAGE
        self.activity = ".ui.Synthetic"
        self.context = "NATIVE_APP"
        self.human = False
        self.extra = False
        self.duplicate = False
        self.page = "ready"
        self.timed_out = False
        self.clicks = 0
        self.requests = []
        self.commands = []
        self.nodes = {}

    def metadata(self, cmd):
        self.commands.append(cmd)
        if cmd == "cmd activity get-current-user":
            return self.user + "\n"
        if cmd == "cmd package path --user 0 " + PACKAGE:
            paths = [self.dir + "base.apk"] + ([self.dir + "split_other.apk"] if self.extra else [])
            return "".join("package:" + p + "\n" for p in paths)
        if cmd == "sha256sum " + self.dir + "base.apk":
            return self.version + "  " + self.dir + "base.apk\n"
        raise AssertionError("not an approved package identity query")

    def serve(self, request):
        suffix = request.url.path.removeprefix("/session/session_1")
        params = json.loads(request.content or b"{}")
        self.requests.append((request.method, suffix, params))
        if suffix == "/appium/capabilities":
            out = {
                "platformName": "Android",
                "appium:automationName": "UiAutomator2",
                "appium:udid": self.serial,
                "deviceUDID": self.serial,
                "appium:appPackage": PACKAGE,
                "appium:noReset": True,
            }
        elif suffix == "/timeouts":
            out = {"implicit": 0}
        elif suffix == "/context":
            out = self.context
        elif suffix == "/execute/sync":
            out = {
                "mobile: getCurrentPackage": self.pkg,
                "mobile: getCurrentActivity": self.activity,
            }[params["script"]]
        elif suffix.endswith("/elements"):
            assert params["using"] == "id" and params["value"].startswith(PACKAGE + ":id/")
            short = params["value"].split("/")[-1]
            parent = None if suffix == "/elements" else suffix.split("/")[2]
            if parent is None:
                matches = short in {"qqroot", "self", self.page} or (
                    short == "human" and self.human
                )
            elif parent == self.page:
                matches = (
                    short == "group"
                    or (short == "apply" and self.page == "ready")
                    or (short == "receipt" and self.page == "sent")
                )
            else:
                matches = False
            out = [{EL: short}] if matches else []
            if short == self.page and self.duplicate:
                out += out
        elif "/attribute/" in suffix:
            _, _, ident, _, attr = suffix.split("/")
            assert ident not in {"human", "qqroot"} or attr not in {"text", "content-desc"}
            widget = {
                "qqroot": "FrameLayout",
                "ready": "FrameLayout",
                "sent": "FrameLayout",
                "apply": "Button",
                "human": "FrameLayout",
            }.get(ident, "TextView")
            vals = {
                "package": PACKAGE,
                "resource-id": PACKAGE + ":id/" + ident,
                "class": "android.widget." + widget,
                "displayed": "true",
                "enabled": "true",
                "password": "false",
                "clickable": str(ident == "apply").lower(),
                "checkable": "false",
                "text": {
                    "self": "QQ：" + self.account,
                    "group": self.group,
                    "receipt": "original_record_1",
                }.get(ident, ""),
            }
            out = vals[attr]
        elif suffix == "/element/apply/click":
            assert self.page == "ready"
            self.clicks += 1
            self.page = "sent"
            if self.timed_out:
                raise httpx.ReadTimeout("ack lost")
            out = None
        else:
            raise AssertionError("not an approved UI endpoint: " + suffix)
        return httpx.Response(200, json={"value": out})


@contextmanager
def synthetic_host():
    p = profile()
    dev = Synthetic()
    pin = BuildPin(p)
    pin._exec = dev.metadata
    with httpx.Client(
        base_url="http://127.0.0.1:4723", transport=httpx.MockTransport(dev.serve)
    ) as c:
        yield dev, AndroidQQ(p, NativeSession(c, "session_1"), pin)


@pytest.mark.parametrize(
    "fault,status,clicks",
    [
        ("normal", "submitted", 1),
        ("context", "unsupported", 0),
        ("package", "unsupported", 0),
        ("activity", "unsupported", 0),
        ("account", "denied", 0),
        ("target", "denied", 0),
        ("serial", "unsupported", 0),
        ("user", "unsupported", 0),
        ("version", "unsupported", 0),
        ("split", "unsupported", 0),
        ("duplicate", "unsupported", 0),
        ("human", "waiting_human", 0),
        ("replaced_build", "unknown", 0),
        ("lost_ack", "unknown", 1),
    ],
)
async def test_android_product_driver_requires_the_exact_signed_off_surface(fault, status, clicks):
    with synthetic_host() as (d, driver):
        t = task()
        if fault == "context":
            d.context = "WEBVIEW_QQ"
        if fault == "package":
            d.pkg = "other.package"
        if fault == "activity":
            d.activity = ".ui.Other"
        if fault == "account":
            d.account = "88888"
        if fault == "target":
            d.group = "77777"
        if fault == "serial":
            d.serial = "emulator-6000"
        if fault == "user":
            d.user = "10"
        if fault == "version":
            d.version = "b" * 64
        if fault == "split":
            d.extra = True
        if fault == "duplicate":
            d.duplicate = True
        if fault == "human":
            d.human = True
        if fault == "lost_ack":
            d.timed_out = True
        heart = driver.capabilities()
        assert (
            heart.host_binding == host_binding(driver.p)
            and heart.client_kind == "android_uiautomator2"
        )
        crossed = []

        async def permit(boundary):
            crossed.append(boundary)
            if fault == "replaced_build":
                d.dir = "/data/app/other/base-updated/"
                d.version = "b" * 64
            return True

        lease = input_deadline.set(monotonic() + 5)
        try:
            proof = await perform(t, driver, permit)
        finally:
            input_deadline.reset(lease)
        r = decode(t, proof, crossed=True in crossed)
        assert r["status"] == status and d.clicks == clicks
        assert len(crossed) <= 1
        if fault == "normal":
            assert proof.record_ref == "original_record_1"
        if fault == "human":
            assert not any(s.endswith("/attribute/text") for _, s, _ in d.requests)
        assert all(
            "shell" not in str(p) and "/source" not in s and "/screenshot" not in s
            for _, s, p in d.requests
        )


def test_android_identity_contract_rejects_profile_escalation_and_wrong_end():
    p = profile()
    changed = p.model_copy(update={"serial": "emulator-new"})
    assert host_binding(p) != host_binding(changed)
    data = p.model_dump()
    data["account"]["resource_id"] = "other.package:id/password"
    with pytest.raises(ValidationError):
        AndroidProfile.model_validate(data)
    with pytest.raises(ValueError), httpx.Client(base_url="http://192.0.2.1") as c:
        NativeSession(c, "session_1")
    with pytest.raises(ValueError):
        BuildPin(p)._exec("input tap 1 1")
    scope = {
        "instance_id": "i",
        "receiver": ACCOUNT,
        "window_id": "w",
        "subject_id": "s",
        "actions": [APPLY],
        "targets": [TARGET],
    }
    assert Grant.model_validate(scope).client_kind == "windows_uia"
    with pytest.raises(ValidationError):
        Grant(**scope, client_kind="android_uiautomator2")
    with pytest.raises(ValidationError):
        Grant(**scope, host_binding=host_binding(p))
