"""Reviewed-control transport with synthetic controls only; no real QQ or device."""

from __future__ import annotations

from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
from connectors.desktop.qq_android import NativeSession
from connectors.desktop.qq_windows import Profile
from connectors.sdk.qq_contract import (
    ANSWER,
    CALL_INSPECT,
    CONTACT_NAMES,
    DECLINE,
    GROUP_NAMES,
    HANG,
    SEARCH,
    decode,
)
from connectors.sdk.qq_host import input_deadline, perform

from tests.unit.test_qq_client_capability_receipts import TARGET, task
from tests.unit.test_qq_client_capability_uia import Element, loc, synthetic

Q = "青松"
REF = "qr_" + "a" * 40


def assignment(action, *, record="session_1"):
    return task().model_copy(
        update=dict(
            capability_id=action,
            target=Q if action in SEARCH else TARGET,
            call_session=record if action in (ANSWER, DECLINE, HANG) else None,
            call_media="voice" if action in (ANSWER, DECLINE, HANG) else None,
            args={"query": Q}
            if action in SEARCH
            else {
                "contact_number": TARGET,
                **({"call_ref": REF} if action in (ANSWER, HANG, DECLINE) else {}),
            },
        )
    )


def native(monkeypatch, action, screens):
    driver, root, *_ = synthetic(monkeypatch)
    raw = driver.profile.model_dump()
    raw.update(availability={action: loc("active")}, screens={action: screens})
    driver.profile = Profile.model_validate(raw)
    root.children = [root.children[0], Element("active", "Pane")]
    return driver, root


@pytest.mark.parametrize("action", [GROUP_NAMES, CONTACT_NAMES])
@pytest.mark.parametrize(
    "view,expected,total",
    [
        ("twins", "matching_names", 2),
        ("wrong", "scope_changed", 0),
        ("empty", "matching_names", 0),
        ("loading", "no_control", 0),
        ("partial", "matching_names", 2),
    ],
)
async def test_scoped_name_search_no_automatic_choice(monkeypatch, action, view, expected, total):
    result = dict(
        page="results",
        marker=loc("results"),
        target=loc("query", "Text"),
        candidate_row=loc("row", "ListItem"),
        candidate_name=loc("name", "Text"),
        candidate_number=loc("number", "Text"),
        end=loc("end"),
        empty=loc("empty"),
    )
    driver, root = native(monkeypatch, action, [result])
    children = [Element("query", "Text", title="其他" if view == "wrong" else Q)]
    if view in {"twins", "partial", "wrong"}:
        children.extend(
            Element(
                "row",
                "ListItem",
                children=[
                    Element("name", "Text", title=Q),
                    Element("number", "Text", title=n),
                    Element("do_not_click", "Button"),
                ],
            )
            for n in ["100001", "200001"]
        )
    if view in {"twins", "empty"}:
        children.append(Element("end", "Pane"))
    if view == "empty":
        children.append(Element("empty", "Pane"))
    root.children.append(Element("results", "Pane", children=children))
    permit = AsyncMock(return_value=True)
    proof = await perform(assignment(action), driver, permit)
    assert proof.code == expected and len(proof.candidates) == total
    if view == "partial":
        assert proof.truncated
    if view == "twins":
        assert not proof.truncated and [c.name for c in proof.candidates] == [Q, Q]
    permit.assert_not_awaited()


@pytest.mark.parametrize(
    "action,start,final,out",
    [
        (CALL_INSPECT, "incoming", "incoming", "live_call"),
        (ANSWER, "incoming", "connected", "call_answered"),
        (DECLINE, "incoming", "declined", "call_declined"),
        (HANG, "connected", "ended", "call_ended"),
    ],
)
@pytest.mark.parametrize("fault", ["ok", "stale_id", "wrong_peer", "lost_record"])
async def test_exact_live_call_and_distinct_buttons(monkeypatch, action, start, final, out, fault):
    states = [start] if start == final else [start, final]
    screens = [
        dict(
            page="call_record",
            marker=loc(state),
            target=loc("peer", "Text"),
            native_record_id=loc("record", "Text"),
            call_state=state,
            call_media="voice",
            controls={"commit": loc(action, "Button")}
            if action != CALL_INSPECT and state == start
            else {},
        )
        for state in states
    ]
    driver, root = native(monkeypatch, action, screens)
    effects = []

    def page(state):
        return Element(
            state,
            "Pane",
            children=[
                Element("peer", "Text", title=TARGET if fault != "wrong_peer" else "49999"),
                Element(
                    "record", "Text", title="session_2" if fault == "stale_id" else "session_1"
                ),
                Element(action, "Button", on_invoke=click),
            ],
        )

    def click():
        effects.append(action)
        root.children.pop()
        if fault != "lost_record":
            root.children.append(page(final))

    root.children.append(page(start))
    assert action in driver.capabilities().capabilities
    permit = AsyncMock(return_value=True)
    clock = input_deadline.set(monotonic() + 5)
    try:
        proof = await perform(assignment(action), driver, permit)
    finally:
        input_deadline.reset(clock)
    expected = (
        "scope_changed"
        if fault == "wrong_peer" or fault == "stale_id" and action != CALL_INSPECT
        else "unresolved"
        if fault == "lost_record" and action != CALL_INSPECT
        else out
    )
    assert proof.code == expected
    assert len(effects) == int(action != CALL_INSPECT and fault in {"ok", "lost_record"})
    if fault == "ok" and effects:
        assert decode(assignment(action), proof, crossed=True)["status"] == "succeeded"
    if effects:
        assert action not in driver.capabilities().capabilities


def test_android_native_input_never_simulates_enter():
    session = object.__new__(NativeSession)
    session._call = Mock()
    for value in ("hello" + chr(92) + "n", "hi" + chr(92) + "r", "first\nsecond"):
        with pytest.raises(ValueError):
            session.fill("form", value)
    session._call.assert_not_called()


