"""Private work through the actual turn, followed by independent worker decisions."""

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message, WorkRow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, get


@pytest.mark.parametrize("mode", ["deliver", "notify"])
async def test_promised_delivery_requires_grant_then_receipt(logged_in, endpoint, mode):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    endpoint.tool_name = "work_manage"
    endpoint.arguments = {"action": "start", "delivery": mode}
    await wiring._web_turn(e, text="请写完夜班电车，交稿或通知我")
    async with session_scope() as db:
        row = (await db.scalars(select(WorkRow))).one()
        wid = row.id
    assert await advance(e.settings, Model(dict(action="write", text="第一站夜空")))
    ref = (await get(e, wid))["latest"]
    assert await advance(e.settings, Model(dict(action="submit", ref=ref, note="核对题目")))
    before = await get(e, wid)
    assert before["state"] == ("permission" if mode == "deliver" else "completed")
    assert before["delivery"]["state"] == "permission"
    assert not await delivery.dispatch(e.settings)
    await command(e, wid, "allow_delivery", text=mode)
    queued = await get(e, wid)
    assert queued["state"] == ("delivering" if mode == "deliver" else "completed")
    assert await delivery.dispatch(e.settings)
    assert not await delivery.dispatch(e.settings)
    after = await get(e, wid)
    assert after["state"] == "completed" and after["delivery"]["state"] == "delivered"
    async with session_scope() as db:
        msg = await db.get(Message, after["delivery"]["message"])
        assert msg.window_id == row.window_id
        assert msg.text == (
            "第一站夜空" if mode == "deliver" else "已完成「" + row.objective + "」"
        )


async def test_refresh_persona_mid_decision(logged_in):
    from tests.integration.test_work import post

    e = logged_in

    async def activate(marker):
        item = await e.client.post(
            "/v1/personas", json={"display_name": marker, "system_prompt": marker}
        )
        pid = item.json()["persona_id"]
        assert (await e.client.post(f"/v1/personas/{pid}/activate")).is_success

    await activate("喜欢写远方的旧站")
    wid = (await post(e, dict(objective="短篇")))["id"]
    await advance(e.settings, Model(dict(action="write", text="昨天的草稿")))
    ref = (await get(e, wid))["latest"]

    async def switch():
        await activate("喜欢听车站的雨")
        return dict(action="write", text="过时的想法")

    m = Model(switch, dict(action="write", text="雨声"))
    assert await advance(e.settings, m)
    assert (await get(e, wid))["latest"] == ref
    assert await advance(e.settings, m)
    assert "喜欢写远方的旧站" in str(m.inputs[0]) and "喜欢写远方的旧站" not in str(m.inputs[1])
    assert "喜欢听车站的雨" in str(m.inputs[1]) and "昨天的草稿" in str(m.inputs[1])
    assert "过时的想法" not in str(m.inputs[1])
    assert (await get(e, wid))["latest"] != ref


async def test_user_interruption_and_scoped_stop(logged_in):
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
    from tests.integration.test_work import post

    e = logged_in
    win = (await e.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(e, dict(objective="等待我说完", window_id=win)))["id"]

    async def speak():
        await wiring._web_turn(e, text="打断一下，别的窗口私事")
        return dict(action="write", text="迟到的作品")

    registry = EmergencyStopRegistry(e.settings.data_dir / EMERGENCY_STOP_FILENAME)

    async def change():
        registry.activate(win)
        registry.clear(win)
        return dict(action="write", text="已过期的决定")

    m = Model(speak, change, dict(action="write", text="有效作品"))
    for _ in range(2):
        assert await advance(e.settings, m)
        assert (await get(e, wid))["latest"] is None
    assert await advance(e.settings, m)
    assert "别的窗口私事" not in str(m.inputs)
    assert (await get(e, wid))["latest"]


async def test_competing_initiatives_cannot_both_start(logged_in):
    import asyncio

    from ling.infra.models import IntentRow, utcnow
    from ling.kernel.independent_activity import consider
    from tests.integration.test_solitude import _start

    e = logged_in
    now = utcnow()
    first = await _start(e, now)
    waiting = asyncio.Event()
    finished = asyncio.Event()

    async def late():
        waiting.set()
        await finished.wait()
        return dict(action="act", goal="重复活动")

    task = asyncio.create_task(consider(e.settings, Model(late), now=now, **first))
    await asyncio.wait_for(waiting.wait(), 4)
    try:
        await consider(
            e.settings,
            Model(dict(action="work", goal="日记", direction="观察小城")),
            now=now,
            **first,
        )
    finally:
        finished.set()
        await task
    async with session_scope() as db:
        w = (await db.scalars(select(WorkRow))).one()
        assert w.objective == "日记" and w.source["goal"]
        assert not await db.scalar(select(IntentRow.id).where(IntentRow.goal == "重复活动"))
    repeat = Model(dict(action="act", goal="重放"))
    await consider(e.settings, repeat, now=now, **first)
    assert not repeat.inputs


