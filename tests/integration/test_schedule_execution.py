"""Exercise the actual boundary, consideration and timeline read with a virtual clock."""

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.api.routes import life_timeline
from ling.domains.activity.service import ActivityService
from ling.domains.agenda import timeline
from ling.domains.evidence_kinds import schedule_outcome
from ling.domains.intent.self_source import source_visibility
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    IdempotencyKey,
    IntentRow,
    OutboxEvent,
    ScheduleSegmentRow,
    SelfExperienceRow,
)
from ling.kernel import independent_activity
from ling.kernel.scheduled_contact import planning_reader
from tests.integration import test_schedule_refine as refine
from tests.integration.test_life_timeline import (
    ACTOR,
    DAY,
    TZ,
    _at,
)
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web
STOP = "只改开头，结尾留到明天。"
STEP = "等读回第二段再停。"
START = _at(DAY, 9)
END = _at(DAY, 10)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setenv("LING_USER_TIMEZONE", TZ)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (START + timedelta(minutes=1)).astimezone(tz)

    monkeypatch.setattr(life_timeline, "datetime", Clock)


async def tick(now):
    async with session_scope() as db:
        return await worker._advance_timeline_boundaries(db, actor_id=ACTOR, now=now)


async def one_activity():
    async with session_scope() as db:
        row, = (await db.scalars(select(ActivityRow))).all()
        return row


async def read(env, day=DAY):
    result = await env.client.get("/v1/life/timeline", params={"date": day.isoformat()})
    assert result.status_code == 200 and result.json()["state"] == "ready"
    return result.json()


async def outline():
    await refine._seed_routine()
    ids = await refine._seed_day(work_leaf=True)
    async with session_scope() as db:
        row = await db.get_one(ScheduleSegmentRow, ids["work"])
        row.title, row.end_at, row.detail = "改短篇", END, STOP
    return ids["work"]


async def split(env, parent, minutes, when):
    task = {
        "decision": "revise", "reason": "有几个可暂停的地方",
        "items": [{
            "op": "reserve_time", "kind": "work", "title": "读回旧稿", "detail": STEP,
            "parent": parent, "based_on": [], "window": [refine._iso(a), refine._iso(b)],
        } for a, b in zip(minutes, minutes[1:], strict=False)],
    }
    async with session_scope() as db:
        result = await timeline.refine_work(
            db, actor_id=ACTOR, now=refine._at(when), lease_owner="test",
            router=refine._StubRouter([json.dumps(task, ensure_ascii=False)]),
            config_reader=refine._StubConfig(refine._config()),
            planning_reader=planning_reader(db, ACTOR, env.settings),
        )
        assert result.state == "refined", result


async def consider(env, model, now=START):
    await independent_activity.consider(
        env.settings, model, source_activity_id=(await one_activity()).id, now=now,
    )


@pytest.mark.parametrize("shape", ["whole", "three", "partial", "nested", "late"])
async def test_only_one_simulation_even_when_a_step_is_added_after_start(logged_in, shape):
    parent = await outline()
    if shape == "three":
        await split(logged_in, parent, [540, 560, 580, 600], 510)
    elif shape == "partial":
        await split(logged_in, parent, [560, 570], 510)
    elif shape == "nested":
        await split(logged_in, parent, [540, 570, 600], 510)
        child = (await refine._children_of(parent))[0]
        await split(logged_in, child.id, [540, 550, 560, 570], 511)
    await asyncio.gather(tick(START), tick(START))
    proposed = await one_activity()
    assert schedule_outcome(proposed) == "pending" and not proposed.started_at
    model = Model({"action": "simulate"})
    await consider(logged_in, model)
    assert len(model.inputs) == 1 and STOP in str(model.inputs)
    if shape in {"three", "nested"}:
        assert STEP in str(model.inputs)
    active, = (await read(logged_in))["facts"]
    assert active["schedule_outcome"] == "simulating" and active["scene_valid_until"]
    assert active["schedule_segment_id"] == parent and active["evidence_kind"] == "clock_only"
    for minute in (545, 550, 560, 565, 575, 580):
        if shape == "late" and minute == 550:
            await split(logged_in, parent, [550, 575, 600], 550)
        await tick(refine._at(minute))
        row = await one_activity()
        assert row.id == proposed.id and row.state == "running" and row.schedule_segment_id == parent
    await asyncio.gather(tick(END), tick(END))
    result = await one_activity()
    assert schedule_outcome(result) == "simulated"
    assert result.ended_at == END and START <= result.started_at < result.simulation_observed_at
    assert result.ended_at - result.started_at <= timedelta(hours=1)
    assert result.completion_evidence.startswith("kind=simulated_outcome;")
    assert STOP not in result.completion_evidence and STEP not in result.completion_evidence
    async with session_scope() as db:
        event, = (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == independent_activity.CONSIDER))).all()
        assert event.payload["source_activity_id"] == result.id
        assert await db.scalar(select(func.count()).select_from(SelfExperienceRow)) == 0
        assert (await PresenceService(db, actor_id=ACTOR).scene(now=END)).state == "unknown"


