"""Only a viewer's own readable reservations can change their calendar conflict flags."""

from datetime import date, datetime, timedelta

import pytest

from ling.api.routes import life_calendar, manage
from ling.domains.agenda import timeline
from ling.domains.agenda.calendar import calendar_context
from ling.domains.goals.service import GoalsService
from ling.infra.db import session_scope
from ling.infra.models import Message
from tests.integration.test_commitment_purge_gate import _conversation
from tests.integration.test_life_timeline import _create_member, _login, _member_client
from tests.integration.test_schedule_calendars import (
    ACTOR,
    APPLY,
    MON,
    NOW,
    ZONE,
    adjust,
    apply,
    appointment,
    month,
    on,
    plans,
    preview,
    save,
    slot,
)

pytestmark = pytest.mark.w0_web


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(life_calendar, "datetime", Clock)
    monkeypatch.setattr(manage, "datetime", Clock)


def at(minute, day=MON):
    return timeline.local_minute_instant(day, minute, ZONE)


async def reserve(client, minute, duration, day=MON, **extra):
    response = await client.post("/v1/commitments", json={
        "text": "私聊里约好的电话", "due_at": at(minute, day).isoformat(),
        "duration_minutes": duration, **extra,
    })
    assert response.status_code == 200, response.text
    return response.json()["commitment_id"]


async def context(subject_id=None):
    left, right = timeline.plan_day_window(MON, ZONE)
    params = {"subject_id": subject_id} if subject_id else {}
    async with session_scope() as db:
        return await calendar_context(
            db, actor_id=ACTOR, window_start=left, window_end=right, timezone=ZONE, **params,
        )


async def test_another_person_and_a_point_reminder_do_not_change_the_preview_or_its_token(logged_in):
    client = logged_in.client
    await _create_member()
    await plans(MON)
    current = await apply(client, save(slot(weekdays=[0])))
    move = adjust(current, "override", slot_id="morning", start_minute=840, end_minute=900)
    original = await month(client)
    original_view = await preview(client, move)
    async with _member_client(logged_in) as member:
        await _login(member)
        hidden = await reserve(member, 570, 360)
        assert await month(client) == original
        assert await preview(client, move) == original_view
        changed = await member.post(f"/v1/commitments/{hidden}/reschedule", json={
            "expected_due_at": at(570).isoformat(), "due_at": at(865).isoformat(),
        })
        assert changed.status_code == 200, changed.text
        assert await preview(client, move) == original_view
        cancelled = await member.post(f"/v1/commitments/{hidden}/cancel", json={})
        assert cancelled.status_code == 200, cancelled.text
        assert await preview(client, move) == original_view
        await reserve(member, 865, 20)
        await reserve(client, 560, 0)
        assert await month(client) == original
        assert await preview(client, move) == original_view
        await apply(client, move, original_view)
    item, = on(await month(client))
    assert not item["conflict"]
    assert "conflict" not in (await context())["events"][0]
    assert "conflict" not in (await context(logged_in.subject_id))["events"][0]


async def test_personal_booking_conflicts_follow_move_and_cancellation_without_copying_it(logged_in):
    client = logged_in.client
    current = await apply(client, save(slot(weekdays=[0])))
    call_id = await appointment(client, MON, 1080, 1140)
    shift = adjust(current, "override", slot_id="morning", start_minute=840, end_minute=900)
    stale = await preview(client, shift)
    booking = await reserve(client, 570, 15)
    data = await month(client)
    first, second = on(data)
    assert first["conflict"] and not second["conflict"] and second["id"] == call_id
    assert booking not in str(data) and "私聊里约好的电话" not in str(data)
    response = await client.post(APPLY, json={**shift, "preview_token": stale["preview_token"]})
    assert response.status_code == 409
    comparison, = (await preview(client, shift))["days"]
    assert comparison["before"][0]["conflict"] and not comparison["after"][0]["conflict"]
    assert booking not in str(comparison) and "私聊里约好的电话" not in str(comparison)
    assert (await context(logged_in.subject_id))["events"][0]["conflict"]
    assert "conflict" not in (await context())["events"][0]
    changed = await client.post(f"/v1/commitments/{booking}/reschedule", json={
        "expected_due_at": at(570).isoformat(), "due_at": at(1085).isoformat(),
    })
    assert changed.status_code == 200, changed.text
    assert [e["conflict"] for e in on(await month(client))] == [False, True]
    assert "conflict" not in (await context(logged_in.subject_id))["events"][0]
    cancelled = await client.post(f"/v1/commitments/{booking}/cancel", json={})
    assert cancelled.status_code == 200, cancelled.text
    assert [e["conflict"] for e in on(await month(client))] == [False, False]