def test_android_search_checks_only_native_resource_ids_within_candidate_page():
    from connectors.desktop.qq_android import EL, PACKAGE
    from connectors.desktop.qq_android import Element as AndroidElement

    from tests.unit.test_qq_client_capability_android import label

    n = object.__new__(NativeSession)
    requests = []

    def call(method, path, body=None):
        requests.append((method, path, body))
        if method == "POST":
            assert path == "/element/results_01/elements" and body == {
                "using": "id",
                "value": PACKAGE + ":id/row",
            }
            return [{EL: "e" + str(i)} for i in range(9)]
        assert path.startswith("/element/e") and "/attribute/" in path
        return {
            "package": PACKAGE,
            "resource-id": PACKAGE + ":id/row",
            "class": "android.widget.FrameLayout",
            "displayed": "true",
        }[path.split("/")[-1]]

    n._call = call
    ids, partial = n.find_many(
        AndroidElement.model_validate(label("row", "FrameLayout")), "results_01"
    )
    assert partial and ids == ["e" + str(i) for i in range(6)]
    assert len(requests) == 1 + 4 * 6


@pytest.mark.parametrize("action", [CONTACT_NAMES, ANSWER, DECLINE, HANG])
async def test_android_profile_foreground_and_native_readback_for_extended_actions(action):
    """Exercise AndroidQQ, reviewed XML resource-id lookups and native click HTTP together."""
    import json

    import httpx
    from connectors.desktop.qq_android import (
        EL,
        PACKAGE,
        AndroidProfile,
        AndroidQQ,
        BuildPin,
        NativeSession,
    )

    from tests.unit.test_qq_client_capability_android import Synthetic, label, profile

    dev = Synthetic()
    data = profile().model_dump()
    data["availability"] = {action: label("qqroot", "FrameLayout")}
    searching = action in SEARCH
    before = "connected" if action == HANG else "incoming"
    after = {ANSWER: "connected", DECLINE: "declined", HANG: "ended"}.get(action)
    if searching:
        pages = [
            dict(
                page="results",
                marker=label("results", "FrameLayout"),
                target=label("query"),
                candidate_row=label("row", "FrameLayout"),
                candidate_name=label("name"),
                candidate_number=label("number"),
                end=label("end"),
            )
        ]
    else:
        pages = [
            dict(
                page="call_record",
                marker=label(state, "FrameLayout"),
                target=label("peer"),
                record=label("session"),
                call_state=state,
                call_media="voice",
                controls={"commit": label("button", "Button")} if state == before else {},
            )
            for state in (before, after)
        ]
    data["screens"] = {action: pages}
    p = AndroidProfile.model_validate(data)
    pin = BuildPin(p)
    pin._exec = dev.metadata
    dev.page = "results" if searching else before
    nodes = {
        "button": ("button", "Button", ""),
        "peer": ("peer", "TextView", TARGET),
        "session": ("session", "TextView", "session_1"),
        "query": ("query", "TextView", Q),
        "end": ("end", "TextView", ""),
    }
    for i in (0, 1):
        nodes["row" + str(i)] = ("row", "FrameLayout", "")
        nodes["name" + str(i)] = ("name", "TextView", Q)
        nodes["number" + str(i)] = ("number", "TextView", "635120" + str(i))
    nodes.update(
        {
            m: (m, "FrameLayout", "")
            for m in ["results", "incoming", "connected", "declined", "ended"]
        }
    )

    def resp(v):
        return httpx.Response(200, json={"value": v})

    def backend(req):
        path = req.url.path.removeprefix("/session/session_1")
        if path.endswith("/elements"):
            parent = None if path == "/elements" else path.split("/")[2]
            ident = json.loads(req.content)["value"].split("/")[-1]
            if parent == dev.page:
                permitted = (
                    {"row", "query", "end"}
                    if searching
                    else {"peer", "session"} | ({"button"} if dev.page == before else set())
                )
                ids = (
                    (["row0", "row1"] if ident == "row" else [ident]) if ident in permitted else []
                )
                return resp([{EL: i} for i in ids])
            if parent in ("row0", "row1"):
                return resp([{EL: ident + parent[-1]}] if ident in ("name", "number") else [])
        if "/attribute/" in path:
            _, _, ident, _, attr = path.split("/")
            if ident in nodes:
                res_id, widget, value = nodes[ident]
                vals = {
                    "package": PACKAGE,
                    "class": "android.widget." + widget,
                    "resource-id": PACKAGE + ":id/" + res_id,
                    "enabled": "true",
                    "password": "false",
                    "clickable": str(ident == "button").lower(),
                    "checkable": "false",
                    "displayed": "true",
                    "text": value,
                }
                return resp(vals[attr])
        if path == "/element/button/click":
            assert not searching and dev.page == before
            dev.page = after
            dev.clicks += 1
            return resp(None)
        return dev.serve(req)

    with httpx.Client(
        base_url="http://127.0.0.1:4723", transport=httpx.MockTransport(backend)
    ) as http:
        driver = AndroidQQ(p, NativeSession(http, "session_1"), pin)
        assert driver.capabilities().capabilities == [action]
        clock = input_deadline.set(monotonic() + 5)
        try:
            proof = await perform(assignment(action), driver, AsyncMock(return_value=True))
        finally:
            input_deadline.reset(clock)
        if searching:
            assert (
                proof.code == "matching_names"
                and len(proof.candidates) == 2
                and not proof.truncated
                and not dev.clicks
            )
        else:
            assert (
                dev.clicks == 1
                and decode(assignment(action), proof, crossed=True)["status"] == "succeeded"
                and not driver.capabilities().capabilities
            )
