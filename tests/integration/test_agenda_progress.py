"""A fresh daily outline can read a real result without reopening a manuscript."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import config, worker
from ling.domains.agenda import timeline
from ling.domains.agenda.day_context import read_day_focus
from ling.domains.agenda.observation_sources import observe_agenda
from ling.infra.agenda_source_refs import current_authored_references
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import (
    ActivityRow,
    DayPlanRow,
    Message,
    ProactiveOpportunity,
    ScheduleSegmentRow,
    WorkEvent,
    WorkRow,
)
from ling.kernel.scheduled_contact import planning_reader
from ling.kernel.work.runtime import advance
from tests.integration.test_daily_focus import _item, _request
from tests.integration.test_life_creation import (
    FIRST,
    IDEA,
    NOTE,
    _erase,
    _one_work,
    _scheduled_choice,
)
from tests.integration.test_life_creation import private_days as private_days  # noqa: F401
from tests.integration.test_life_creation import yesterday as yesterday  # noqa: F401
from tests.integration.test_life_motives import motive_gap as motive_gap  # noqa: F401
from tests.integration.test_life_timeline import TZ
from tests.integration.test_schedule_outline import _config, _StubConfig, _StubRouter
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_work import Model, get

pytestmark = pytest.mark.w0_web
TITLE = "核对车站屋顶的朝向"
FOCUS = "先留出一段安静时间看旧稿。"


async def _step(route, **action):
    model = Model(action)
    assert await advance(worker.get_settings(), model, clock=lambda: route.now)
    return model.inputs[0]


async def _draft(env, route, direction, *, wait=True):
    await _scheduled_choice(env, route, {"action": "work", "goal": TITLE, "direction": "写一册街景手记"})
    wid = (await _one_work()).id
    await _step(route, action="write", text=f"车站顶上有扇{direction}窗。")
    ref = (await get(env, wid))["latest"]
    await _step(route, action="check", ref=ref, text="东窗")
    if wait:
        until = route.now + timedelta(days=3)
        seen = await _step(route, action="wait", until=until.isoformat(), note="等回去再看一眼窗子")
        assert seen["上一步观察"]["match"] == (direction == "东")
    route.now += timedelta(hours=8)
    return wid, ref


async def _outline(route, monkeypatch, while_waiting=None):
    settings = worker.get_settings()
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    day = timeline.plan_day_for(route.now, TZ) + timedelta(days=1)
    payload = _request(_item(day), focus=FOCUS)

    class Router(_StubRouter):
        async def stream(self, config, **kwargs):
            if while_waiting:
                await while_waiting()
            async for chunk in super().stream(config, **kwargs):
                yield chunk

    router = Router([json.dumps(payload, ensure_ascii=False)] * 2)
    async with session_scope() as db:
        outcome = await timeline.ensure_day_plan(
            db, actor_id=settings.actor_id, now=route.now, plan_day=day, timezone=TZ,
            router=router, config_reader=_StubConfig(_config()),
            planning_reader=planning_reader(db, settings.actor_id, settings),
        )
    return day, outcome, router.prompts


async def _facts(route, *, settings=None, **kwargs):
    settings = settings or worker.get_settings()
    async with session_scope() as db:
        observation = await observe_agenda(
            db, actor_id=settings.actor_id, mode=kwargs.pop("mode", "outline"),
            now=route.now, settings=settings, budget=650, timezone=TZ, **kwargs,
        )
    assert not observation.source_failure
    return [v for v in observation.facts if v.source == "work_progress"]


async def _focus(route, day):
    settings = worker.get_settings()
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == day))
        return await read_day_focus(db, plan, actor_id=settings.actor_id, now=route.now, is_owner=True)


@pytest.mark.parametrize("direction,observation", [("东", "找到了"), ("西", "未找到")])
async def test_the_same_check_has_two_distinct_observed_outcomes_in_the_next_outline(
    logged_in, route, motive_gap, monkeypatch, direction, observation,
):
    wid, ref = await _draft(logged_in, route, direction)
    day, result, prompts = await _outline(route, monkeypatch)
    assert result.state == "ready" and len(prompts) == 1
    text = prompts[0]
    assert TITLE in text and observation in text and f"稿号{ref}" in text and "再看" in text
    assert wid not in text and "车站顶上" not in text and "东窗" not in text and "等回去" not in text
    assert await _focus(route, day) == FOCUS
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id))
        assert not await db.scalar(select(ProactiveOpportunity.id))


async def test_progress_is_only_an_option_for_the_actors_own_planning(logged_in, route, motive_gap):
    wid, ref = await _draft(logged_in, route, "东", wait=False)
    [fact] = await _facts(route)
    assert "可以继续" in fact.fact.text
    for mode in ("refine", "replan"):
        [item] = await _facts(route, mode=mode)
        assert TITLE in item.fact.text
    assert not await _facts(route, audience="recipient", subject_id=logged_in.subject_id)
    assert not await _facts(route, subject_id=logged_in.subject_id)
    assert not await _facts(route, mode="work")
    assert not await _facts(route, settings=replace(worker.get_settings(), autonomous_life_enabled=False))
    async with session_scope() as db:
        draft = await db.get_one(WorkEvent, (wid, ref))
        row = await db.get_one(ActivityRow, draft.activity_id)
        row.state = "cancelled"
    assert not await _facts(route)


async def test_private_inspiration_offers_only_a_version_and_tracks_withdrawal(
    logged_in, route, yesterday, monkeypatch,
):
    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    await _scheduled_choice(logged_in, route, {"action": "work", "ref": "m1"})
    await _step(route, action="write", text=FIRST, note=NOTE)
    [item] = await _facts(route)
    assert "私人创作" in item.fact.text and item.plan_reference
    assert all(value not in item.fact.text for value in (FIRST, NOTE, IDEA))
    await _erase(logged_in, route, yesterday)
    assert not await _facts(route)
    async with session_scope() as db:
        assert not await current_authored_references(
            db, worker.get_settings().actor_id, route.now, (item.plan_reference,),
        )


@pytest.mark.parametrize("revoked", [False, True])
async def test_progress_changed_during_the_model_call_is_not_installed(logged_in, route, motive_gap, monkeypatch, revoked):
    wid, _ = await _draft(logged_in, route, "东", wait=False)

    async def change():
        async with independent_session_scope() as db:
            row = await db.get_one(WorkRow, wid)
            if revoked:
                row.state = "forgotten"
            else:
                row.wake_at = route.now + timedelta(hours=1)
                row.cursor += 1

    day, result, prompts = await _outline(route, monkeypatch, change)
    assert prompts and TITLE in prompts[0]
    assert result.state != "ready"
    assert not await _focus(route, day)


async def test_saved_basis_survives_a_later_draft_but_not_the_loss_of_its_proof(
    logged_in, route, motive_gap, monkeypatch,
):
    wid, ref = await _draft(logged_in, route, "东", wait=False)
    day, result, prompts = await _outline(route, monkeypatch)
    assert result.state == "ready" and TITLE in prompts[0]
    assert await _focus(route, day) == FOCUS
    await _step(route, action="write", text="第二次经过时，车站刚换了窗框。")
    new_ref = (await get(logged_in, wid))["latest"]
    assert new_ref != ref
    [new] = await _facts(route)
    assert f"稿号{new_ref}" in new.fact.text and "核对时" not in new.fact.text
    assert await _focus(route, day) == FOCUS
    async with session_scope() as db:
        old = await db.get_one(WorkEvent, (wid, ref))
        old.data = {**old.data, "body": "已破损的版本"}
    assert not await _focus(route, day)


@pytest.mark.parametrize("change", ["chat", "owner", "future", "paused", "cycle"])
async def test_inaccessible_or_circular_evidence_cannot_be_offered(logged_in, route, motive_gap, monkeypatch, change):
    from ling.domains import schedule_sources

    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    monkeypatch.setattr(schedule_sources, "utcnow", lambda: route.now)
    wid, ref = await _draft(logged_in, route, "西", wait=False)
    [fact] = await _facts(route)
    assert fact.plan_reference
    if change == "paused":
        result = await logged_in.client.put("/v1/life/observations/autonomous-pause", json={"paused": True})
        assert result.is_success
    async with session_scope() as db:
        row = await db.get_one(WorkRow, wid)
        if change in {"chat", "owner"}:
            row.source = {**row.source, "kind": change}
        elif change == "future":
            event = await db.get_one(WorkEvent, (wid, ref))
            source = await db.get_one(ActivityRow, event.activity_id)
            source.ended_at = route.now + timedelta(hours=1)
        elif change == "cycle":
            segment = await db.get_one(ScheduleSegmentRow, row.source["segment"].removeprefix("segment:"))
            segment.source_event_ids = [*segment.source_event_ids, fact.plan_reference]
    assert not await _facts(route)
    async with session_scope() as db:
        assert not await current_authored_references(
            db, worker.get_settings().actor_id, route.now, (fact.plan_reference,),
        )


async def test_retained_draft_is_checked_again_in_the_same_read_session(
    logged_in, route, motive_gap, monkeypatch,
):
    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    wid, ref = await _draft(logged_in, route, "东", wait=False)
    [fact] = await _facts(route)
    assert fact.plan_reference
    async with session_scope() as db:
        # Keep a strong reference to the first read as the planner may do across a model call.
        loaded = await db.get_one(WorkEvent, (wid, ref))
        args = db, worker.get_settings().actor_id, route.now, (fact.plan_reference,)
        assert await current_authored_references(*args)
        async with independent_session_scope() as writer:
            current = await writer.get_one(WorkEvent, (wid, ref))
            current.data = {**current.data, "body": "原稿已经清除"}
        assert loaded.seq == ref
        assert not await current_authored_references(*args)
