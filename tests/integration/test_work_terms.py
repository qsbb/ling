"""The work, its delivery terms, permission, and the next cycle have separate lifetimes."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.work.restore import quarantine
from ling.infra.db import session_scope
from ling.infra.models import Message, WorkAttempt, WorkRow, utcnow
from ling.kernel.work import delivery
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_branches import decide


async def create(e, mode, **options):
    win = (await e.client.post("/v1/sessions", json={"title": "随笔"})).json()["session_id"]
    wid = (await post(e, dict(objective="随笔", window_id=win, delivery=mode, **options)))["id"]
    return win, wid


async def messages(win):
    async with session_scope() as db:
        return list(
            await db.scalars(
                select(Message.text).where(Message.window_id == win, Message.role == "actor")
            )
        )


async def submit(e, wid):
    await decide(e, "submit", ref=(await get(e, wid))["latest"], note="已核对")


@pytest.mark.parametrize("when", ["normal", "before", "written", "queued", "series", "stop"])
async def test_cancel_a_notice_and_stop_a_series_are_distinct(logged_in, when):
    e = logged_in
    now = utcnow()
    win, wid = await create(e, "notify", due=now.isoformat(), interval_days=1)
    if when == "before":
        await command(e, wid, "cancel_notice")
    await decide(e, "write", text="第一期")
    if when == "written":
        await command(e, wid, "cancel_notice")
    await submit(e, wid)
    if when == "queued":
        await command(e, wid, "cancel_notice")
    elif when == "series":
        await command(e, wid, "change_delivery", delivery="none")
    elif when == "stop":
        await command(e, wid, "cancel")
    first = await get(e, wid)
    assert await delivery.dispatch(e.settings) == (when == "normal")
    assert len(await messages(win)) == int(when == "normal")
    assert not await advance(e.settings, Model())
    tomorrow = now + timedelta(days=1, minutes=1)

    def clock():
        return tomorrow

    m = Model(dict(action="write", text="第二期"))
    if when == "stop":
        assert first["state"] == "cancelled"
        assert not await advance(e.settings, m, clock=clock)
        return
    assert await advance(e.settings, m, clock=clock)
    item = await get(e, wid)
    assert item["revision"] == 2 and item["last_cycle"]
    assert (await get(e, wid, f"/artifacts/{item['last_cycle']}"))["body"] == "第一期"
    assert await advance(
        e.settings, Model(dict(action="submit", ref=item["latest"], note="确认第二期")), clock=clock
    )
    assert await delivery.dispatch(e.settings, clock=clock) == (when != "series")
    assert not await delivery.dispatch(e.settings, clock=clock)
    assert len(await messages(win)) == int(when == "normal") + int(when != "series")
    assert (await get(e, wid))["revision"] == 3


@pytest.mark.parametrize("when", ["before", "queued"])
@pytest.mark.parametrize("mode", ["none", "notify"])
async def test_only_owner_can_change_terms_and_renew_permission(logged_in, when, mode):
    e = logged_in
    win, wid = await create(e, "deliver")
    await decide(e, "write", text="不外发的作品")
    if when == "queued":
        await submit(e, wid)
    await command(e, wid, "cancel_notice")
    old = await get(e, wid)
    assert old["state"] == "negotiation"
    await post(
        e,
        dict(action="allow_delivery", text="notify", expected=old["version"]),
        key="wrong_mode",
        path=f"/{wid}/commands",
        code=409,
    )
    amended = await command(e, wid, "change_delivery", delivery=mode)
    assert amended["delivery"]["mode"] == mode
    if when == "before":
        await submit(e, wid)
    assert (await get(e, wid))["state"] == "completed"
    assert not await delivery.dispatch(e.settings)
    assert not await messages(win)
    if mode == "notify":
        assert amended["delivery"]["state"] == "permission"
        await command(e, wid, "allow_delivery", text="notify")
        assert await delivery.dispatch(e.settings)
        assert await messages(win) == ["已完成「随笔」"]
    events = await get(e, wid, "/events")
    changes = [x for x in events if x["kind"] == "change_delivery"]
    assert len(changes) == 1 and changes[0]["terms"] == {"from": "deliver", "to": mode}


async def test_revision_alone_cannot_change_obligation_or_settle_unknown(logged_in):
    e = logged_in
    win, wid = await create(e, "deliver")
    await command(e, wid, "cancel_notice")
    await command(e, wid, "revise", text="暂存，稍后确认")
    await decide(e, "write", text="作品")
    await submit(e, wid)
    assert (await get(e, wid))["state"] != "completed"
    assert not await messages(win)
    await command(e, wid, "allow_delivery", text="deliver")
    await submit(e, wid)
    async with session_scope() as db:
        row = await db.get(WorkRow, wid)
        a = await db.get(WorkAttempt, row.delivery["attempt"])
        a.state = "active"
        row.delivery = {**row.delivery, "state": "sending"}
    assert await delivery.dispatch(e.settings)
    old = await get(e, wid)
    assert old["delivery"]["state"] == "unknown"
    await post(
        e,
        dict(action="change_delivery", delivery="none", expected=old["version"]),
        key="no",
        path=f"/{wid}/commands",
        code=409,
    )
    assert (await get(e, wid))["state"] == "receipt"


async def test_restored_series_cannot_regain_permission_by_skipping_a_cycle(logged_in):
    e = logged_in
    now = utcnow()
    win, wid = await create(e, "notify", due=now.isoformat(), interval_days=1, missed="skip")
    async with session_scope() as db:
        await quarantine(db, {})
    await command(e, wid, "resume")
    assert not await advance(e.settings, Model(), clock=lambda: now + timedelta(days=2))
    after = await get(e, wid)
    assert after["delivery"]["state"] == "permission" and after["revision"] == 2
    assert not await messages(win)


@pytest.mark.parametrize("series", [False, True])
async def test_fresh_permission_scope_is_respected_next_cycle(logged_in, series):
    e = logged_in
    now = utcnow()
    win, wid = await create(e, "deliver", due=now.isoformat(), interval_days=1)
    await command(e, wid, "change_delivery", delivery="notify")
    await command(e, wid, "allow_delivery", text="notify", series=series)
    await decide(e, "write", text="第一期")
    await submit(e, wid)
    assert await delivery.dispatch(e.settings)
    item = await get(e, wid)
    assert item["delivery"]["state"] == ("pending" if series else "permission")
    assert item["series_authorized"] == series

    def clock():
        return now + timedelta(days=1, minutes=1)

    assert await advance(e.settings, Model(dict(action="write", text="第二期")), clock=clock)
    ref = (await get(e, wid))["latest"]
    assert await advance(
        e.settings, Model(dict(action="submit", ref=ref, note="核过")), clock=clock
    )
    assert await delivery.dispatch(e.settings, clock=clock) == series
    assert len(await messages(win)) == 1 + int(series)
