"""Recurring work follows the same local calendar as the agenda."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import WorkEvent, WorkRow
from ling.settings.user_preferences import save_user_timezone
from tests.integration.test_work import Model, advance, get, post
from tests.integration.test_work_conditions import tick


def instant(value):
    return datetime.fromisoformat(value).astimezone(UTC)


async def first(e, start, *, missed="once", period=1, zone="America/New_York"):
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=e.subject_id, raw=zone)
    wid = (
        await post(e, dict(objective="每日一段", due=start, interval_days=period, missed=missed))
    )["id"]
    async with session_scope() as db:
        assert (await db.get(WorkRow, wid)).source["tz"] == zone
    return wid


@pytest.mark.parametrize(
    "start,end,period",
    [
        ("2030-03-09T09:00:17-05:00", "2030-03-10T09:00:17-04:00", 1),
        ("2030-03-03T09:00:17-05:00", "2030-03-10T09:00:17-04:00", 7),
        ("2030-11-02T09:00:17-04:00", "2030-11-03T09:00:17-05:00", 1),
        ("2030-10-27T09:00:17-04:00", "2030-11-03T09:00:17-05:00", 7),
    ],
)
@pytest.mark.parametrize("case", ["just-before", "at-next", "coalesce"])
async def test_missed_period_is_a_calendar_interval(logged_in, start, end, period, case):
    e = logged_in
    wid = await first(e, start, missed="once" if case == "coalesce" else "skip", period=period)
    boundary = instant(end)
    now = boundary - timedelta(microseconds=1) if case == "just-before" else boundary
    m = Model(dict(action="write", text="记得约定的时间"))
    worked = await advance(e.settings, m, clock=lambda: now)
    item = await get(e, wid)
    async with session_scope() as db:
        skipped = list(
            await db.scalars(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "missed")
            )
        )
    run = case != "at-next"
    assert (worked, len(m.inputs), len(skipped), item["spent"]) == (
        run,
        int(run),
        int(not run),
        int(run),
    )
    if run:
        await tick(e, now, dict(action="submit", ref=item["latest"], note="已核对"))
    await tick(e, now)
    after = await get(e, wid)
    assert after["revision"] == 2 and not after["latest"]
    assert instant(after["wake_at"]) == (
        boundary if case == "just-before" else boundary + timedelta(days=period)
    )


@pytest.mark.parametrize(
    "start,completed,expected",
    [
        # A non-existent 02:30 moves to the next valid minute (03:00).
        ("2030-03-09T02:30:00-05:00", "2030-03-09T03:00:00-05:00", "2030-03-10T03:00:00-04:00"),
        # During the repeated hour, the first 01:30 has already passed.
        ("2030-11-02T01:30:00-04:00", "2030-11-03T01:10:00-05:00", "2030-11-04T01:30:00-05:00"),
        ("2030-11-02T01:30:00-04:00", "2030-11-02T02:00:00-04:00", "2030-11-03T01:30:00-04:00"),
        (
            "2030-03-09T09:30:25.123456-05:00",
            "2030-03-09T10:00:00-05:00",
            "2030-03-10T09:30:25.123456-04:00",
        ),
    ],
)
async def test_next_period_uses_a_real_future_instant(logged_in, start, completed, expected):
    e = logged_in
    wid = await first(e, start)
    now = instant(completed)
    await tick(e, now, dict(action="write", text="报时"))
    item = await get(e, wid)
    await tick(e, now, dict(action="submit", ref=item["latest"], note="已核对"))
    next_time = instant((await get(e, wid))["wake_at"])
    assert next_time == instant(expected) and next_time > now
    await tick(e, next_time - timedelta(microseconds=1))
    await tick(e, next_time, dict(action="write", text="新一期"))
    item = await get(e, wid)
    assert item["revision"] == 2 and item["spent"] == 3


async def test_skipped_midnight_starts_the_next_cycle_at_the_first_real_minute(logged_in):
    e = logged_in
    wid = await first(e, "2011-12-29T00:00:17-10:00", zone="Pacific/Apia")
    now = instant("2011-12-29T00:01:00-10:00")
    await tick(e, now, dict(action="write", text="岛上的早晨"))
    item = await get(e, wid)
    await tick(e, now, dict(action="submit", ref=item["latest"], note="读过"))
    target = instant("2011-12-31T00:00:00+14:00")
    assert instant((await get(e, wid))["wake_at"]) == target
    await tick(e, target - timedelta(microseconds=1))
    await tick(e, target, dict(action="write", text="新的一天"))
    item = await get(e, wid)
    assert item["revision"] == 2 and item["spent"] == 3