@pytest.mark.parametrize(("choice", "expected"), [
    ({"action": "rest"}, "skipped"), ({}, "elapsed"),
    ({"action": "simulate", "result": "写完了"}, "elapsed"),
    ({"action": "simulate", "note": "想把这场雨写成诗"}, "elapsed"),
])
async def test_declined_and_unclaimed_opportunities_never_become_a_scene(logged_in, choice, expected):
    key = await outline()
    await tick(START)
    model = Model(choice)
    await consider(logged_in, model)
    assert STOP in str(model.inputs)
    if expected == "skipped":
        await consider(logged_in, model)
        assert len(model.inputs) == 1
    await tick(START + timedelta(minutes=20))
    assert not (await one_activity()).started_at
    await tick(END)
    row = await one_activity()
    assert schedule_outcome(row) == expected
    assert not row.simulation_action and not row.simulation_observed_at and not row.completion_evidence
    fact, = (await read(logged_in))["facts"]
    assert fact["schedule_segment_id"] == key
    assert fact["schedule_outcome"] == expected and not fact["scene_valid_until"]


@pytest.mark.parametrize("change", ["withdrawn", "superseded", "elapsed", "reclaimed"])
async def test_late_response_rechecks_live_step_time_and_lease(logged_in, monkeypatch, change):
    key = await outline()
    await split(logged_in, key, [540, 570, 600], 510)
    first = (await refine._children_of(key))[0]
    await tick(START)
    offered = await one_activity()
    elapsed = 0
    monkeypatch.setattr(independent_activity, "monotonic", lambda: elapsed)

    async def during_inference():
        nonlocal elapsed
        async with session_scope() as db:
            if change == "withdrawn":
                row = await db.get_one(ScheduleSegmentRow, first.id)
                row.source_event_ids = [*row.source_event_ids, "agenda_fact:authored:gone"]
            elif change == "superseded":
                (await db.get_one(ScheduleSegmentRow, key)).status = "superseded"
            elif change == "reclaimed":
                (await db.get_one(OutboxEvent, f"offer_{offered.id}")).state = "done"
            else:
                elapsed += 3600
        return {"action": "act", "goal": "动手修稿"}

    model = Model(during_inference)
    await consider(logged_in, model)
    assert STEP in str(model.inputs) and STOP in str(model.inputs)
    assert (await one_activity()).state == "proposed"
    async with session_scope() as db:
        assert not await db.scalar(select(IntentRow.id))
        assert not await db.scalar(select(IdempotencyKey.id).where(IdempotencyKey.scope == "life.initiative"))
    await tick(END)
    assert not (await one_activity()).completion_evidence


async def test_delegation_keeps_revocable_step_and_cannot_become_a_title_completion(logged_in):
    parent = await outline()
    await split(logged_in, parent, [540, 570, 600], 510)
    await tick(START)
    model = Model({"action": "act", "goal": "把草稿读回来"})
    await consider(logged_in, model)
    await tick(START + timedelta(minutes=2))
    await tick(END)
    row = await one_activity()
    assert schedule_outcome(row) == "delegated" and not row.started_at and not row.simulation_action
    child = (await refine._children_of(parent))[0]
    async with session_scope() as db:
        intent, = (await db.scalars(select(IntentRow))).all()
        assert intent.source_ref == f"segment:{parent}"
        args = dict(actor=ACTOR, ref=intent.source_ref, window_id=None, subject_id=None)
        assert await source_visibility(db, kind="act", **args) == "actor_private"
        assert await source_visibility(db, kind="contact", **args) is None
        step = await db.get_one(ScheduleSegmentRow, child.id)
        step.source_event_ids = [*step.source_event_ids, "agenda_fact:authored:gone"]
    async with session_scope() as db:
        assert await source_visibility(db, kind="act", **args) is None
    out = await read(logged_in)
    fact, = out["facts"]
    assert fact["schedule_segment_id"] is None and fact["schedule_outcome"] == "unverified"
    assert not next(item for item in out["segments"] if item["segment_id"] == child.id)["detail"]


async def test_independent_activity_history_rechecks_the_step_used_to_write_its_goal(logged_in):
    from ling.domains.intent.service import IntentService

    parent = await outline()
    await split(logged_in, parent, [540, 570, 600], 510)
    await tick(START)
    goal = "先检查旧稿里纸船的经过"
    await consider(logged_in, Model({"action": "act", "goal": goal}))
    async with session_scope() as db:
        intents = IntentService(db, actor_id=ACTOR)
        item, = await intents.claim_handoffs(now=START + timedelta(minutes=1))
        service = ActivityService(db, actor_id=ACTOR)
        ref = await service.accept_intent(item, now=START, enqueue=False)
        await intents.handed_off(item.intent_id, ref)
        other = await service.propose(kind="call", origin="tool_receipt", now=START)
        await service.transition(other.activity_id, "running", now=START)
    before = (await logged_in.client.get("/v1/activity")).json()
    assert goal in str(before["history"])
    child = (await refine._children_of(parent))[0]
    async with session_scope() as db:
        step = await db.get_one(ScheduleSegmentRow, child.id)
        step.source_event_ids = [*step.source_event_ids, "agenda_fact:authored:gone"]
    after = (await logged_in.client.get("/v1/activity")).json()
    assert goal not in str(after)
    assert any(entry["activity_id"] == other.activity_id for entry in after["history"])


