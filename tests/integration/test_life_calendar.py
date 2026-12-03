"""Owner HTTP, PostgreSQL source records, daily anchors and privacy."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from ling.api.routes import life_calendar
from ling.domains.agenda.timeline import ensure_day_plan, load_future_intents
from ling.infra.db import session_scope
from ling.infra.models import ScheduleSegmentRow
from tests.integration.test_life_timeline import MEMBER, _create_member

pytestmark = pytest.mark.w0_web
NOW = datetime(2026, 12, 1, 1, tzinfo=UTC)
DAY = date(2026, 12, 4)
ACTOR = "actor_ling"
ZONE = "Asia/Shanghai"


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(life_calendar, "datetime", Clock)


def _body(kind, title, start=DAY, end=DAY, **extras):
    return {
        "kind": kind, "title": title, "date_start": start.isoformat(),
        "date_end": end.isoformat(), "request_key": str(uuid4()), **extras,
    }


async def _create(client, body):
    response = await client.post("/v1/life/calendar", json=body)
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def test_weekly_exceptions_reach_existing_and_later_daily_anchors(logged_in, clock) -> None:
    client = logged_in.client
    async with session_scope() as session:
        await ensure_day_plan(session, actor_id=ACTOR, plan_day=DAY, timezone=ZONE, now=NOW)
    weekly = await _create(client, _body(
        "weekly", "绝密课表", end=DAY + timedelta(days=14), weekday=4, start_minute=540, end_minute=1020,
    ))
    private_id = await _create(client, _body("appointment", "绝密约定", start_minute=600, end_minute=720))
    response = await client.get("/v1/life/calendar?month=2026-12")
    assert response.status_code == 200, response.text
    full = response.json()
    assert any(item["id"] == private_id and item["title"] == "绝密约定" and item["conflict"] for item in full["entries"])
    weekly_days = [item for item in full["entries"] if item["id"] == weekly]
    assert [item["occurrence_day"] for item in weekly_days] == [
        (DAY + timedelta(days=i * 7)).isoformat() for i in range(3)
    ]
    assert weekly_days[0]["conflict"]
    route = f"/v1/life/calendar/weekly/{weekly}/{DAY}"
    response = await client.put(route, json={"action": "skip", "revision": 1})
    assert response.status_code == 200, response.text
    response = await client.put(route, json={"action": "restore", "revision": 1})
    assert response.status_code == 409
    observed = (await client.get("/v1/life/calendar?month=2026-12")).json()
    assert [item["occurrence_day"] for item in observed["entries"] if item["id"] == weekly] == [
        (DAY + timedelta(days=i * 7)).isoformat() for i in (1, 2)
    ]
    async with session_scope() as session:
        next_plan = await ensure_day_plan(
            session, actor_id=ACTOR, plan_day=DAY + timedelta(days=7), timezone=ZONE, now=NOW,
        )
        rows = list(await session.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.actor_id == ACTOR, ScheduleSegmentRow.status == "current",
        )))
        assert not any(f"recurrence:{weekly}:{DAY}" in row.source_event_ids for row in rows)
        assert any(f"agenda_plan:{private_id}" in row.source_event_ids for row in rows)
        assert any(
            f"recurrence:{weekly}:{DAY + timedelta(days=7)}" in row.source_event_ids
            for row in rows if row.plan_id == next_plan.plan_id
        )
        assert not any("绝密" in row.title for row in rows)


async def test_calendar_source_is_private_without_counts_or_exact_free_slots(logged_in, clock) -> None:
    owner = logged_in.client
    intent = _body("intent", "绝密商场", DAY, DAY, duration_minutes=45)
    iid = await _create(owner, intent)
    assert await _create(owner, intent) == iid
    await _create(owner, _body("appointment", "绝密上班", start_minute=480, end_minute=960))
    owner_month = (await owner.get("/v1/life/calendar?month=2026-12")).json()
    assert any(item["id"] == iid and item["duration_minutes"] == 45 for item in owner_month["entries"])
    async with session_scope() as session:
        await ensure_day_plan(session, actor_id=ACTOR, plan_day=DAY, timezone=ZONE, now=NOW)
        candidates = await load_future_intents(session, actor_id=ACTOR, plan_day=DAY, now=NOW)
        assert any(item.intention_id == iid and item.calendar_timezone == ZONE for item in candidates.items)
    member_subject = await _create_member()
    assert member_subject
    async with AsyncClient(transport=ASGITransport(app=logged_in.app), base_url="http://testserver") as member:
        auth = await member.post("/v1/auth/login", json={"username": MEMBER[0], "password": MEMBER[1]})
        assert auth.status_code == 200, auth.text
        assert (await member.get("/v1/life/calendar?month=2026-12")).status_code == 403
        day = (await member.get(f"/v1/life/timeline?date={DAY}")).json()
        assert day["hidden_segment_count"] == 0
        assert not day["has_private_content"]
        assert not any(item["anchor_kind"] == "commitment" for item in day["segments"])
        before = (await member.get(f"/v1/life/timeline?date={DAY - timedelta(days=1)}")).json()
        assert before["hidden_intent_count"] == 0 and not before["has_private_content"]
