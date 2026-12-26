"""Confirmed calendar commands through real day plans, the worker and the activity ledger."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.api.routes import life_timeline
from ling.domains.activity_sources import source_current
from ling.domains.agenda import calendar, timeline
from ling.domains.evidence_kinds import schedule_outcome
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, DayPlanRow, IntentRow, OutboxEvent, ScheduleSegmentRow
from ling.kernel import independent_activity
from tests.integration.test_schedule_calendars import (
    ACTOR,
    DAY,
    MON,
    SUN,
    ZONE,
    adjust,
    anchors,
    apply,
    appointment,
    command,
    month,
    on,
    plans,
    save,
    slot,
)
from tests.integration.test_schedule_calendars import clock as clock
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web
MINUTE = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def local_clock(clock, monkeypatch):
    monkeypatch.setenv("LING_USER_TIMEZONE", ZONE)
    monkeypatch.setattr(life_timeline, "datetime", clock)


def at(hour, minute=0, day=MON):
    return timeline.local_minute_instant(day, 60 * hour + minute, ZONE)


async def tick(clock, when):
    clock.instant = when
    async with session_scope() as db:
        return await worker._advance_timeline_boundaries(db, actor_id=ACTOR, now=when)


async def activities():
    async with session_scope() as db:
        return list(await db.scalars(select(ActivityRow).where(
            ActivityRow.actor_id == ACTOR, ActivityRow.schedule_segment_id.is_not(None),
        ).order_by(ActivityRow.created_at)))


async def choose(env, clock, action="simulate"):
    item = (await activities())[-1]
    assert schedule_outcome(item) == "pending" and not item.started_at
    model = Model({"action": action})
    await independent_activity.consider(
        env.settings, model, source_activity_id=item.id, now=clock.instant,
    )
    assert len(model.inputs) == 1
    return model.inputs[0]


async def read(client, day=MON):
    response = await client.get("/v1/life/timeline", params={"date": day.isoformat()})
    assert response.status_code == 200 and response.json()["state"] != "unavailable"
    return response.json()


async def offer_count():
    async with session_scope() as db:
        return len((await db.scalars(select(OutboxEvent.id).where(
            OutboxEvent.topic == independent_activity.CONSIDER,
        ))).all())


@pytest.mark.parametrize("action", ["simulate", "rest"])
async def test_transferred_shift_is_considered_at_its_destination_only(logged_in, clock, action):
    client = logged_in.client
    await plans(MON, SUN)
    original = await apply(client, save(slot("shop", title="虚构书店早班", location="北区")))
    source = on(await month(client))[0]["id"]
    await apply(client, adjust(original, "move", target_day=SUN.isoformat(), slot_id="shop"))
    await tick(clock, at(9))
    assert not await activities()
    await tick(clock, at(9, day=SUN))
    request = await choose(logged_in, clock, action)
    assert "虚构书店早班" in str(request)
    await tick(clock, at(9, 5, SUN))
    await tick(clock, at(12, day=SUN))
    entry, = await activities()
    assert source in entry.source_event_ids
    assert schedule_outcome(entry) == ("simulated" if action == "simulate" else "skipped")
    assert not entry.simulation_action or entry.simulation_action == "固定安排"
    assert await offer_count() == 1
    record, = (await read(client, SUN))["facts"]
    target, = (await anchors(SUN))[1]
    assert record["schedule_segment_id"] == target.id


@pytest.mark.parametrize("tail", [False, True])
async def test_overnight_activity_keeps_its_identity_and_shortens_when_on_leave(logged_in, clock, tail):
    client = logged_in.client
    after = MON + DAY
    current = await apply(client, save(slot("night", 1320, 360, weekdays=[0])))
    await plans(*([MON, after] if tail else [MON]))
    await tick(clock, at(22))
    await choose(logged_in, clock)
    head, = await activities()
    await tick(clock, at(0, 15, after))
    assert await offer_count() == 1
    row, = await activities()
    assert row.id == head.id and row.simulation_observed_at == clock.instant
    linked, = (await read(client, after))["facts"]
    assert linked["scene_valid_until"] and linked["activity_id"] == row.id
    if tail:
        assert linked["schedule_segment_id"] == (await anchors(after))[1][0].id
    else:
        async with session_scope() as db:
            assert not await db.scalar(select(DayPlanRow.id).where(DayPlanRow.plan_day == after))
    clock.instant = at(1, day=after)
    await apply(client, adjust(current, "leave", after, scope="personal", start_minute=180, end_minute=720))
    await tick(clock, at(2, 58, after))
    fact, = (await read(client, after))["facts"]
    assert datetime.fromisoformat(fact["scene_valid_until"]) == at(3, day=after)
    await tick(clock, at(3, day=after))
    ended, = await activities()
    assert ended.id == head.id and ended.ended_at == at(3, day=after)
    assert schedule_outcome(ended) == "simulated" and await offer_count() == 1


async def test_future_partial_leave_keeps_the_current_shift_and_offers_only_the_return(logged_in, clock):
    client = logged_in.client
    current = await apply(client, save(slot("desk", 540, 1020)))
    await plans(MON)
    await tick(clock, at(9))
    await choose(logged_in, clock)
    await tick(clock, at(9, 4))
    first, = await activities()
    clock.instant = at(9, 5)
    await apply(client, adjust(current, "leave", scope="personal", start_minute=660, end_minute=780))
    await tick(clock, at(10))
    same, = await activities()
    assert same.id == first.id and schedule_outcome(same) == "simulating"
    await tick(clock, at(12))
    settled, = await activities()
    assert settled.ended_at == at(11) and schedule_outcome(settled) == "simulated"
    async with session_scope() as db:
        assert not (await PresenceService(db, actor_id=ACTOR).scene(now=clock.instant)).activity_id
    await tick(clock, at(13))
    await choose(logged_in, clock, "rest")
    await tick(clock, at(17))
    earlier, later = await activities()
    assert earlier.id == first.id and schedule_outcome(later) == "skipped"
    assert await offer_count() == 2


async def test_mid_shift_skip_and_undo_stop_the_scene_then_create_a_separate_offer(logged_in, clock):
    client = logged_in.client
    await plans(MON)
    current = await apply(client, save(slot()))
    initial, = on(await month(client))
    await tick(clock, at(9))
    await choose(logged_in, clock)
    await tick(clock, at(9, 2))
    clock.instant = at(9, 3)
    pause = await apply(client, adjust(current, "skip", occurrence_id=initial["id"]))
    stale, = (await read(client))["facts"]
    assert not stale["scene_valid_until"]
    async with session_scope() as db:
        assert not await source_current(db, (await activities())[0], now=clock.instant)
        assert not (await PresenceService(db, actor_id=ACTOR).scene(now=clock.instant)).activity_id
    await tick(clock, at(9, 4))
    first, = await activities()
    assert first.ended_at == at(9, 3) and schedule_outcome(first) == "simulated"
    clock.instant = at(9, 10)
    await apply(client, command(pause, "restore", adjustment_id=pause["adjustment_id"]))
    await tick(clock, at(9, 11))
    await choose(logged_in, clock, "rest")
    first_fact, second_fact = (await read(client))["facts"]
    before, after = (await anchors())[1]
    assert first_fact["schedule_segment_id"] == before.id and second_fact["schedule_segment_id"] == after.id
    assert first_fact["schedule_outcome"] == "simulated" and second_fact["schedule_outcome"] == "skipped"
    assert await offer_count() == 2


@pytest.mark.parametrize("chosen", [False, True])
async def test_a_preparation_loses_its_authorization_while_the_title_is_still_in_the_plan(logged_in, clock, chosen):
    client = logged_in.client
    current = await apply(client, save(slot("lab", 600, 720, location="实验室", preparation_minutes=30)))
    await plans(MON)
    async with session_scope() as db:
        event, = await calendar.load_occurrences(db, actor_id=ACTOR, window_start=at(10), window_end=at(11))
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == MON))
        db.add(ScheduleSegmentRow(
            id="lab_prep", plan_id=plan.id, actor_id=ACTOR, kind="chore", title="整理实验用品",
            start_at=at(9, 30), end_at=at(10), source_event_ids=calendar.preparation_refs(event),
            revision_created=plan.revision, detail="仅用于原教室",
        ))
    await tick(clock, at(9, 30))
    if chosen:
        assert "仅用于原教室" in str(await choose(logged_in, clock))
        await tick(clock, at(9, 31))
    clock.instant = at(9, 32)
    await apply(client, adjust(current, "override", slot_id="lab", location="线上", preparation_minutes=0))
    async with session_scope() as db:
        assert (await db.get_one(ScheduleSegmentRow, "lab_prep")).status == "current"
        view = await timeline.boundary_view(db, actor_id=ACTOR, now=clock.instant)
        assert not view.occurrence and not view.active_leaf
        assert not await source_current(db, (await activities())[0], now=clock.instant)
        assert not (await PresenceService(db, actor_id=ACTOR).scene(now=clock.instant)).activity_id
    result = await read(client)
    assert "仅用于原教室" not in str(result) and not result["facts"][0]["scene_valid_until"]
    await tick(clock, at(9, 34))
    await tick(clock, at(10))
    first, second = await activities()
    assert schedule_outcome(first) not in {"simulated", "simulating"} and not first.completion_evidence
    assert schedule_outcome(second) == "pending"


async def test_first_post_restart_tick_can_find_the_unfinished_night_without_a_second_outline(logged_in, clock):
    client = logged_in.client
    after = MON + DAY
    await apply(client, save(slot("night", 1320, 360, weekdays=[0])))
    await plans(MON)
    await tick(clock, at(1, day=after))
    pending, = await activities()
    assert pending.schedule_segment_id == (await anchors())[1][0].id
    await choose(logged_in, clock)
    await tick(clock, at(1, 5, after))
    await tick(clock, at(6, day=after))
    row, = await activities()
    assert row.started_at >= at(1, day=after) and row.ended_at == at(6, day=after)
    assert schedule_outcome(row) == "simulated" and await offer_count() == 1


@pytest.mark.parametrize("change", ["skip", "cancel", "unrelated"])
async def test_recheck_real_source_when_the_decision_arrives(logged_in, clock, monkeypatch, change):
    client = logged_in.client
    current = await apply(client, save(slot()))
    await plans(MON)
    await tick(clock, at(9))
    elapsed = 0
    monkeypatch.setattr(independent_activity, "monotonic", lambda: elapsed)

    async def change_calendar_during_decision():
        nonlocal elapsed
        clock.instant += MINUTE
        elapsed += 60
        body = command(current, "cancel") if change == "cancel" else adjust(
            current, "skip", MON + DAY if change == "unrelated" else MON, slot_id="morning",
        )
        await apply(client, body)
        return {"action": "simulate"}

    pending, = await activities()
    model = Model(change_calendar_during_decision)
    await independent_activity.consider(
        logged_in.settings, model, source_activity_id=pending.id, now=clock.instant,
    )
    assert len(model.inputs) == 1
    await tick(clock, at(9, 2))
    result, = await activities()
    if change == "unrelated":
        assert schedule_outcome(result) == "simulating"
    else:
        assert not result.started_at and not result.completion_evidence
        assert schedule_outcome(result) == "elapsed"
    assert await offer_count() == 1


@pytest.mark.parametrize("choice", ["simulate", "rest", "act"])
async def test_unique_overnight_shift_has_one_private_decision_across_plan_days(logged_in, clock, choice):
    client = logged_in.client
    title = "虚构店内值班"
    after = MON + DAY
    await apply(client, save(slot("night", 1320, 360, weekdays=[0], title=title)))
    await plans(MON, after)
    first, = (await anchors())[1]
    second, = (await anchors(after))[1]
    assert first.anchor_source_key == second.anchor_source_key
    await tick(clock, at(22))
    pending, = await activities()
    model = Model({"action": choice, **({"goal": "随意操作"} if choice == "act" else {})})
    await independent_activity.consider(
        logged_in.settings, model, source_activity_id=pending.id, now=clock.instant,
    )
    assert len(model.inputs) == 1 and title in str(model.inputs)
    assert "可用能力" not in model.inputs[0]
    for hour in (0, 1, 6):
        await tick(clock, at(hour, day=after))
    row, = await activities()
    assert row.schedule_segment_id == first.id and row.visibility == "actor_private"
    assert schedule_outcome(row) == {"simulate": "simulated", "rest": "skipped", "act": "elapsed"}[choice]
    async with session_scope() as db:
        assert not await db.scalar(select(IntentRow.id))
        events = (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == independent_activity.CONSIDER))).all()
        assert len(events) == 1 and title not in str(events[0].payload)
    if choice == "simulate":
        assert row.ended_at == at(6, day=after) and row.simulation_observed_at == at(0, day=after)
        for day, expected in ((MON, first.id), (after, second.id)):
            result = await read(client, day)
            segment, = [item for item in result["segments"] if item["segment_id"] == expected]
            fact, = result["facts"]
            assert segment["managed_by"] == "calendar" and fact["schedule_segment_id"] == expected


async def test_leave_splits_a_shift_into_two_choices_with_no_activity_in_the_gap(logged_in, clock):
    client = logged_in.client
    receipt = await apply(client, save(slot("desk", 540, 600)))
    await apply(client, adjust(receipt, "leave", scope="personal", start_minute=555, end_minute=590))
    await plans(MON)
    first, second = (await anchors())[1]
    assert first.anchor_source_key != second.anchor_source_key
    await tick(clock, at(9))
    await choose(logged_in, clock)
    await tick(clock, at(9, 4))
    await tick(clock, at(9, 30))
    row, = await activities()
    assert schedule_outcome(row) == "simulated" and row.ended_at == first.end_at == at(9, 15)
    async with session_scope() as db:
        assert not (await PresenceService(db, actor_id=ACTOR).scene(now=clock.instant)).activity_id
    await tick(clock, second.start_at)
    _, later = await activities()
    assert schedule_outcome(later) == "pending" and second.anchor_source_key in later.source_event_ids
    await choose(logged_in, clock, "rest")
    await tick(clock, at(10))
    assert schedule_outcome((await activities())[-1]) == "skipped" and await offer_count() == 2


@pytest.mark.parametrize("reason", ["review", "other_anchor", "ineffective"])
async def test_ambiguous_or_withdrawn_fixed_slot_cannot_start(logged_in, clock, reason):
    client = logged_in.client
    receipt = await apply(client, save(slot()))
    await plans(MON)
    original, = (await anchors())[1]
    if reason == "other_anchor":
        await appointment(client, MON, 540, 660)
        assert len((await anchors())[1]) == 2
    elif reason == "review":
        async with session_scope() as db:
            row = await db.get_one(ScheduleSegmentRow, original.id)
            row.source_event_ids = [*row.source_event_ids, "reason:needs_review"]
    else:
        await apply(client, command(receipt, "cancel"))
        # Even an old projection left by a delayed worker cannot revive a cancelled shift.
        async with session_scope() as db:
            row = await db.get_one(ScheduleSegmentRow, original.id)
            row.status = "current"
    await tick(clock, at(9))
    assert not await activities() and not await offer_count()


@pytest.mark.parametrize("late_withdrawal", [False, True])
async def test_cross_midnight_recovery_without_a_second_outline_and_cancellation(logged_in, clock, late_withdrawal):
    client = logged_in.client
    after = MON + DAY
    receipt = await apply(client, save(slot("night", 1260, 60, weekdays=[0])))
    await plans(MON)
    head, = (await anchors())[1]
    await tick(clock, at(21))
    await choose(logged_in, clock)
    await tick(clock, at(0, day=after))
    running, = await activities()
    assert running.schedule_segment_id == head.id and schedule_outcome(running) == "simulating"
    assert running.simulation_observed_at == clock.instant
    # An edit begun before the shift can arrive after a tick. Only a real
    # interval before the cancellation can survive as simulated progress.
    clock.instant = at(21) if late_withdrawal else at(0, 5, after)
    await apply(client, command(receipt, "cancel"))
    async with session_scope() as db:
        assert not await source_current(db, running, now=at(0, 5, after))
    await tick(clock, at(1, day=after))
    final, = await activities()
    if late_withdrawal:
        assert not final.completion_evidence
    else:
        assert schedule_outcome(final) == "simulated" and final.ended_at == at(0, 5, after)


async def test_scene_deadline_tracks_a_new_leave_before_the_next_tick(logged_in, clock):
    client = logged_in.client
    receipt = await apply(client, save(slot()))
    await plans(MON)
    await tick(clock, at(9))
    await choose(logged_in, clock)
    await tick(clock, at(9, 1))
    running, = await activities()
    before, = (await read(client))["facts"]
    assert datetime.fromisoformat(before["scene_valid_until"]) > at(9, 7)
    clock.instant = at(9, 2)
    await apply(client, adjust(receipt, "leave", scope="personal", start_minute=547, end_minute=600))
    short, = (await read(client))["facts"]
    assert datetime.fromisoformat(short["scene_valid_until"]) == at(9, 7)
    async with session_scope() as db:
        presence = PresenceService(db, actor_id=ACTOR)
        assert await source_current(db, running, now=clock.instant)
        assert (await presence.scene(now=clock.instant)).activity_id == running.id
        situation = await timeline._persona_situation(db, ACTOR, clock.instant)
        current, = [line for line in situation if line.startswith("此刻")]
        assert "模拟活动" in current and "正在进行" in current
        clock.instant = at(9, 7)
        assert not await source_current(db, running, now=clock.instant)
        assert not (await presence.scene(now=clock.instant)).activity_id
        expired = await timeline._persona_situation(db, ACTOR, clock.instant)
        assert current not in expired
        assert not any("正在进行" in line for line in expired)
        assert any("场景已过期" in line for line in expired)
    ended, = (await read(client))["facts"]
    assert not ended["scene_valid_until"]
    await tick(clock, at(9, 8))
    settled, = await activities()
    assert settled.ended_at == at(9, 7) and await offer_count() == 1


async def test_overnight_tail_checks_an_appointment_even_without_a_plan(logged_in, clock):
    client = logged_in.client
    after = MON + DAY
    await apply(client, save(slot("night", 1320, 360, weekdays=[0])))
    await appointment(client, after, 30, 45)
    await plans(MON)
    await tick(clock, at(22))
    await choose(logged_in, clock)
    await tick(clock, at(0, 28, after))
    running, = await activities()
    clock.instant = at(0, 30, after)
    async with session_scope() as db:
        assert not await db.scalar(select(DayPlanRow.id).where(DayPlanRow.plan_day == after))
        assert not (await timeline.boundary_view(db, actor_id=ACTOR, now=clock.instant)).occurrence
        assert not await source_current(db, running, now=clock.instant)
        assert not (await PresenceService(db, actor_id=ACTOR).scene(now=clock.instant)).activity_id
    await tick(clock, clock.instant)
    only, = await activities()
    assert only.id == running.id and only.state == "paused" and not only.completion_evidence
    assert await offer_count() == 1