async def test_forgotten_choice_invalidates_inflight_draft(logged_in):
    from tests.integration.test_work import post

    e = logged_in
    primary = (await post(e, dict(objective="写游记")))["id"]
    other = (await post(e, dict(objective="遗忘的旧站名"), key="other"))["id"]

    async def forget():
        (choice,) = model.inputs[-1]["其他可做的事"]
        assert choice["id"] == other
        await command(e, other, "forget")
        return dict(action="write", text=choice["objective"])

    model = Model(forget, dict(action="write", text="新的起点"))
    assert await advance(e.settings, model)
    assert (await get(e, primary))["latest"] is None
    assert await advance(e.settings, model)
    assert "遗忘的旧站名" not in str(model.inputs[-1])
    assert (await get(e, primary))["latest"]


@pytest.mark.parametrize("during", ["model", "handoff"])
async def test_forgotten_initiative_during_choice(logged_in, monkeypatch, during):
    from datetime import timedelta

    from ling.domains.work import service
    from ling.infra.models import utcnow
    from ling.kernel.independent_activity import consider
    from tests.integration.test_solitude import _start

    e = logged_in
    now = utcnow()
    await consider(
        e.settings, Model(dict(action="work", goal="旧站名")), now=now, **await _start(e, now)
    )
    (old,) = (await e.client.get("/v1/work")).json()

    async def forget():
        (entry,) = model.inputs[-1]["自己在做或做过的事"]
        assert entry["id"] == old["id"]
        if during == "model":
            await command(e, old["id"], "forget")
        return dict(action="work", goal=entry["objective"])

    later = now + timedelta(days=1)
    second = await _start(e, later)
    if during == "handoff":
        serialize = service.serialize

        async def handoff(db, key):
            await serialize(db, key)
            if key == "initiative:" + second["source_activity_id"]:
                monkeypatch.setattr(service, "serialize", serialize)
                await command(e, old["id"], "forget")

        monkeypatch.setattr(service, "serialize", handoff)

    model = Model(forget, dict(action="work", goal="新站名"))
    await consider(e.settings, model, now=later, **second)
    await get(e, old["id"], code=404)
    assert (await e.client.get("/v1/work")).json() == []
    await consider(e.settings, model, now=later, **second)
    assert "旧站名" not in str(model.inputs[-1])
    (new,) = (await e.client.get("/v1/work")).json()
    assert new["objective"] == "新站名"


@pytest.mark.parametrize("scope", ["same", "other", "global"])
async def test_released_stop_requires_new_dispatch_permit(logged_in, scope):
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
    from tests.integration.test_work import post

    e = logged_in
    win = (await e.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(e, dict(objective="交稿", window_id=win, delivery="deliver")))["id"]
    assert await advance(e.settings, Model(dict(action="write", text="原稿")))
    ref = (await get(e, wid))["latest"]
    assert await advance(e.settings, Model(dict(action="submit", ref=ref, note="核对过了")))
    registry = EmergencyStopRegistry(e.settings.data_dir / EMERGENCY_STOP_FILENAME)
    key = win if scope == "same" else scope
    registry.activate(key)
    registry.clear(key)
    assert await delivery.dispatch(e.settings)
    if scope != "other":
        item = await get(e, wid)
        assert item["state"] == "receipt" and item["delivery"]["state"] == "blocked"
        await command(e, wid, "allow_delivery", text="deliver")
        assert await delivery.dispatch(e.settings)
    assert (await get(e, wid))["delivery"]["state"] == "delivered"


@pytest.mark.parametrize("withdraw", [False, True])
async def test_delivery_rechecks_after_quiet_hours(logged_in, withdraw):
    from dataclasses import replace
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from ling.infra.models import utcnow
    from tests.integration.test_work import post

    e = logged_in
    cfg = replace(e.settings, user_timezone="Asia/Shanghai")
    win = (await e.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(e, dict(objective="交稿", window_id=win, delivery="deliver")))["id"]
    await advance(cfg, Model(dict(action="write", text="终点站")))
    ref = (await get(e, wid))["latest"]
    await advance(cfg, Model(dict(action="submit", ref=ref, note="核对终点站")))

    # The user enables quiet hours after the work has already entered the queue.
    draft = await e.client.put(
        "/v1/settings/draft",
        json={"dialogue": {"quiet_start_minute": 22 * 60, "quiet_end_minute": 7 * 60}},
    )
    published = await e.client.post(
        "/v1/settings/publish", json={"revision": draft.json()["revision"]}
    )
    assert published.is_success
    night = (utcnow().astimezone(ZoneInfo(cfg.user_timezone)) + timedelta(days=1)).replace(hour=2)
    assert await delivery.dispatch(cfg, clock=lambda: night)
    pending = await get(e, wid)
    assert pending["state"] == "delivering" and pending["delivery"]["state"] == "queued"
    statement = select(Message.id).where(Message.window_id == win, Message.role == "actor")
    async with session_scope() as db:
        assert not await db.scalar(statement)
    if withdraw:
        await command(e, wid, "cancel_notice")
    day = night.replace(hour=12)
    assert await delivery.dispatch(cfg, clock=lambda: day) is not withdraw
    assert not await delivery.dispatch(cfg, clock=lambda: day)
    item = await get(e, wid)
    async with session_scope() as db:
        actual = list(await db.scalars(statement))
    if withdraw:
        assert actual == [] and item["state"] == "negotiation"
        assert item["delivery"]["state"] == "cancelled"
    else:
        assert actual == [item["delivery"]["message"]]
        assert item["state"] == "completed" and item["delivery"]["state"] == "delivered"