async def test_old_title_only_record_is_retained_without_recounting(logged_in):
    key = await outline()
    async with session_scope() as db:
        service = ActivityService(db, actor_id=ACTOR)
        old = await service.start_for_segment(segment_id=key, kind="work", visibility="actor_private", now=START)
        await service.transition(
            old.activity.activity_id, "completed", now=END, completion_evidence="模拟活动中已进行改短篇",
            evidence_kind="simulated_outcome",
        )
    fact, = (await read(logged_in))["facts"]
    assert fact["schedule_outcome"] == "unverified" and fact["schedule_segment_id"] == key
    async with session_scope() as db:
        history = SelfTimelineService(db, actor_id=ACTOR)
        assert not await history.simulated_records(allow_actor_private=True, since=START)
        old_row = await db.get_one(ActivityRow, old.activity.activity_id)
        assert old_row.completion_evidence.startswith("kind=simulated_outcome;")


async def test_foreground_interruption_preserves_progress_and_background_does_not_switch(logged_in):
    await outline()
    await tick(START)
    await consider(logged_in, Model({"action": "simulate"}))
    await tick(START + timedelta(minutes=2))
    scheduled = await one_activity()
    at = START + timedelta(minutes=3)
    async with session_scope() as db:
        service = ActivityService(db, actor_id=ACTOR)
        await service.save_checkpoint(scheduled.id, {"stop": "已读到一半"})
        call = await service.propose(kind="call", origin="tool_receipt", now=at)
        await service.transition(call.activity_id, "running", now=at)
        await service.observe(call.activity_id, receipt_ref="queued", at=at)
        assert (await db.get_one(ActivityRow, scheduled.id)).state == "running"
        await service.observe(call.activity_id, receipt_ref="connected", at=at, foreground=True)
        assert not (await PresenceService(db, actor_id=ACTOR).scene(now=at)).activity_id
    await tick(START + timedelta(minutes=5))
    await tick(END)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, scheduled.id)
        assert row.state == "paused" and row.checkpoint["paused_at"] == at.isoformat()
        assert row.checkpoint["stop"] == "已读到一半" and not row.completion_evidence
        assert (await ActivityService(db, actor_id=ACTOR).current()).activity_id == call.activity_id


async def test_two_concurrent_responses_have_one_winner_and_a_late_tick_cannot_rewind_it(logged_in):
    parent = await outline()
    await tick(START)
    both = asyncio.Barrier(2)

    async def choose():
        await asyncio.wait_for(both.wait(), timeout=5)
        return {"action": "simulate"}

    await asyncio.gather(*(consider(logged_in, Model(choose)) for _ in range(2)))
    await tick(START + timedelta(minutes=5))
    await tick(START - timedelta(minutes=5))
    accepted = await one_activity()
    assert schedule_outcome(accepted) == "simulating" and accepted.schedule_segment_id == parent
    async with session_scope() as db:
        assert len((await db.scalars(select(IdempotencyKey.id).where(IdempotencyKey.scope == "life.initiative"))).all()) == 1
    await tick(END)
    assert schedule_outcome(await one_activity()) == "simulated"


async def test_legacy_child_does_not_offer_a_second_turn_from_its_parent(logged_in):
    parent = await outline()
    await split(logged_in, parent, [540, 570, 600], 510)
    first, _second = await refine._children_of(parent)
    async with session_scope() as db:
        old = await ActivityService(db, actor_id=ACTOR).start_for_segment(
            segment_id=first.id, kind="work", now=START,
        )
    await tick(START + timedelta(minutes=31))
    row = await one_activity()
    assert row.id == old.activity.activity_id and row.state == "paused" and schedule_outcome(row) == "unverified"
    async with session_scope() as db:
        assert not await db.scalar(select(OutboxEvent.id).where(OutboxEvent.topic == independent_activity.CONSIDER))


async def test_explicit_new_work_receipt_links_to_the_decision_that_started_it(logged_in):
    from ling.kernel.work.runtime import advance

    key = await outline()
    await tick(START)
    await consider(logged_in, Model({"action": "work", "goal": "从纸船的开头接着写"}))
    assert schedule_outcome(await one_activity()) == "delegated"
    assert await advance(logged_in.settings, Model({"action": "write", "text": "纸船沾了雨。"}),
                         clock=lambda: START + timedelta(minutes=1))
    records = (await read(logged_in))["facts"]
    assert {row["schedule_segment_id"] for row in records} == {key}
    receipt, = (row for row in records if row["origin"] == "tool_receipt")
    assert receipt["schedule_outcome"] is None and receipt["evidence_kind"] == "observed"
    assert len(records) == 2
