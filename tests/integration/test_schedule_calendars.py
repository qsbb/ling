"""Owner calendar commands, their daily projections and authorization boundaries."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from ling.api.routes import life_calendar
from ling.domains.agenda.calendar import calendar_context, load_occurrences
from ling.domains.agenda.timeline import ensure_day_plan, plan_day_window
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    DayPlanRow,
    ScheduleCalendarChangeRow,
    ScheduleSegmentRow,
)
from tests.integration.test_life_timeline import _create_member, _login, _member_client

pytestmark = pytest.mark.w0_web
ACTOR = "actor_ling"
ZONE = "Asia/Shanghai"
NOW = datetime(2030, 1, 1, 1, tzinfo=UTC)
MON = date(2030, 1, 7)
SUN = date(2030, 1, 13)
DAY = timedelta(days=1)
ROOT = "/v1/life/calendar"
PREVIEW, APPLY = (ROOT + "/schedules/" + path for path in ("preview", "apply"))


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock(datetime):
        instant = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(life_calendar, "datetime", Clock)
    return Clock


def slot(key="morning", start=540, end=720, **extra):
    return {
        "id": key, "title": key, "weekdays": [0, 1, 2, 3, 4],
        "start_minute": start, "end_minute": end, **extra,
    }


def save(*slots, **extra):
    return {
        "action": "save", "request_key": str(uuid4()), "schedule": {
            "title": "兼职", "category": "work", "timezone": ZONE, "source": "店内安排",
            "date_start": MON.isoformat(), "date_end": "2030-03-31",
            "slots": list(slots) or [slot()], **extra,
        },
    }


def command(receipt, action, **extra):
    return {
        "action": action, "request_key": str(uuid4()), "schedule_id": receipt["id"],
        "revision": receipt["revision"], **extra,
    }


def adjust(receipt, action, first=MON, last=None, **extra):
    return command(receipt, "adjust", adjustment={
        "action": action, "source": "已确认的调整", "date_start": first.isoformat(),
        "date_end": (last or first).isoformat(), **extra,
    })


async def preview(client, body):
    response = await client.post(PREVIEW, json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def apply(client, body, view=None):
    token = (view or await preview(client, body))["preview_token"]
    response = await client.post(APPLY, json={**body, "preview_token": token})
    assert response.status_code == 200, response.text
    return response.json()


async def month(client, value="2030-01"):
    result = await client.get(ROOT, params={"month": value})
    assert result.status_code == 200, result.text
    return result.json()


def on(data, day=MON):
    return [i for i in data["entries"] if day.isoformat() in i["display_dates"]]


async def plans(*days):
    async with session_scope() as session:
        for day in days:
            await ensure_day_plan(session, actor_id=ACTOR, plan_day=day, timezone=ZONE, now=NOW)


async def anchors(day=MON):
    async with session_scope() as session:
        plan = await session.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == day))
        assert plan
        rows = list(await session.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.plan_id == plan.id, ScheduleSegmentRow.status == "current",
            ScheduleSegmentRow.anchor_kind == "commitment",
        ).order_by(ScheduleSegmentRow.start_at, ScheduleSegmentRow.id)))
        return plan.revision, rows


async def appointment(client, day=MON, start=1140, end=1200):
    response = await client.post(ROOT, json={
        "kind": "appointment", "title": "私人电话", "date_start": day.isoformat(),
        "date_end": day.isoformat(), "start_minute": start, "end_minute": end,
        "request_key": str(uuid4()),
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def test_move_preview_and_one_undo_affect_two_days_only(logged_in):
    client = logged_in.client
    await plans(MON, SUN, MON + 7 * DAY)
    call = await appointment(client)
    creation = save(slot(), slot("evening", 810, 1020))
    view = await preview(client, creation)
    assert view["truncated"] and view["timezone"] == ZONE
    assert not (await month(client))["schedules"]
    assert (await client.post(APPLY, json=creation)).status_code == 422
    original = await apply(client, creation, view)
    _, initial = await anchors()
    other_rev, _ = await anchors(MON + 7 * DAY)
    assert len(initial) == 3
    held = {row.id for row in initial if row.start_at.hour != 5}
    move = adjust(original, "move", target_day=SUN.isoformat(), slot_id="evening")
    comparison = await preview(client, move)
    old, new = comparison["days"]
    assert old["day"] == MON.isoformat() and new["day"] == SUN.isoformat()
    assert [e["title"] for e in old["after"]] == ["morning", "私人电话"]
    assert new["before"] == [] and new["after"][0]["title"] == "evening"
    moved = await apply(client, move, comparison)
    data = await month(client)
    assert data["adjustments"][0]["id"] == moved["adjustment_id"]
    assert [i["title"] for i in on(data, SUN)] == ["evening"]
    assert [i["id"] for i in on(data) if i["kind"] == "appointment"] == [call]
    assert {row.id for row in (await anchors())[1]} == held
    assert (await anchors(MON + 7 * DAY))[0] == other_rev
    moved_segment, = (await anchors(SUN))[1]
    assert moved_segment.source_event_ids == [on(data, SUN)[0]["id"]]
    assert moved_segment.anchor_source_key == on(data, SUN)[0]["id"]
    assert moved_segment.title == "私人安排" and not moved_segment.is_leaf
    await appointment(client, SUN)
    restored = await apply(client, command(moved, "restore", adjustment_id=moved["adjustment_id"]))
    assert restored["revision"] == 3
    current = await month(client)
    assert len(on(current)) == 3
    assert [i["title"] for i in on(current, SUN)] == ["私人电话"]
    assert current["adjustments"] == []
    assert len((await anchors())[1]) == 3
    assert len((await anchors(SUN))[1]) == 1
    assert (await anchors(MON + 7 * DAY))[0] == other_rev
    async with session_scope() as session:
        assert await session.scalar(select(func.count()).select_from(ActivityRow)) == 0


async def test_parallel_calendars_holiday_borrow_partial_leave_and_private_conflicts(logged_in):
    client = logged_in.client
    target = MON + 20 * DAY
    origin = MON + 29 * DAY
    school = await apply(client, save(
        slot("lab", 540, 720, weekdays=[1], parity="odd", week_from=5, location="实验楼", preparation_minutes=40),
        slot("reading", 720, 780, weekdays=[6]),
        title="春季", category="school", week_start=MON.isoformat(),
    ))
    work = await apply(client, save(slot("store", 540, 1080, weekdays=[6])))
    await appointment(client, target, 540, 720)
    await plans(target)
    school = await apply(client, adjust(school, "holiday", origin, origin + DAY, source="春假"))
    borrowed = await apply(client, adjust(
        school, "borrow", origin, target_day=target.isoformat(), replace_target=True,
    ))
    assert not on(await month(client, "2030-02"), origin)
    data = await month(client)
    assert sorted(i["title"] for i in on(data, target)) == ["lab", "store", "私人电话"]
    assert all(i["conflict"] for i in on(data, target))
    lab, = [i for i in on(data, target) if i["title"] == "lab"]
    assert lab["teaching_week"] == 5 and lab["origin_day"] == origin.isoformat()
    assert "第 5 教学周" in data["day_notes"][target.isoformat()][0]
    _, rows = await anchors(target)
    assert len(rows) == 3
    assert len({r.anchor_source_key for r in rows}) == 3
    assert all("reason:needs_review" in r.source_event_ids for r in rows)
    async with session_scope() as session:
        start, end = plan_day_window(target, ZONE)
        context = await calendar_context(
            session, actor_id=ACTOR, window_start=start, window_end=end, timezone=ZONE,
        )
        assert len(context["events"]) == 2
        assert all(e["conflict"] for e in context["events"])
    online = await apply(client, adjust(
        borrowed, "override", target, slot_id="lab", occurrence_id=lab["id"],
        location="线上", preparation_minutes=0,
    ))
    revised = next(i for i in on(await month(client), target) if i["title"] == "lab")
    assert revised["location"] == "线上" and not revised["preparation_minutes"]
    await apply(client, adjust(
        work, "leave", target, scope="personal", start_minute=720, end_minute=1440,
    ))
    await apply(client, adjust(online, "skip", target, slot_id="lab", occurrence_id=lab["id"]))
    final = on(await month(client), target)
    assert {i["title"] for i in final} == {"store", "私人电话"}
    assert all(i["end_minute"] == 720 for i in final)
    assert len((await anchors(target))[1]) == 2


async def test_notice_replays_conflicts_and_lost_confirmation_response(logged_in):
    client = logged_in.client
    body = save()
    token = (await preview(client, body))["preview_token"]
    duplicate = {**body, "preview_token": token}
    one, two = await asyncio.gather(*(client.post(APPLY, json=duplicate) for _ in range(2)))
    assert one.status_code == two.status_code == 200
    assert one.json()["id"] == two.json()["id"]
    assert one.json()["replayed"] != two.json()["replayed"]
    assert (await client.post(APPLY, json={**duplicate, "schedule": {
        **body["schedule"], "title": "另一份班表",
    }})).status_code == 409
    original = one.json()
    notice = adjust(original, "holiday", notice_id="winter-2030")
    applied = await apply(client, notice)
    repeated = {**notice, "revision": applied["revision"], "request_key": str(uuid4())}
    replay = await apply(client, repeated)
    assert replay["replayed"] and replay["adjustment_id"] == applied["adjustment_id"]
    changed = adjust(applied, "holiday", MON + DAY, notice_id="winter-2030")
    assert (await client.post(PREVIEW, json=changed)).status_code == 409
    await apply(client, command(applied, "restore", adjustment_id=applied["adjustment_id"]))
    late = await apply(client, {**repeated, "request_key": str(uuid4())})
    assert late["replayed"] and late["revision"] == applied["revision"]
    assert len(on(await month(client))) == 1
    async with session_scope() as session:
        count = await session.scalar(select(func.count()).select_from(ScheduleCalendarChangeRow).where(
            ScheduleCalendarChangeRow.action == "adjust",
        ))
        assert count == 1


async def test_stale_preview_preserves_intervening_appointment_and_owner_only_changes(logged_in):
    client = logged_in.client
    first = save()
    stale = await preview(client, first)
    await appointment(client, MON, 540, 720)
    response = await client.post(APPLY, json={**first, "preview_token": stale["preview_token"]})
    assert response.status_code == 409
    assert not (await month(client))["schedules"]
    actual = await apply(client, first)
    old = adjust(actual, "holiday", MON + DAY)
    view = await preview(client, old)
    await apply(client, adjust(actual, "leave"))
    assert (await client.post(APPLY, json={**old, "preview_token": view["preview_token"]})).status_code == 409
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        for path in (PREVIEW, APPLY):
            assert (await member.post(path, json=old)).status_code == 403
        assert (await member.get(ROOT)).status_code == 403


async def test_cross_month_night_single_source_leave_and_later_edit_dont_rewrite_history(logged_in, clock):
    client = logged_in.client
    night = date(2030, 1, 31)
    after = night + DAY
    await plans(night, after)
    current = await apply(client, save(
        slot("night", 1320, 360, weekdays=[], cycle_days=[1, 2]),
        cycle_start=night.isoformat(), cycle_length=4,
    ))
    paused = await apply(client, adjust(current, "holiday", after))
    start = on(await month(client), night)[0]
    end, = on(await month(client, "2030-02"), after)
    assert start["id"] == end["id"] and end["occurrence_day"] == night.isoformat()
    head, = (await anchors(night))[1]
    tail, = (await anchors(after))[1]
    assert head.source_event_ids == tail.source_event_ids == [start["id"]]
    assert head.end_at == tail.start_at and tail.end_at - head.start_at == timedelta(hours=8)
    clock.instant = head.start_at + timedelta(hours=3)
    leave = adjust(paused, "leave", after, scope="personal", start_minute=180, end_minute=720)
    released = await apply(client, leave)
    assert on(await month(client, "2030-02"), after)[0]["end_minute"] == 180
    revised, = (await anchors(after))[1]
    assert revised.end_at - revised.start_at == timedelta(hours=3)
    clock.instant += 2 * DAY
    await apply(client, command(released, "cancel"))
    async with session_scope() as session:
        items = await load_occurrences(
            session, actor_id=ACTOR, window_start=head.start_at, window_end=tail.end_at,
        )
        assert len(items) == 1 and items[0].end_at == revised.end_at
    assert not (await month(client, "2030-02"))["schedules"]


async def test_evening_preparation_invalidates_only_for_its_own_changed_source(logged_in):
    from ling.domains.agenda import nights
    from ling.domains.agenda.calendar import preparation_refs, valid_preparation

    client = logged_in.client
    previous = MON - DAY
    await plans(previous, MON)
    definition = save(slot("lab", 420, 600, preparation_minutes=45, location="教室"))
    current = await apply(client, definition)
    left, right = plan_day_window(MON, ZONE)
    start = left - timedelta(hours=5)
    end = start + timedelta(minutes=15)
    async with session_scope() as db:
        event, = await load_occurrences(db, actor_id=ACTOR, window_start=left, window_end=right)
        context = await calendar_context(db, actor_id=ACTOR, window_start=left, window_end=right)
        refs = preparation_refs(event)
        assert refs == [event.source_id, context["events"][0]["revision_ref"]]
        params = dict(actor_id=ACTOR, window_start=start, window_end=end, refs=refs)
        assert await valid_preparation(db, **params)
        assert not await valid_preparation(db, **{**params, "refs": refs[:1]})
        view = await nights.snapshot(db, ACTOR, previous, ZONE, NOW)
        assert view.earliest == event.start_at and view.prepare_by == event.prepare_at
        assert "06:15" in view.help()
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == previous))
        for key, delta, source in [("prep", 0, refs), ("other", 1, [])]:
            db.add(ScheduleSegmentRow(
                id=key, plan_id=plan.id, actor_id=ACTOR, kind="chore", title="整理",
                start_at=start + timedelta(hours=delta), end_at=end + timedelta(hours=delta),
                source_event_ids=source, revision_created=plan.revision,
            ))
    updated = await apply(client, adjust(current, "skip", MON + DAY, slot_id="lab"))
    async with session_scope() as db:
        assert await valid_preparation(db, **params)
        assert (await db.get(ScheduleSegmentRow, "prep")).status == "current"
    online = await apply(client, adjust(
        updated, "override", slot_id="lab", location="线上", preparation_minutes=0,
    ))
    async with session_scope() as db:
        assert not await valid_preparation(db, **params)
        assert (await db.get(ScheduleSegmentRow, "prep")).status == "superseded"
        assert (await db.get(ScheduleSegmentRow, "other")).status == "current"
        view = await nights.snapshot(db, ACTOR, previous, ZONE, NOW)
        assert view.earliest == event.start_at and view.prepare_by is None
        assert "06:15" not in view.help()
    await apply(client, adjust(online, "skip", slot_id="lab"))
    async with session_scope() as db:
        view = await nights.snapshot(db, ACTOR, previous, ZONE, NOW)
        assert "07:00:00" not in view.help()
        context = await calendar_context(db, actor_id=ACTOR, window_start=left, window_end=right)
        assert context["events"] == [] and context["notes"]


async def test_reconcile_future_model_night_but_do_not_rewrite_a_started_one(logged_in, clock):
    from ling.domains.agenda import nights

    client = logged_in.client
    previous = MON - DAY
    await plans(previous, MON)
    midnight = plan_day_window(MON, ZONE)[0]
    bed, wake = midnight - timedelta(hours=1), midnight + timedelta(hours=9)
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == previous))
        view = await nights.snapshot(db, ACTOR, previous, ZONE, NOW)
        await nights.replace_night(
            db, plan, view, dict(bed=bed.isoformat(), wake=wake.isoformat()), NOW, plan.revision + 1,
        )
        plan.revision += 1

    async def one_night():
        async with session_scope() as db:
            night, = list(await db.scalars(select(ScheduleSegmentRow).where(
                ScheduleSegmentRow.anchor_kind == "sleep", ScheduleSegmentRow.source == "model",
                ScheduleSegmentRow.status == "current",
            )))
            state = await nights.windows(db, ACTOR, MON, ZONE)
            assert nights.interval(state.previous) == (night.start_at, night.end_at)
            return night

    assert (await one_night()).end_at == wake
    normal = await apply(client, save(slot("lab", 420, 600)))
    assert (await one_night()).end_at == midnight + timedelta(hours=7)
    off = await apply(client, adjust(normal, "holiday"))
    restored = await one_night()
    assert restored.end_at == wake
    clock.instant = bed + timedelta(minutes=5)
    await apply(client, command(off, "restore", adjustment_id=off["adjustment_id"]))
    started = await one_night()
    assert started.id == restored.id and started.end_at == wake


async def test_pending_commitment_refresh_keeps_audience_and_an_independent_calendar(logged_in):
    from ling.domains.agenda.calendar import flag_existing_days
    from ling.infra.models import CommitmentRow
    from ling.kernel.schedule_visibility import visible_segments

    await plans(MON)
    await apply(logged_in.client, save(slot("day", 540, 600)))
    start = plan_day_window(MON, ZONE)[0] + timedelta(hours=9)
    async with session_scope() as session:
        for person in ("a", "b"):
            session.add(CommitmentRow(
                id=person, actor_id=ACTOR, subject_id=person, text="通话",
                due_at=start, source_event_ids=[], timezone=ZONE,
            ))
        await session.flush()
        await flag_existing_days(
            session, actor_id=ACTOR, first=MON, last=MON, now=NOW, refresh_hard=True,
            changed_sources=("commitment:a", "commitment:b"),
        )
    _, obligations = await anchors()
    assert len(obligations) == 3
    async with session_scope() as session:
        for person in ("a", "b"):
            visible = await visible_segments(session, ACTOR, obligations, subject_id=person)
            assert len(visible) == 1 and visible[0].anchor_source_key == "commitment:" + person
        cancelled = await session.get(CommitmentRow, "a")
        cancelled.state = "cancelled"
        await flag_existing_days(
            session, actor_id=ACTOR, first=MON, last=MON, now=NOW, refresh_hard=True,
            changed_sources=("commitment:a",),
        )
    _, retained = await anchors()
    assert len(retained) == 2 and not any(r.anchor_source_key == "commitment:a" for r in retained)
