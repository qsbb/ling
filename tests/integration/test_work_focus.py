"""Choose a ready item through the model and observe which item the next worker receives."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import WorkRow, utcnow
from tests.integration.test_work import Model, advance, command, configure, get, post


async def ready(e, objective, due, **more):
    return (
        await post(
            e, dict(objective=objective, due=due.isoformat(), **more), key=objective.encode().hex()
        )
    )["id"]


async def three(e):
    now = utcnow()
    ids = [
        await ready(e, name, now - timedelta(seconds=s))
        for s, name in [(30, "甲"), (20, "乙"), (10, "丙")]
    ]
    return now, ids


async def decide(e, now, **action):
    model = Model(action)
    assert await advance(e.settings, model, clock=lambda: now)
    return model.inputs[0]


async def activate(e, marker):
    item = await e.client.post(
        "/v1/personas", json={"display_name": marker, "system_prompt": marker}
    )
    pid = item.json()["persona_id"]
    assert (await e.client.post(f"/v1/personas/{pid}/activate")).is_success


@pytest.mark.parametrize(
    "change", ["select", "wait", "pause", "persona", "revise", "cancel", "policy", "reschedule"]
)
async def test_selected_item_gets_one_turn_without_changing_any_due_date(logged_in, change):
    e = logged_in
    now, (first, second, third) = await three(e)
    due = (await get(e, third))["wake_at"]
    if change == "wait":
        proposal = dict(action="wait", until=(now + timedelta(days=1)).isoformat())
    else:
        proposal = dict(action="switch", target=third)
    origin = await decide(e, now, **proposal)
    assert origin["目标"] == "甲"
    assert [c["id"] for c in origin["其他可做的事"]] == [second, third]
    if change == "persona":
        await activate(e, "山间晚风")
    elif change == "policy":
        await configure(e, budget=61)
    elif change == "reschedule":
        await command(e, third, "reschedule", due=(now + timedelta(hours=2)).isoformat())
    elif change == "revise":
        await command(e, third, "revise", text="改为独白")
    elif change in {"pause", "cancel"}:
        await command(e, third, change)
    view = await decide(e, now, action="write", text="起稿")
    assert view["目标"] == ("丙" if change == "select" else "乙")
    if change == "persona":
        assert "山间晚风" in str(view)
    if change == "select":
        assert (await decide(e, now, action="write", text="另一份起稿"))["目标"] == "乙"
        assert (await get(e, first))["latest"] is None
        event = next(ev for ev in await get(e, third, "/events") if ev["kind"] == "priority")
        assert not event["activity"]  # a preference alone is no experience
        assert (await get(e, third))["revision"] == 1
    elif change == "wait":
        assert (await get(e, third))["wake_at"] == due


async def test_switch_survives_handoff_without_advancing_the_original_clock(logged_in):
    e = logged_in
    now, (_, second, third) = await three(e)
    before = await get(e, third)
    await decide(e, now, action="switch", target=third)
    after = await get(e, third)
    assert before["wake_at"] == after["wake_at"]
    assert before["spent"] == after["spent"] == 0
    assert "priority" in {ev["kind"] for ev in await get(e, third, "/events")}

    waiting, release = asyncio.Event(), asyncio.Event()

    async def late():
        waiting.set()
        await release.wait()
        return dict(action="write", text="选择的那一件")

    slow = Model(late)
    task = asyncio.create_task(advance(e.settings, slow, clock=lambda: now))
    await asyncio.wait_for(waiting.wait(), 4)
    try:
        assert slow.inputs[0]["目标"] == "丙"
        assert not await advance(e.settings, Model(), clock=lambda: now)
    finally:
        release.set()
        assert await task
    assert (await get(e, third))["latest"]
    assert not (await get(e, second))["latest"]


async def test_switch_only_offers_work_that_may_proceed_here(logged_in):
    e = logged_in
    now = utcnow() + timedelta(days=3)
    win = (await e.client.post("/v1/sessions", json={"title": "原私聊"})).json()["session_id"]
    await ready(e, "甲", now - timedelta(days=2))
    await ready(e, "跳过", now - timedelta(days=1), interval_days=1, missed="skip")
    await ready(e, "另一个窗口", now - timedelta(hours=22), window_id=win)
    exhausted = await ready(e, "用完", now - timedelta(hours=14))
    await ready(e, "还早", now + timedelta(hours=10))
    async with session_scope() as db:
        row = await db.get(WorkRow, exhausted)
        row.spent = row.budget
    current = await ready(e, "仍有效", now - timedelta(hours=3))
    view = await decide(e, now, action="write", text="一稿")
    assert [c["id"] for c in view["其他可做的事"]] == [current]
    assert "另一个窗口" not in str(view)
    assert not await advance(e.settings, Model(), clock=lambda: now)
    async with session_scope() as db:
        missed = await db.scalar(select(WorkRow).where(WorkRow.objective == "跳过"))
        assert missed.wake_at > now and missed.spent == 0


async def test_changing_the_target_mid_decision_makes_the_choice_obsolete(logged_in):
    e = logged_in
    now, (first, _, third) = await three(e)
    # Revised at wall time, still eligible and last in the same list at our simulated time.
    now += timedelta(minutes=1)

    async def change():
        await command(e, third, "revise", text="换标题保留作品名")
        return dict(action="switch", target=third)

    assert await advance(e.settings, Model(change), clock=lambda: now)
    assert (await get(e, first, "/events"))[-1]["kind"] == "outdated"
    assert (await get(e, third, "/events"))[-1]["kind"] == "revise"


async def test_candidate_list_rotates_after_a_real_choice(logged_in):
    e = logged_in
    now = utcnow()
    ids = [await ready(e, f"选题{i}", now - timedelta(minutes=8 - i)) for i in range(8)]
    initial = await decide(e, now, action="write", text="选题零的首稿")
    shown = [c["id"] for c in initial["其他可做的事"]]
    assert shown == ids[1:6]
    another = await decide(e, now, action="write", text="选题一的首稿")
    assert another["目标"] == "选题1"
    # Resume the first item through a fresh control operation using its original due order.
    await command(e, ids[0], "reschedule", due=(now - timedelta(minutes=10)).isoformat())
    again = await decide(e, now, action="write", text="选题零的次稿")
    assert again["目标"] == "选题0"
    assert set(ids[6:]) <= {x["id"] for x in again["其他可做的事"]}


@pytest.mark.parametrize("change", ["log", "pause", "forget", "persona"])
async def test_keep_current_work_when_only_unrelated_settings_or_availability_change(logged_in, change):
    from tests.integration.test_log_denials_toggle import _publish

    e = logged_in
    await configure(e, budget=1)
    await _publish(e, {"log_access_denials": True})
    now, (first, _, third) = await three(e)

    async def compose():
        if change == "log":
            await _publish(e, {"log_access_denials": False})
        elif change == "persona":
            await activate(e, "换了一个人")
        else:
            await command(e, third, change)
        return {"action": "write", "text": "末班车到站了。"}

    model = Model(compose)
    assert await advance(e.settings, model, clock=lambda: now)
    item = await get(e, first)
    assert item["spent"] == len(model.inputs) == 1
    if change in ("forget", "persona"):
        assert not item["latest"]
    else:
        assert (await get(e, first, "/artifacts/" + str(item["latest"])))["body"] == "末班车到站了。"
