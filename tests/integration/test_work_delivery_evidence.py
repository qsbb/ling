"""Only explicit, still valid evidence lets a finished draft leave its private window."""

import json

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent, WorkRow, utcnow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_approval_access import alter
from tests.integration.test_work_branches import decide
from tests.integration.test_work_chat_terms import call, spec, turn
from tests.integration.test_work_terms import create, messages, submit


@pytest.mark.parametrize("authorization", ["order", "later"])
@pytest.mark.parametrize(
    "change", ["ok", "logout", "off", "back", "member", "reset", "lost", "mode", "terms", "copy"]
)
async def test_actual_delivery_requires_witness_and_active_authority(
    logged_in, authorization, change
):
    e = logged_in
    win, wid = await create(e, "deliver" if authorization == "order" else "none")
    if authorization == "later":
        await command(e, wid, "allow_delivery", text="deliver")
    await decide(e, "write", text="实稿和站名")
    await submit(e, wid)
    queued = await get(e, wid)
    assert queued["state"] == "delivering" and queued["delivery"]["state"] == "queued"
    assert not await messages(win)
    if change in {"lost", "mode", "terms", "copy"}:
        if change == "copy":
            other = (
                await post(
                    e, dict(objective="随笔", window_id=win, delivery="deliver"), key="other"
                )
            )["id"]
            if authorization == "later":
                await command(e, other, "cancel_notice")
                await command(e, other, "allow_delivery", text="deliver")
        async with session_scope() as db:
            w = await db.get_one(WorkRow, wid)
            kind = "created" if authorization == "order" else "allow_delivery"
            ev = (
                await db.scalars(
                    select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == kind)
                )
            ).one()
            if change == "lost":
                await db.delete(ev)
            elif change == "mode":
                w.delivery = {**w.delivery, "mode": "notify"}
            elif change == "terms":
                w.requirements = "换过要求"
            elif change == "copy":
                other_ev = (
                    await db.scalars(
                        select(WorkEvent).where(WorkEvent.work_id == other, WorkEvent.kind == kind)
                    )
                ).one()
                ev.data = other_ev.data
    else:
        await alter(e, change)
    allowed = change in {"ok", "logout"}
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == (["实稿和站名"] if allowed else [])
    assert not await delivery.dispatch(e.settings)
    async with session_scope() as db:
        row = await db.get_one(WorkRow, wid)
        attempt = await db.get_one(WorkAttempt, queued["delivery"]["attempt"])
        assert row.delivery["state"] == attempt.state == ("delivered" if allowed else "blocked")
        assert row.state == ("completed" if allowed else "receipt")
    if change in {"back", "lost", "copy"}:
        await command(e, wid, "allow_delivery", text="deliver")
        assert await delivery.dispatch(e.settings) and not await delivery.dispatch(e.settings)
        assert await messages(win) == ["实稿和站名"]


@pytest.mark.parametrize("new_terms", ["same", "different", "pause", "normal"])
@pytest.mark.parametrize("series", [True, False])
async def test_revision_keeps_promises_but_cannot_reuse_a_grant(logged_in, new_terms, series):
    e = logged_in
    opts = dict(interval_days=1, due=utcnow().isoformat()) if series else {}
    target = await e.client.post("/v1/sessions", json={"title": "同字新稿"})
    win = target.json()["session_id"]
    wid = (
        await post(
            e,
            dict(
                objective="写信", requirements="写蓝路牌", window_id=win, delivery="deliver", **opts
            ),
        )
    )["id"]
    await decide(e, "write", text="旧的蓝路牌")
    if new_terms == "pause":
        await command(e, wid, "pause")
        await command(e, wid, "resume")
    revised = new_terms in {"same", "different"}
    if revised:
        await command(e, wid, "revise", text="写蓝路牌" if new_terms == "same" else "换成新的")
        await decide(e, "write", text="新的蓝路牌")
    view = await get(e, wid)
    assert view["delivery"]["mode"] == "deliver"
    assert view["delivery"]["state"] == ("permission" if revised else "pending")
    assert view["series_authorized"] == (series and not revised)
    await submit(e, wid)
    if revised:
        assert not await delivery.dispatch(e.settings)
        assert (await get(e, wid))["state"] == "permission"
        await command(e, wid, "allow_delivery", text="deliver")
    assert await delivery.dispatch(e.settings)
    assert not await delivery.dispatch(e.settings)
    assert await messages(win) == ["新的蓝路牌" if revised else "旧的蓝路牌"]
    after = await get(e, wid)
    if series:
        assert after["delivery"]["state"] == ("permission" if revised else "pending")
    else:
        assert after["state"] == "completed"


