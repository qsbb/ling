"""Run the real Windows accessibility mapping against a synthetic element tree (no desktop)."""

from __future__ import annotations

from time import monotonic
from types import SimpleNamespace

import pytest
from connectors.desktop.qq_windows import Profile, WindowsQQ
from connectors.sdk.qq_contract import APPLY
from connectors.sdk.qq_host import input_deadline, perform

from tests.unit.test_qq_client_capability_receipts import ACCOUNT, TARGET, task


class Element:
    def __init__(self, ident, typ, *, title="", children=(), on_invoke=None):
        self.ident = ident
        self.element_info = SimpleNamespace(name=title, control_type=typ, process_id=70)
        self.element_info.element = self
        self.children = list(children)
        self.on_invoke = on_invoke
        self.handle = 123
        self.iface_invoke = SimpleNamespace(Invoke=self._invoke)

    def _invoke(self):
        assert self.on_invoke is not None
        self.on_invoke()

    def process_id(self):
        return 70

    def top_level_parent(self):
        return self

    def FindAll(self, scope, condition):
        assert scope == 4
        found = []
        for child in self.children:
            if child.ident == condition:
                found.append(child)
            sub = child.FindAll(scope, condition)
            found.extend(sub.GetElement(i) for i in range(sub.Length))
        return SimpleNamespace(Length=len(found), GetElement=found.__getitem__)

    def is_visible(self):
        return True

    def is_enabled(self):
        return True


def loc(ident, kind="Pane"):
    return {"automation_id": ident, "control_type": kind}


def synthetic(monkeypatch):
    mods = []
    root = Element("root", "Window")
    label = Element("group_id", "Text", title="群号：" + TARGET)
    card = Element("confirmation", "Pane", children=[label])
    pending = Element(
        "pending_record", "Pane", children=[label, Element("record_id", "Text", title="record_1")]
    )

    def submitted():
        mods.append("submit")
        root.children.remove(card)
        root.children.append(pending)

    button = Element("action", "Button", on_invoke=submitted)
    card.children.append(button)
    root.children = [Element("self", "Text", title="QQ：" + ACCOUNT), card]
    driver = object.__new__(WindowsQQ)

    def exact(prop, identifier):
        assert prop == 30011
        return identifier

    driver.automation = SimpleNamespace(CreatePropertyCondition=exact)
    driver.wrap = lambda elem: elem
    driver.profile = Profile.model_validate(
        {
            "executable": "/synthetic/QQ.exe",
            "executable_sha256": "a" * 64,
            "window_class": "ReviewedClass",
            "account": loc("self", "Text"),
            "account_prefix": "QQ：",
            "human_only": [loc("personal")],
            "availability": {APPLY: loc("confirmation")},
            "screens": {
                APPLY: [
                    {
                        "page": "ready",
                        "marker": loc("confirmation"),
                        "target": loc("group_id", "Text"),
                        "target_prefix": "群号：",
                        "controls": {"commit": loc("action", "Button")},
                    },
                    {
                        "page": "evidence",
                        "code": "group_pending",
                        "marker": loc("pending_record"),
                        "target": loc("group_id", "Text"),
                        "target_prefix": "群号：",
                        "native_record_id": loc("record_id", "Text"),
                    },
                ]
            },
        }
    )
    monkeypatch.setattr(driver, "_root", lambda: root)
    driver.foreground = lambda: 123
    return driver, root, card, mods


@pytest.mark.parametrize(
    "change,code,count",
    [
        ("none", "group_pending", 1),
        ("ambiguous_result", "no_control", 0),
        ("wrong_target", "scope_changed", 0),
        ("account_switch", "unresolved", 0),
        ("personal_check", "personal_check", 0),
        ("lost_foreground", "unresolved", 0),
        ("duplicate_button", "unresolved", 0),
        ("permit_expired", "unresolved", 0),
    ],
)
async def test_pinned_page_exact_card_and_submit_invocation(monkeypatch, change, code, count):
    driver, root, card, calls = synthetic(monkeypatch)
    assert driver.capabilities().receiver == ACCOUNT
    if change == "ambiguous_result":
        root.children.append(Element("confirmation", "Pane"))
    if change == "wrong_target":
        card.children[0].element_info.name = "群号：88888"
    if change == "personal_check":
        root.children.append(Element("personal", "Pane"))
    if change == "duplicate_button":
        card.children.append(Element("action", "Button"))

    async def permit(_):
        if change == "account_switch":
            root.children[0].element_info.name = "QQ：99999"
        if change == "lost_foreground":
            driver.foreground = lambda: 666
        return True

    token = input_deadline.set(monotonic() + (-1 if change == "permit_expired" else 5))
    try:
        proof = await perform(task(), driver, permit)
    finally:
        input_deadline.reset(token)
    assert proof.code == code and len(calls) == count
    if count:
        assert proof.record_ref == "record_1" and proof.target == TARGET