async def test_only_positive_or_legacy_active_intervals_overlap_and_touching_endpoints_do_not(logged_in):
    client = logged_in.client
    await apply(client, save(slot(weekdays=[0])))
    await reserve(client, 480, None)
    await reserve(client, 720, 60)
    await reserve(client, 541, 0)
    assert not on(await month(client))[0]["conflict"]
    legacy = await reserve(client, 481, None)
    assert on(await month(client))[0]["conflict"]
    async with session_scope() as db:
        await GoalsService(db, actor_id=ACTOR).mark_delivery(
            legacy, operation_id="legacy-receipt", delivery_state="sent",
        )
    assert not on(await month(client))[0]["conflict"]
    explicit = await reserve(client, 535, 6)
    async with session_scope() as db:
        await GoalsService(db, actor_id=ACTOR).mark_delivery(
            explicit, operation_id="current-receipt", delivery_state="sent",
        )
    assert on(await month(client))[0]["conflict"]
    async with session_scope() as db:
        anchor, = await timeline.load_personal_commitment_anchors(
            db, actor_id=ACTOR, subject_id=logged_in.subject_id, window_start=at(540), window_end=at(720),
        )
        assert (anchor.source_id, anchor.start_at, anchor.end_at) == (f"commitment:{explicit}", at(535), at(541))
        assert not anchor.protective and "私聊里约好的电话" not in anchor.title


@pytest.mark.parametrize("withdrawal", ["retracted_at", "recalled_at", "memory_hidden_at"])
async def test_retracting_the_source_removes_the_conflict_in_both_views(logged_in, withdrawal):
    client = logged_in.client
    await _conversation(logged_in)
    current = await apply(client, save(slot(weekdays=[0])))
    pause = adjust(current, "skip", slot_id="morning")
    baseline = await preview(client, pause)
    await reserve(client, 560, 20, window_id="private", source_event_ids=["message:actor"], text="记得带伞")
    assert on(await month(client))[0]["conflict"]
    seen = await preview(client, pause)
    assert seen["days"][0]["before"][0]["conflict"] and "记得带伞" not in str(seen)
    async with session_scope() as db:
        setattr(await db.get_one(Message, "actor"), withdrawal, at(470))
    assert not on(await month(client))[0]["conflict"]
    assert await preview(client, pause) == baseline
    assert "conflict" not in (await context(logged_in.subject_id))["events"][0]


async def test_a_commitment_on_the_overnight_tail_flags_both_months_and_the_preview(logged_in):
    client = logged_in.client
    night = date(2030, 1, 31)
    tail = night + timedelta(days=1)
    await reserve(client, 270, 30, day=tail)
    body = save(slot("night", 1320, 360, weekdays=[night.weekday()]),
                date_start=str(night), date_end=str(night))
    view = await preview(client, body)
    assert [d["day"] for d in view["days"]] == [str(night), str(tail)]
    assert all(d["after"][0]["conflict"] for d in view["days"])
    await apply(client, body, view)
    first, = on(await month(client), night)
    second, = on(await month(client, "2030-02"), tail)
    assert first["id"] == second["id"] and first["conflict"] and second["conflict"]