@pytest.mark.parametrize("mode", ["notify", "deliver"])
@pytest.mark.parametrize("when", ["ready", "queued", "unknown", "after_delivery", "all"])
async def test_series_revocation_distinguishes_future_permits_and_existing_results(
    logged_in, mode, when
):
    e = logged_in
    win, wid = await create(e, mode, interval_days=1, due=utcnow().isoformat())
    start = await get(e, wid)
    assert start["series_authorized"]
    if when != "ready":
        await decide(e, "write", text="第一期")
        await submit(e, wid)
    if when == "unknown":
        async with session_scope() as db:
            row = await db.get_one(WorkRow, wid)
            attempt = await db.get_one(WorkAttempt, row.delivery["attempt"])
            attempt.state = "active"
            row.delivery = {**row.delivery, "state": "sending"}
        assert await delivery.dispatch(e.settings)
        assert (await get(e, wid))["delivery"]["state"] == "unknown"
    if when == "after_delivery":
        assert await delivery.dispatch(e.settings)
        assert (await get(e, wid))["revision"] == 2
    # A second tab may hold an earlier version. A stop is effective immediately.
    for _ in range(2):
        after = await post(
            e,
            dict(action="revoke_delivery", expected=start["version"]),
            path=f"/{wid}/commands",
            key="revoke",
        )
    assert not after["series_authorized"] and after["delivery"]["mode"] == mode
    assert after["delivery"]["state"] == ("unknown" if when == "unknown" else "permission")
    assert not await delivery.dispatch(e.settings)
    if when == "after_delivery":
        assert await messages(win) == (["第一期"] if mode == "deliver" else ["已完成「随笔」"])
        assert after["revision"] == 2 and after["last_cycle"]
        assert (await get(e, wid, f"/artifacts/{after['last_cycle']}"))["body"] == "第一期"
        return
    assert not await messages(win)
    if when == "unknown":
        await post(
            e,
            dict(action="allow_delivery", expected=after["version"], text=mode),
            path=f"/{wid}/commands",
            key="again",
            code=409,
        )
        assert not await delivery.dispatch(e.settings)
        return
    if when == "ready":
        await decide(e, "write", text="第一期")
        await submit(e, wid)
    assert not await delivery.dispatch(e.settings)
    active = await get(e, wid)
    assert (
        active["latest"]
        and (await get(e, wid, f"/artifacts/{active['latest']}"))["body"] == "第一期"
    )
    await command(e, wid, "allow_delivery", text=mode, series=when == "all")
    assert await delivery.dispatch(e.settings)
    result = await get(e, wid)
    assert result["revision"] == 2 and result["last_cycle"] == active["latest"]
    assert result["series_authorized"] == (when == "all")
    assert result["delivery"]["state"] == ("pending" if when == "all" else "permission")
    assert await messages(win) == (["第一期"] if mode == "deliver" else ["已完成「随笔」"])


@pytest.mark.parametrize("mode", ["notify", "deliver"])
async def test_state_alone_is_not_a_user_decision(logged_in, mode):
    e = logged_in
    win, wid = await create(e, "none")
    async with session_scope() as db:
        w = await db.get_one(WorkRow, wid)
        w.delivery = {"mode": mode, "state": "pending"}
    await decide(e, "write", text="单有状态")
    await submit(e, wid)
    await delivery.dispatch(e.settings)
    assert not await messages(win)
    assert (await get(e, wid))["delivery"]["state"] in {"blocked", "permission"}
    await command(e, wid, "allow_delivery", text=mode)
    assert await delivery.dispatch(e.settings)
    assert len(await messages(win)) == 1 and not await delivery.dispatch(e.settings)


@pytest.mark.parametrize(
    "kind", ["single", "series", "withdraw", "turned_off", "change_during_decision"]
)
async def test_authorization_reaches_the_actual_next_decision_without_account_fields(
    logged_in, endpoint, kind
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    opts = dict(interval_days=1, due=utcnow().isoformat()) if kind == "series" else {}
    win, wid = await create(e, "deliver", **opts)
    if kind == "turned_off":
        await alter(e, "back")
    (reply,) = await turn(
        e,
        endpoint,
        win,
        "随笔后来怎么样了？",
        call(0, "revoke_delivery" if kind == "withdraw" else "status", id=wid),
    )
    message = json.loads(reply["data"])
    facts = {"revision": 1, "scope": "series" if kind == "series" else "once"}
    if kind in {"withdraw", "turned_off"}:
        facts = None
    assert message["delivery_permission"] == facts
    assert "revoke_delivery" in spec(endpoint)["parameters"]["properties"]["action"]["enum"]
    assert "delivery_basis" not in str(endpoint.requests)
    assert "authority" not in reply["data"]
    if kind == "withdraw":
        assert message["delivery"] == "permission"

    async def writing():
        if kind == "change_during_decision":
            await alter(e, "back")
        return dict(action="write", text="写过灯塔")

    m = Model(writing)
    assert await advance(e.settings, m)
    actual = m.inputs[0]
    assert actual["发送许可"] == facts and actual["交付"]["mode"] == "deliver"
    assert "delivery_basis" not in str(actual) and "authority" not in str(actual)
    item = await get(e, wid)
    grant = item["delivery_authorization"]
    if kind == "change_during_decision":
        assert not item["latest"] and item["state"] == "ready" and not grant
        view = await decide(e, "write", text="重新判断后只保存")
        assert view["发送许可"] is None
    elif facts:
        assert grant["revision"] == 1 and grant["series"] == (kind == "series")
        assert set(grant) == {"series", "revision", "at", "event", "mode"}
        assert item["latest"]
    else:
        assert not grant and item["latest"]
    assert not await delivery.dispatch(e.settings)
