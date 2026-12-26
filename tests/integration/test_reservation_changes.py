"""Booking, moving and cancelling a promise update the already planned days."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from ling.api.routes import manage
from ling.domains.agenda.calendar import pin_for_plan
from ling.domains.agenda.timeline import ensure_day_plan, local_minute_instant
from ling.domains.goals.service import GoalsService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, DayPlanRow, OutboxEvent, ScheduleSegmentRow
from ling.kernel.schedule_visibility import visible_segments
from tests.integration.test_life_timeline import _create_member, _login, _member_client
from tests.integration.test_schedule_calendars import (
    ACTOR,
    DAY,
    MON,
    NOW,
    ZONE,
    anchors,
    appointment,
    plans,
)

pytestmark = pytest.mark.w0_web


def at(hour, minute=0, *, day=MON):
    return local_minute_instant(day, hour * 60 + minute, ZONE)


async def add(client, due, duration):
    body = {"text": "预留这次通话", "due_at": due.isoformat(), "timezone": ZONE}
    if duration is not None:
        body["duration_minutes"] = duration
    response = await client.post("/v1/commitments", json=body)
    assert response.status_code == 200, response.text
    return response.json()["commitment_id"]


async def move(client, cid, original, due):
    return await client.post(f"/v1/commitments/{cid}/reschedule", json={
        "expected_due_at": original.isoformat(), "due_at": due.isoformat(),
    })


async def cancel(client, cid, original):
    result = await client.post(f"/v1/commitments/{cid}/cancel", json={"expected_due_at": original.isoformat()})
    assert result.status_code == 200, result.text


async def rows_for(cid, day=MON):
    _, rows = await anchors(day)
    return [(row.start_at, row.end_at) for row in rows if row.anchor_source_key == f"commitment:{cid}"]


@pytest.mark.parametrize("duration", [0, 30, None])
async def test_booking_after_planning_only_protects_the_requested_time(logged_in, duration):
    client = logged_in.client
    await plans(MON, MON + DAY)
    initial, _ = await anchors()
    other, _ = await anchors(MON + DAY)
    cid = await add(client, at(10), duration)
    expected = [] if duration == 0 else [(at(10), at(10) + timedelta(minutes=duration or 60))]
    assert await rows_for(cid) == expected
    revision, rows = await anchors()
    assert revision == initial + int(duration != 0)
    assert (await anchors(MON + DAY))[0] == other
    async with session_scope() as db:
        assert not await db.scalar(select(ActivityRow.id))
        assert not await visible_segments(db, ACTOR, rows, subject_id="someone_else", is_owner=True)
        assert len(await visible_segments(db, ACTOR, rows, subject_id=logged_in.subject_id)) == len(expected)
    assert (await move(client, cid, at(10), at(10))).status_code == 200
    assert (await anchors())[0] == revision
    await cancel(client, cid, at(10))
    assert not await rows_for(cid)
    done, _ = await anchors()
    assert done == revision + int(duration != 0)
    await cancel(client, cid, at(10))
    assert (await anchors())[0] == done


async def test_delivery_does_not_use_up_the_reserved_time_and_cancel_keeps_the_receipt(logged_in):
    client = logged_in.client
    await plans(MON)
    cid = await add(client, at(11), 30)
    async with session_scope() as db:
        await GoalsService(db, actor_id=ACTOR).mark_delivery(cid, operation_id="receipt", delivery_state="sent")
    assert await rows_for(cid) == [(at(11), at(11, 30))]
    await cancel(client, cid, at(11))
    assert not await rows_for(cid)
    async with session_scope() as db:
        item = await GoalsService(db, actor_id=ACTOR).current_commitment(cid)
        assert (item.state, item.delivery_state, item.delivery_operation_id) == ("cancelled", "sent", "receipt")


async def test_changing_one_cross_midnight_appointment_keeps_every_other_source(logged_in):
    client = logged_in.client
    await plans(MON, MON + DAY, MON + 2 * DAY)
    await appointment(client)
    independent = (await anchors())[1][0]
    first = await add(client, at(23, 40), 55)
    second = await add(client, at(14), 55)
    assert await rows_for(first) == [(at(23, 40), at(0, day=MON + DAY))]
    assert await rows_for(first, MON + DAY) == [(at(0, day=MON + DAY), at(0, 35, day=MON + DAY))]
    assert (await move(client, first, at(23, 40), at(14))).status_code == 200
    assert not await rows_for(first, MON + DAY)
    assert (await move(client, first, at(23, 40), at(12))).status_code == 409
    assert await rows_for(first) == await rows_for(second) == [(at(14), at(14, 55))]
    later = at(11, day=MON + 2 * DAY)
    assert (await move(client, first, at(14), later)).status_code == 200
    assert await rows_for(first, MON + 2 * DAY) == [(later, later + timedelta(minutes=55))]
    assert not await rows_for(first)
    await cancel(client, first, later)
    assert not await rows_for(first, MON + 2 * DAY)
    assert await rows_for(second) == [(at(14), at(14, 55))]
    assert independent.id in {row.id for row in (await anchors())[1]}
    async with session_scope() as db:
        assert not await db.scalar(select(ActivityRow.id))
        assert not await db.scalar(select(OutboxEvent).where(
            OutboxEvent.topic == "commitment.dispatch", OutboxEvent.state == "pending",
            OutboxEvent.payload["commitment_id"].as_string() == first,
        ))


async def test_first_plan_and_an_arriving_reservation_see_each_other(logged_in):
    async with session_scope() as db:
        assert await pin_for_plan(db, ACTOR)
        await ensure_day_plan(db, actor_id=ACTOR, plan_day=MON, timezone=ZONE, now=NOW)
        task = asyncio.create_task(add(logged_in.client, at(14), 35))
        await asyncio.wait({task}, timeout=0.12)
    cid = await asyncio.wait_for(task, timeout=10)
    assert await rows_for(cid) == [(at(14), at(14, 35))]


async def test_cancel_during_a_booking_only_releases_the_remaining_time(logged_in, monkeypatch):
    client = logged_in.client
    await plans(MON)
    cid = await add(client, at(14), 55)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(14, 20).astimezone(tz)

    monkeypatch.setattr(manage, "datetime", Clock)
    await cancel(client, cid, at(14))
    assert await rows_for(cid) == [(at(14), at(14, 20))]
    async with session_scope() as db:
        assert not await db.scalar(select(ActivityRow.id))


async def test_invalid_calendar_end_rolls_back_the_reminder_event(logged_in):
    result = await logged_in.client.post("/v1/commitments", json={
        "text": "测试约定", "due_at": "9999-12-31T23:55:00Z",
    })
    assert result.status_code == 422
    async with session_scope() as db:
        assert not await db.scalar(select(OutboxEvent.id).where(OutboxEvent.topic == "commitment.dispatch"))


@pytest.mark.parametrize("duration", [30, 0])
async def test_a_request_key_replays_the_same_persons_clock_without_recreating_a_cancelled_one(logged_in, duration):
    await plans(MON)
    client = logged_in.client
    body = {
        "text": "写张明信片", "due_at": at(15).isoformat(), "duration_minutes": duration,
        "request_key": "postcard-1",
    }

    async def book(data, owner=client):
        response = await owner.post("/v1/commitments", json=data)
        assert response.status_code == 200, response.text
        return response.json()["commitment_id"]

    first, again = await asyncio.gather(book(body), book(body))
    assert first == again
    revision, _ = await anchors()
    assert await book(body) == first and (await anchors())[0] == revision
    changed = await client.post("/v1/commitments", json={**body, "text": "换一件事"})
    assert changed.status_code == 409
    await cancel(client, first, at(15))
    assert await book(body) == first and not await rows_for(first)
    async with session_scope() as db:
        assert (await GoalsService(db).current_commitment(first)).state == "cancelled"
        events = await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "commitment.dispatch"))
        assert [event.state for event in events] == ["cancelled"]
    deliberate = await book({**body, "request_key": "postcard-2"})
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        other = await book(body, member)
    assert len({first, deliberate, other}) == 3


async def test_rescheduling_does_not_remove_non_overlapping_blocks(logged_in):
    client = logged_in.client
    await plans(MON)
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == MON))
        assert plan
        for letter, start in (("free", 13), ("affected", 15)):
            db.add(ScheduleSegmentRow(
                id=letter, plan_id=plan.id, actor_id=ACTOR, kind="leisure", title=letter,
                layer="block", start_at=at(start), end_at=at(start, 50), source="model",
                revision_created=plan.revision, anchor_kind="", commitment_level="tentative",
                is_leaf=True, source_event_ids=[], created_at=NOW, updated_at=NOW,
            ))
    cid = await add(client, at(11), 25)
    assert (await move(client, cid, at(11), at(15, 20))).status_code == 200
    async with session_scope() as db:
        assert (await db.get_one(ScheduleSegmentRow, "free")).status == "current"
        assert (await db.get_one(ScheduleSegmentRow, "affected")).status == "superseded"
