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


async def test_refined_calendar_activity_has_no_member_busy_time_or_hidden_count(logged_in, monkeypatch):
    from ling.api.routes import life_timeline
    from ling.domains.activity.service import ActivityService
    from ling.domains.agenda.timeline import (
        CoarseSegment,
        RefineChild,
        RefineTarget,
        _commit_refinement,
        local_minute_instant,
    )
    from ling.infra.models import ActivityRow, SceneCommitRow
    from tests.integration.test_life_timeline import _login, _member_client

    start = local_minute_instant(DAY, 600, ZONE)
    now = start + timedelta(minutes=15)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(life_timeline, "datetime", Clock)
    async with session_scope() as session:
        plan = await ensure_day_plan(session, actor_id=ACTOR, plan_day=DAY, timezone=ZONE, now=NOW)
        parent = ScheduleSegmentRow(
            id="private-calendar-block", plan_id=plan.plan_id, actor_id=ACTOR,
            kind="leisure", title="私人安排", start_at=start, end_at=start + timedelta(hours=2),
            source_event_ids=["life_calendar", "intention:private-mall"], revision_created=plan.revision,
        )
        session.add(parent)
        await session.flush()

        def target(item, revision, next_layer):
            return RefineTarget(
                plan_id=plan.plan_id, plan_day=DAY, revision=revision,
                parent=CoarseSegment(item.id, item.layer, item.kind, item.title, item.start_at, item.end_at),
                window_start=item.start_at, window_end=item.end_at, child_layer=next_layer, actor_id=ACTOR,
            )

        hour_end = start + timedelta(hours=1)
        revision = await _commit_refinement(
            session, target=target(parent, plan.revision, "hour"),
            children=[RefineChild("hour", "leisure", "细化到小时", start, hour_end, None)], now=NOW,
        )
        hour = (await session.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.parent_id == parent.id,
        ))).one()
        await _commit_refinement(
            session, target=target(hour, revision, "minute"),
            children=[RefineChild("minute", "leisure", "细化到分钟", start, hour_end, None)], now=NOW,
        )
        leaf = (await session.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.parent_id == hour.id,
        ))).one()
        # Assert the production refinement path really does omit the direct marker;
        # the test must exercise the ancestor-only path, not direct filtering.
        assert leaf.source_event_ids == [f"refine:{hour.id}"]
        assert hour.source_event_ids == [f"refine:{parent.id}"]
        session.add_all([
            ActivityRow(
                id="private-refined-activity", actor_id=ACTOR, kind="leisure", state="running",
                started_at=start, origin="simulated", schedule_segment_id=leaf.id,
                source_event_ids=leaf.source_event_ids, visibility="subject_private",
            ),
            ActivityRow(
                id="ordinary-activity", actor_id=ACTOR, kind="reading", state="running",
                started_at=start + timedelta(minutes=5), origin="simulated", visibility="public",
            ),
            SceneCommitRow(
                actor_id=ACTOR, state="errand", activity_id="private-refined-activity",
                committed_at=start, valid_until=hour_end,
            ),
        ])
        await session.flush()
        assert await ActivityService(session, actor_id=ACTOR).resolve_schedule_choice(
            "private-refined-activity", segment_id=leaf.id, now=start,
            choice="simulate", simulation_action="固定安排",
        )

    async def get_timeline(client):
        response = await client.get(f"/v1/life/timeline?date={DAY}")
        assert response.status_code == 200, response.text
        return response.json()

    owner = await get_timeline(logged_in.client)
    assert {item["activity_id"] for item in owner["facts"]} == {"private-refined-activity", "ordinary-activity"}
    current = next(item for item in owner["facts"] if item["activity_id"] == "private-refined-activity")
    assert current["schedule_outcome"] == "simulating" and current["scene_valid_until"]

    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        view = await get_timeline(member)
    assert {item["activity_id"] for item in view["facts"]} == {"ordinary-activity"}
    assert view["facts"][0]["scene_valid_until"] is None
    assert view["hidden_fact_count"] == 0
    assert view["hidden_segment_count"] == 0
    assert not view["has_private_content"]
