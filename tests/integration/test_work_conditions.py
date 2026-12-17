"""Wake on facts actually available to this role, without spending an idle model call."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.goals.service import GoalsService
from ling.domains.knowledge.service import KnowledgeService
from ling.infra.db import session_scope
from ling.infra.models import KnowledgeItem, WorkEvent, WorkRow, utcnow
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_preservation import fact


async def tick(e, now, *actions):
    m = Model(*actions)
    assert await advance(e.settings, m, clock=lambda: now) == bool(actions)
    assert len(m.inputs) == len(actions)
    return m.inputs[0] if actions else None


async def waiting(e, *, keyword="lilac", until=None, deadline=None):
    wid = (await post(e, dict(objective="查开花时间", deadline=deadline and deadline.isoformat())))[
        "id"
    ]
    await decide(e, "search", text=keyword)
    view = await decide(e, "wait", condition="knowledge_changed", until=until and until.isoformat())
    assert view["上一步观察"]["query"] == keyword
    item = await get(e, wid)
    assert item["state"] == "knowledge_changed"
    assert item["waiting"]["query"] == keyword
    assert bool(item["waiting"].get("until")) == bool(until)
    return wid, item


@pytest.mark.parametrize("mode", ["normal", "pause", "cancel", "disabled", "reschedule", "revise"])
async def test_wake_only_when_previously_visible_search_would_change(logged_in, mode):
    e = logged_in
    t = utcnow()
    wid, initial = await waiting(e)
    await fact("rose", "五月开放")
    async with session_scope() as db:
        await KnowledgeService(db).add(
            topic="lilac",
            claim="仅限私人取用",
            source_url=None,
            source_kind="user_statement",
            owner_subject_id=(await db.get(WorkRow, wid)).subject_id,
        )
    await tick(e, t + timedelta(minutes=3))
    state = await get(e, wid)
    assert state["version"] == initial["version"] and state["spent"] == initial["spent"]
    if mode in {"pause", "cancel"}:
        await command(e, wid, mode)
    elif mode == "disabled":
        await configure(e, enabled=False)
    elif mode == "reschedule":
        changed = await command(e, wid, mode, due=(t + timedelta(hours=1)).isoformat())
        assert not changed["waiting"]
    elif mode == "revise":
        changed = await command(e, wid, mode, text="改查玫瑰")
        assert not changed["waiting"]
    await fact("lilac", "四月初开花")
    if mode != "normal" and mode != "revise":
        await tick(e, t + timedelta(minutes=6))
        if mode == "pause":
            assert (await command(e, wid, "resume"))["state"] == "knowledge_changed"
        elif mode == "disabled":
            await configure(e, enabled=True)
        elif mode == "cancel":
            assert (await get(e, wid))["state"] == "cancelled"
            return
    t += timedelta(hours=2)
    view = await tick(e, t, dict(action="search", text="lilac"))
    if mode in {"reschedule", "revise"}:
        assert not any(x["kind"] == "knowledge_updated" for x in await get(e, wid, "/events"))
    else:
        assert view["上一步观察"] == {"knowledge_changed": True, "query": "lilac"}
        assert "四月初开花" not in str(view)
    actual = await tick(e, t + timedelta(seconds=1), dict(action="ask", text="要花期日历吗？"))
    assert "四月初开花" in str(actual["上一步观察"])
    assert "仅限私人取用" not in str([actual, view])
    await tick(e, t + timedelta(hours=1))
    assert not (await get(e, wid))["waiting"]
    async with session_scope() as db:
        events = list(await db.scalars(select(WorkEvent).where(WorkEvent.work_id == wid)))
        assert sum(ev.kind == "knowledge_updated" for ev in events) == int(
            mode not in {"reschedule", "revise"}
        )
        assert [ev.kind for ev in events if ev.activity_id] == ["search", "search"]


@pytest.mark.parametrize("change", ["source", "expiry", "until", "deadline", "paused_deadline"])
async def test_source_correction_precedes_wake_and_deadline_wins(logged_in, change):
    e = logged_in
    key = await fact("lilac", "改前旧花期")
    t = utcnow()
    deadline = t + timedelta(minutes=6) if change.endswith("deadline") else None
    wid, item = await waiting(e, until=t + timedelta(minutes=7), deadline=deadline)
    await tick(e, t + timedelta(minutes=3))
    if change == "paused_deadline":
        await command(e, wid, "pause")
    if change != "until":
        async with session_scope() as db:
            k = await db.get(KnowledgeItem, key)
            if change == "expiry":
                k.valid_until = t - timedelta(hours=1)
            else:
                k.claim = "最新花期"
    if change.endswith("deadline"):
        await tick(e, t + timedelta(minutes=8))
        if change == "paused_deadline":
            assert (await get(e, wid))["state"] == "paused"
            await command(e, wid, "refresh")
            await command(e, wid, "resume")
            await tick(e, t + timedelta(minutes=9))
        assert (await get(e, wid))["state"] == "expired"
        return
    view = await tick(e, t + timedelta(minutes=8), dict(action="search", text="lilac"))
    if change == "until":
        assert view["上一步观察"] == {"wait_elapsed": "knowledge_changed", "query": "lilac"}
        assert (await get(e, wid))["revision"] == item["revision"]
    else:
        assert "改前旧花期" not in str(view)
        assert view["上一步观察"]["sources_changed"]
        assert (await get(e, wid))["revision"] > item["revision"]
    after = await tick(e, t + timedelta(minutes=9), dict(action="ask", text="核对一下"))
    assert ("最新花期" in str(after["上一步观察"])) == (change == "source")


@pytest.mark.parametrize("bad", ["empty", "old", "past", "fake"])
async def test_only_real_search_can_arm_a_watch(logged_in, bad):
    e = logged_in
    wid = (await post(e, dict(objective="记录")))["id"]
    if bad in {"old", "past"}:
        await decide(e, "search", text="lilac")
    if bad == "old":
        await decide(e, "write", text="先记下来")
    if bad == "fake":
        await decide(e, "write", text='{"tool":"search","query":"lilac","items":[]}')
    await decide(
        e,
        "wait",
        condition="knowledge_changed",
        until=(utcnow() - timedelta(seconds=5)).isoformat() if bad == "past" else None,
    )
    item = await get(e, wid)
    assert item["state"] == "ready" and not item["waiting"]
    assert (await get(e, wid, "/events"))[-1]["kind"] == "invalid"


@pytest.mark.parametrize("signal", ["changed", "elapsed"])
async def test_goal_wait_survives_pause_and_has_a_bound(logged_in, signal):
    e = logged_in
    async with session_scope() as db:
        g = await GoalsService(db, actor_id=e.settings.actor_id).create_goal(title="散步")
    wid = (await post(e, dict(objective="写随笔", goal_id=g.goal_id)))["id"]
    t = utcnow()
    await decide(e, "wait", condition="goal_changed", until=(t + timedelta(hours=2)).isoformat())
    await command(e, wid, "pause")
    assert (await command(e, wid, "resume"))["state"] == "goal_changed"
    await tick(e, t + timedelta(minutes=1))
    if signal == "changed":
        response = await e.client.patch(
            "/v1/goals/" + g.goal_id,
            headers={"Origin": "http://testserver"},
            json={"expected": g.revision, "note": "改成散步日记"},
        )
        assert response.status_code == 200, response.text
    view = await tick(
        e,
        t + timedelta(hours=1 if signal == "changed" else 2),
        dict(action="ask", text="可以开始吗"),
    )
    if signal == "changed":
        assert "改成散步日记" in str(view["方向"])
    else:
        assert view["上一步观察"] == {"wait_elapsed": "goal_changed"}
    assert not (await get(e, wid))["waiting"]


async def test_two_workers_observe_one_new_match_without_polling_the_model(logged_in):
    import asyncio

    e = logged_in
    await fact("lilac", "南站花期")
    wid, item = await waiting(e)
    t = utcnow()
    await tick(e, t + timedelta(minutes=3))
    await fact("lilacWEST", "西站花期")
    await tick(e, t + timedelta(minutes=3, seconds=5))
    assert (await get(e, wid))["spent"] == item["spent"]
    m = Model(dict(action="ask", text="看哪一站"))

    def later():
        return t + timedelta(minutes=6)

    outcomes = await asyncio.gather(
        advance(e.settings, m, clock=later), advance(e.settings, m, clock=later)
    )
    assert sorted(outcomes) == [False, True]
    assert len(m.inputs) == 1
    assert m.inputs[0]["上一步观察"] == {"knowledge_changed": True, "query": "lilac"}
    assert sum(row["kind"] == "knowledge_updated" for row in await get(e, wid, "/events")) == 1
    assert (await get(e, wid))["state"] == "input"
