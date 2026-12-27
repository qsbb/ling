"""Operator-approved QQ app entry, using the actual two device adapters on synthetic UIs."""

from time import monotonic

import pytest
from connectors.desktop.qq_android import AndroidProfile, AndroidQQ
from connectors.desktop.qq_windows import Profile
from connectors.sdk.qq_contract import (
    APPLY,
    CONTACT_NAMES,
    OPEN_MINIAPP,
    OpenMiniApp,
    decode,
    target_granted,
)
from connectors.sdk.qq_host import Frame, input_deadline, perform
from pydantic import ValidationError

from tests.unit.test_qq_client_capability_android import profile, synthetic_host
from tests.unit.test_qq_client_capability_receipts import ACCOUNT, RecordedSurface, task
from tests.unit.test_qq_client_capability_uia import synthetic

APP = "示例记事本"


def opening():
    return task().model_copy(
        update={"target": APP, "args": {"miniapp_name": APP}, "capability_id": OPEN_MINIAPP}
    )


def miniapp_profile(original):
    payload = original.model_dump()
    payload["availability"] = {OPEN_MINIAPP: payload["availability"][APPLY]}
    before, after = payload["screens"][APPLY]
    before["target_prefix"] = after["target_prefix"] = ""
    after["code"] = "miniapp_opened"
    after.pop("record", None)
    after.pop("native_record_id", None)
    payload["screens"] = {OPEN_MINIAPP: [before, after]}
    return payload


async def operate(driver, *, allow=True):
    calls = []

    async def permit(cross):
        calls.append(cross)
        return allow

    t = opening()
    token = input_deadline.set(monotonic() + 6)
    try:
        p = await perform(t, driver, permit)
    finally:
        input_deadline.reset(token)
    return decode(t, p, crossed=bool(allow and True in calls)), calls


def test_grants_and_profiles_cannot_use_a_contact_search_or_unsafe_launcher():
    assert not target_granted({"targets": [APP], "search_names": [APP]}, OPEN_MINIAPP, APP)
    assert not target_granted({"miniapp_names": [APP]}, CONTACT_NAMES, APP)
    for invalid in (
        " " + APP,
        APP + "/path",
        "https://example.test",
        "mqqapi://example",
        "a\n",
        " ",
    ):
        with pytest.raises(ValidationError):
            OpenMiniApp(miniapp_name=invalid)
    for change in (
        "no_receipt",
        "same_marker",
        "wrong_evidence",
        "premature",
        "redirect",
        "same_control",
    ):
        p = miniapp_profile(profile())
        screens = p["screens"][OPEN_MINIAPP]
        before, after = screens
        if change == "no_receipt":
            screens.pop()
        if change == "same_marker":
            after["marker"] = before["marker"]
        if change == "wrong_evidence":
            after["code"] = "group_pending"
        if change == "premature":
            before["page"] = "result"
        if change == "redirect":
            before["controls"]["open_exact"] = before["controls"]["commit"]
        if change == "same_control":
            before["target"] = before["controls"]["commit"]
        with pytest.raises(ValidationError):
            AndroidProfile.model_validate(p)


@pytest.mark.parametrize(
    "bad",
    [
        "other_name",
        "personal",
        "wrong_user",
        "no_permission",
        "after_change",
        "already_open",
        "query_changed",
    ],
)
async def test_miniapp_only_reports_a_proven_new_page_once(bad):
    ready = Frame("ready", ACCOUNT, APP)
    opened = Frame("evidence", ACCOUNT, APP, "miniapp_opened")
    frames = {
        "other_name": [Frame("ready", ACCOUNT, APP + "助手")],
        "personal": [Frame("human")],
        "wrong_user": [Frame("ready", "22334", APP)],
        "no_permission": [ready],
        "after_change": [ready, Frame("evidence", ACCOUNT, APP + "助手", "miniapp_opened")],
        "already_open": [opened],
        "query_changed": [Frame("query_ready", ACCOUNT, APP + "助手")],
    }[bad]
    driver = RecordedSurface(frames)
    r, calls = await operate(driver, allow=bad != "no_permission")
    assert r["status"] == {
        "already_open": "observed",
        "after_change": "unknown",
        "personal": "waiting_human",
    }.get(bad, "denied")
    assert driver.commands == (["commit"] if bad == "after_change" else [])
    assert calls == ([True] if bad in {"no_permission", "after_change"} else [])


async def test_miniapp_navigation_rechecks_query_entry_and_active_app():
    driver = RecordedSurface(
        [
            Frame("home", ACCOUNT),
            Frame("search", ACCOUNT),
            Frame("query_ready", ACCOUNT, APP),
            Frame("ready", ACCOUNT, APP),
            Frame("evidence", ACCOUNT, APP, "miniapp_opened"),
        ]
    )
    r, calls = await operate(driver)
    assert calls == [False, False, False, True] and r["status"] == "succeeded"
    assert driver.commands == ["open_lookup", "enter_target", "search_exact", "commit"]


@pytest.mark.parametrize("duplicate", [False, True])
async def test_windows_foreground_uses_exact_app_entry_and_independent_readback(
    monkeypatch, duplicate
):
    driver, root, card, changes = synthetic(monkeypatch)
    driver.profile = Profile.model_validate(miniapp_profile(driver.profile))
    card.children[0].element_info.name = APP
    if duplicate:
        root.children.append(card)
    r, _ = await operate(driver)
    assert r["status"] == ("unsupported" if duplicate else "succeeded")
    assert len(changes) == (0 if duplicate else 1)


@pytest.mark.parametrize("fault", ["normal", "another", "timeout"])
async def test_android_current_qq_only_no_replay_after_uncertain_open(fault):
    with synthetic_host() as (dev, original):
        p = AndroidProfile.model_validate(miniapp_profile(original.p))
        driver = AndroidQQ(p, original.n, original.pin)
        dev.group = APP if fault != "another" else "另一个应用"
        dev.timed_out = fault == "timeout"
        assert driver.capabilities().capabilities == [OPEN_MINIAPP]
        r, _ = await operate(driver)
        assert (
            r["status"] == {"normal": "succeeded", "another": "denied", "timeout": "unknown"}[fault]
        )
        assert dev.clicks == (0 if fault == "another" else 1)


@pytest.mark.parametrize("platform", ["windows", "android"])
def test_exported_device_schema_documents_a_valid_miniapp_entry(platform, monkeypatch, capsys):
    import json
    import sys

    from connectors.desktop import qq_android, qq_windows
    from jsonschema import Draft202012Validator

    if platform == "windows":
        cli, model = qq_windows, Profile
        source = synthetic(monkeypatch)[0].profile
    else:
        cli, model = qq_android, AndroidProfile
        source = profile()
    monkeypatch.setattr(sys, "argv", ["qq", "--profile-schema"])
    cli.main()
    spec = json.loads(capsys.readouterr().out)
    Draft202012Validator.check_schema(spec)
    payload = source.model_dump(mode="json")
    for field in ["availability", "screens"]:
        prop = spec["properties"][field]
        assert OPEN_MINIAPP in prop["propertyNames"]["enum"] and "示例" in prop["description"]
        payload[field] = prop["examples"][0]
    Draft202012Validator(spec).validate(payload)
    validated = model.model_validate(payload)
    before, after = validated.screens[OPEN_MINIAPP]
    assert before.page == "ready" and before.target and before.controls.keys() == {"commit"}
    assert after.page == "evidence" and after.target and not after.controls
    assert after.code == "miniapp_opened" and after.marker != before.marker
