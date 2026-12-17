"""An invalid excerpt stops disclosure without locking the owner out of management."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import KnowledgeItem, Window, WorkEvent, WorkRow, utcnow
from tests.integration.test_tools_turn_wiring import _add_knowledge
from tests.integration.test_work import Model, advance, command, get, post
from tests.integration.test_work_branches import decide


async def prepare(e):
    key = await _add_knowledge("蓝站牌")
    win = (await e.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(e, dict(objective="游记", window_id=win)))["id"]
    await decide(e, "search", text="orchidcatalog")
    view = await decide(e, "write", text="蓝站牌原稿", note="蓝站牌便笺")
    assert "蓝站牌" in str(view["上一步观察"])
    await decide(e, "ask", text="蓝站牌要画吗？")
    before = await get(e, wid)
    assert before["state"] == "input" and "蓝站牌" in before["question"]
    return wid, win, key, before


async def correct(key):
    async with session_scope() as db:
        (await db.get(KnowledgeItem, key)).claim = "红站牌"


@pytest.mark.parametrize("action", ["cancel", "forget", "refresh", "archived"])
async def test_manage_changed_sources_without_disclosing_stale_material(logged_in, action):
    e = logged_in
    wid, win, key, old = await prepare(e)
    await correct(key)
    if action == "archived":
        async with session_scope() as db:
            (await db.get(Window, win)).archived = True
        await get(e, wid, code=404)
        await post(
            e,
            dict(action="refresh", expected=old["version"]),
            path=f"/{wid}/commands",
            key="renew",
            code=404,
        )
        assert (await e.client.get("/v1/work")).json() == []
        return
    items = (await e.client.get("/v1/work")).json()
    assert [i["id"] for i in items] == [wid]
    summary = await get(e, wid)
    assert summary["sources_changed"] and not summary["latest"] and not summary["question_id"]
    assert "蓝站牌" not in str((items, summary, await get(e, wid, "/events")))
    await get(e, wid, f"/artifacts/{old['latest']}", 404)
    await post(
        e,
        dict(action="answer", target=old["question_id"], text="好", expected=old["version"]),
        path=f"/{wid}/commands",
        key="stale-answer",
        code=409,
    )
    result = await command(e, wid, action)
    assert "蓝站牌" not in str(result)
    if action == "refresh":
        assert result["revision"] > old["revision"] and result["state"] == "ready"
        view = await decide(e, "search", text="orchidcatalog")
        assert "蓝站牌" not in str(view)
        assert "红站牌" in str(await decide(e, "ask", text="还需要配图吗？"))
    else:
        assert not await advance(e.settings, Model())
        async with session_scope() as db:
            w = await db.get(WorkRow, wid)
            assert w.state == ("cancelled" if action == "cancel" else "forgotten")
            has_events = await db.scalar(select(WorkEvent).where(WorkEvent.work_id == wid))
            assert bool(has_events) == (action == "cancel")


@pytest.mark.parametrize("state", ["input", "paused", "unchanged"])
async def test_waiting_reconsiders_after_correction_without_new_input(logged_in, state):
    e = logged_in
    wid, _, key, old = await prepare(e)
    if state == "paused":
        await command(e, wid, "pause")
    if state != "unchanged":
        await correct(key)
    m = Model(dict(action="search", text="orchidcatalog"), dict(action="write", text="新稿"))
    future = utcnow() + timedelta(days=1)

    def clock():
        return future

    if state == "input":
        assert await advance(e.settings, m, clock=clock)
        assert await advance(e.settings, m, clock=clock)
        assert "蓝站牌" not in str(m.inputs)
        assert "红站牌" in str(m.inputs[-1]["上一步观察"])
        assert (await get(e, wid))["revision"] > old["revision"]
    else:
        assert not await advance(e.settings, m, clock=clock)
        assert not m.inputs
        if state == "paused":
            r = await command(e, wid, "refresh")
            assert r["state"] == "paused"
            assert not await advance(e.settings, m, clock=clock)
        else:
            assert (await command(e, wid, "answer", text="加图", target=old["question_id"]))[
                "state"
            ] == "ready"


@pytest.mark.parametrize("status", ["completed", "unknown", "queued"])
async def test_corrected_material_does_not_reopen_finished_or_unconfirmed_work(logged_in, status):
    from ling.kernel.work import delivery

    e = logged_in
    key = await _add_knowledge("蓝站牌")
    win = (await e.client.post("/v1/sessions", json={"title": "原会话"})).json()["session_id"]
    wid = (await post(e, dict(objective="游记", window_id=win, delivery="deliver")))["id"]
    await decide(e, "search", text="orchidcatalog")
    await decide(e, "write", text="蓝站牌终稿")
    await decide(e, "submit", ref=(await get(e, wid))["latest"], note="确认")
    if status == "completed":
        assert await delivery.dispatch(e.settings)
    if status == "unknown":
        async with session_scope() as db:
            w = await db.get(WorkRow, wid)
            w.state = "receipt"
            w.delivery = {**w.delivery, "state": "unknown"}
    await correct(key)
    m = Model(dict(action="write", text="错误重启"))
    assert not await advance(e.settings, m)
    state = await get(e, wid)
    assert state["sources_changed"] and not state["latest"]
    if status == "queued":
        updated = await command(e, wid, "refresh")
        assert updated["delivery"]["state"] == "permission"
        assert not await delivery.dispatch(e.settings)
    else:
        await post(
            e,
            dict(action="refresh", expected=state["version"]),
            path=f"/{wid}/commands",
            key="refresh",
            code=409,
        )
        assert not await advance(e.settings, m)
        assert not m.inputs
        assert (await get(e, wid))["delivery"]["state"] == (
            "delivered" if status == "completed" else "unknown"
        )
