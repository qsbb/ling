"""成员的活动、总览和时间轴须遵守同一份日历与步骤权限。"""

from datetime import timedelta

import pytest

from ling.domains.activity.service import ActivityService
from ling.domains.presence import service as presence
from ling.infra.db import session_scope
from ling.infra.models import utcnow
from tests.integration.test_life_calendar import _body, _create
from tests.integration.test_life_timeline import (
    ACTOR,
    DAY,
    _at,
    _core,
    _create_member,
    _freeze_dashboard,
    _insert_plan,
    _insert_segment,
    _login,
    _member_client,
)

pytestmark = pytest.mark.w0_web


async def _activity(client):
    response = await client.get("/v1/activity")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("private", [
    {"refs": ("life_calendar",)},
    {"refs": ("life_calendar",), "is_leaf": False},
    {"visibility": "actor_private"},
    {"visibility": "subject_private"},
    {"refs": ("agenda_fact:authored:gone",)},
    {"status": "superseded"},
])
async def test_member_activity_follows_the_step_it_used(logged_in, monkeypatch, private):
    now = _at(DAY, 10, 15)
    _freeze_dashboard(monkeypatch, now)
    monkeypatch.setattr(presence, "utcnow", lambda: now)
    await _create_member()
    plan = await _insert_plan(DAY)
    parent = await _insert_segment(
        plan, start_at=_at(DAY, 9), end_at=_at(DAY, 11), title="上午", is_leaf=False,
    )
    hidden = await _insert_segment(
        plan, start_at=_at(DAY, 9), end_at=_at(DAY, 10), title="内部事项",
        layer="hour", parent_id=parent, **private,
    )
    if not private.get("is_leaf", True):
        hidden = await _insert_segment(
            plan, start_at=_at(DAY, 9), end_at=_at(DAY, 9, 30), title="细化步骤",
            layer="minute", parent_id=hidden, refs=(f"refine:{hidden}",),
        )
    public = await _insert_segment(
        plan, start_at=_at(DAY, 10), end_at=_at(DAY, 11), title="公开事项",
        layer="hour", parent_id=parent, visibility="public",
    )
    async with session_scope() as db:
        service = ActivityService(db, actor_id=ACTOR)
        visible = await service.propose(
            kind="read", origin="tool_receipt", visibility="public", schedule_segment_id=public, now=now,
        )
        await service.transition(visible.activity_id, "running", now=now)
        item = await service.propose(
            kind="work", origin="tool_receipt", visibility="public", schedule_segment_id=parent,
            source_event_ids=[f"schedule_step:{hidden}"], now=now,
        )
        await service.transition(item.activity_id, "running", checkpoint={"goal": "内部事项"}, now=now)
        await service.observe(item.activity_id, receipt_ref="tool:1", at=now, foreground=True)
        await presence.PresenceService(db, actor_id=ACTOR).commit_scene(
            state="focus", activity_id=item.activity_id, origin="tool_receipt", now=now,
        )

    if "agenda_fact:authored:gone" not in private.get("refs", ()):
        owner = await _activity(logged_in.client)
        assert owner["current"]["activity_id"] == item.activity_id
        assert "内部事项" in str(owner["history"])
        assert (await _core(logged_in.client))["presence"]["data"]["scene"]["state"] == "focus"

    async with _member_client(logged_in) as client:
        await _login(client)
        timeline = await client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
        assert timeline.status_code == 200, timeline.text
        assert [fact["activity_id"] for fact in timeline.json()["facts"]] == [visible.activity_id]
        member = await _activity(client)
        assert member["current"] is None
        assert [row["activity_id"] for row in member["history"]] == [visible.activity_id]
        core = await _core(client)
        assert core["activity"]["status"] == "empty"
        assert core["presence"]["data"]["scene"]["state"] == "unknown"

        async with session_scope() as db:
            await ActivityService(db, actor_id=ACTOR).observe(
                visible.activity_id, receipt_ref="tool:next", at=now, foreground=True,
            )
            await presence.PresenceService(db, actor_id=ACTOR).commit_scene(
                state="focus", activity_id=visible.activity_id, origin="tool_receipt", now=now,
            )
        assert (await _activity(client))["current"]["activity_id"] == visible.activity_id
        core = await _core(client)
        assert core["activity"]["data"]["activity_id"] == visible.activity_id
        assert core["presence"]["data"]["scene"]["state"] == "focus"


async def test_private_calendar_history_does_not_displace_public_tool(logged_in):
    await _create_member()
    now = utcnow()
    day = now.date() + timedelta(days=2)
    appointment = await _create(logged_in.client, _body(
        "appointment", "内部会谈", start=day, end=day, start_minute=600, end_minute=630,
    ))
    async with session_scope() as db:
        service = ActivityService(db, actor_id=ACTOR)
        item = await service.propose(kind="livestream", origin="tool_receipt", visibility="public", now=now)
        await service.transition(item.activity_id, "running", now=now)
        await service.observe(item.activity_id, receipt_ref="tool:2", at=now, foreground=True)
        for n in range(10):
            await service.propose(
                kind="work", visibility="public", plan_id=appointment if n % 2 else None,
                source_event_ids=[] if n % 2 else ["life_calendar"],
                now=now + timedelta(minutes=n + 1),
            )
    async with _member_client(logged_in) as client:
        await _login(client)
        member = await _activity(client)
        assert member["current"]["activity_id"] == item.activity_id
        assert [row["activity_id"] for row in member["history"]] == [item.activity_id]
        assert (await _core(client))["activity"]["data"]["activity_id"] == item.activity_id
