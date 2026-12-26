"""切换时间轴前启动的模拟活动只在有效时段内占用注意力。"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ling import worker
from ling.api.routes.life_timeline import _load_facts
from ling.domains.activity import service as activity_service
from ling.domains.activity.service import ActivityService
from ling.domains.agenda.service import AgendaService
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, AgendaPlanRow, SceneCommitRow, SelfExperienceRow
from ling.kernel.group_focus import make_focused_readiness
from ling.kernel.ticket_availability import current_ticket_availability
from tests.integration.test_life_tick import _routine
from tests.integration.test_life_timeline import (
    ACTOR,
    DAY,
    TZ,
    _create_member,
    _insert_plan,
    _login,
    _member_client,
)
from tests.integration.test_schedule_execution import START

pytestmark = pytest.mark.w0_web
END = START + timedelta(minutes=3)


async def _tick(monkeypatch, now):
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    await worker.handle_life_tick({})


async def _legacy(logged_in, monkeypatch):
    await _routine(logged_in, wake=0, rest=1380)
    async with session_scope() as db:
        await AgendaService(db, actor_id=ACTOR).propose_plan(
            kind="reading", title="翻开新书", start_at=START - timedelta(minutes=1), end_at=END,
        )
    await _tick(monkeypatch, START)
    async with session_scope() as db:
        item, = await ActivityService(db, actor_id=ACTOR).scheduled()
        assert item.state == "running"
        return item


@pytest.mark.parametrize("paused", [True, False])
async def test_takeover_closes_legacy_once_without_facts(logged_in, monkeypatch, paused):
    item = await _legacy(logged_in, monkeypatch)
    if paused:
        async with session_scope() as db:
            await ActivityService(db, actor_id=ACTOR).transition(
                item.activity_id, "paused", checkpoint={"step": "折好书签"}, now=START,
            )
    await _insert_plan(DAY)
    await _tick(monkeypatch, END - timedelta(seconds=1))
    async with session_scope() as db:
        active, = await ActivityService(db, actor_id=ACTOR).scheduled()
        assert active.state == ("paused" if paused else "running")
        assert (await db.get_one(AgendaPlanRow, item.plan_id)).state == "active"
    await _tick(monkeypatch, END)
    await _tick(monkeypatch, END + timedelta(minutes=1))
    async with session_scope() as db:
        assert (await db.get_one(AgendaPlanRow, item.plan_id)).state == "skipped"
        assert not await ActivityService(db, actor_id=ACTOR).scheduled()
        final = await db.get_one(ActivityRow, item.activity_id)
        assert final.state == "paused" and final.completion_evidence is None
        assert final.checkpoint["closed_by"] == "schedule_window"
        if paused:
            assert final.checkpoint["step"] == "折好书签"
        assert not await db.scalar(select(SelfExperienceRow.id))
        assert not (await current_ticket_availability(db, ACTOR, now=END)).busy


@pytest.mark.parametrize("change", ["elapsed", "paused", "cancelled"])
async def test_existing_legacy_scene_rechecked_before_next_tick(logged_in, monkeypatch, change):
    item = await _legacy(logged_in, monkeypatch)
    await _insert_plan(DAY)
    async with session_scope() as db:
        # 旧版写入的通用场景期限可能长于活动本身。
        (await db.get_one(SceneCommitRow, ACTOR)).valid_until = END + timedelta(minutes=10)
        await db.flush()
        readiness = make_focused_readiness(
            session=db, window=SimpleNamespace(actor_id=ACTOR), timezone=TZ,
            policy=SimpleNamespace(quiet_start=(0, 0), quiet_end=(0, 0), rest_may_skip=True),
        )
        before = START + timedelta(seconds=30)
        assert (await current_ticket_availability(db, ACTOR, now=before)).busy
        assert not (await readiness(before)).can_look
        facts, _ = await _load_facts(
            db, actor_id=ACTOR, window_start=START, window_end=END + timedelta(hours=1),
            now=before, is_owner=True,
        )
        now = END if change == "elapsed" else START + timedelta(minutes=1)
        if change == "paused":
            await ActivityService(db, actor_id=ACTOR).transition(item.activity_id, "paused", now=now)
        elif change == "cancelled":
            await AgendaService(db, actor_id=ACTOR).cancel(item.plan_id)
        assert not (await current_ticket_availability(db, ACTOR, now=now)).busy
        assert (await readiness(now)).can_look
        assert (await PresenceService(db, actor_id=ACTOR).scene(now=now)).state == "unknown"
        assert facts[0].scene_valid_until == END
        stale, _ = await _load_facts(
            db, actor_id=ACTOR, window_start=START, window_end=END + timedelta(hours=1),
            now=now, is_owner=True,
        )
        assert all(fact.scene_valid_until is None and fact.evidence_kind == "clock_only" for fact in stale)


async def test_resume_requires_owner_and_a_live_legacy_window(logged_in, monkeypatch):
    item = await _legacy(logged_in, monkeypatch)
    await _insert_plan(DAY)
    async with session_scope() as db:
        assert (await db.get_one(SceneCommitRow, ACTOR)).valid_until == END
        await ActivityService(db, actor_id=ACTOR).transition(item.activity_id, "paused", now=START)

    now = START + timedelta(seconds=15)
    monkeypatch.setattr(activity_service, "utcnow", lambda: now)
    path = f"/v1/activity/{item.activity_id}/transition"
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        timeline = await member.get("/v1/life/timeline", params={"date": DAY.isoformat()})
        assert timeline.status_code == 200 and item.activity_id not in timeline.text
        denied = await member.post(
            path, json={"to_state": "running"}, headers={"Origin": logged_in.client.headers["Origin"]},
        )
        assert denied.status_code == 403
    resumed = await logged_in.client.post(path, json={"to_state": "running"})
    assert resumed.status_code == 200 and resumed.json()["state"] == "running"
    paused = await logged_in.client.post(path, json={"to_state": "paused"})
    assert paused.status_code == 200
    now = END
    refused = await logged_in.client.post(path, json={"to_state": "running"})
    assert refused.status_code == 409
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, item.activity_id)).state == "paused"


@pytest.mark.parametrize("takeover_before_sleep", [False, True])
async def test_sleep_crosses_legacy_deadline_without_losing_rest(logged_in, monkeypatch, takeover_before_sleep):
    item = await _legacy(logged_in, monkeypatch)
    asleep = START + timedelta(minutes=1)
    wake = END + timedelta(minutes=1)
    async with session_scope() as db:
        body = await PresenceService(db, actor_id=ACTOR)._row()
        body.body = {"mode": "sleep", "since": asleep.isoformat(), "until": wake.isoformat()}
    if takeover_before_sleep:
        await _insert_plan(DAY)
    await _tick(monkeypatch, asleep)
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, item.activity_id)).state == "paused"
    if not takeover_before_sleep:
        await _insert_plan(DAY)
    await _tick(monkeypatch, END)
    async with session_scope() as db:
        assert (await current_ticket_availability(db, ACTOR, now=END)).asleep
        assert (await db.get_one(AgendaPlanRow, item.plan_id)).state == "skipped"
        assert not await ActivityService(db, actor_id=ACTOR).scheduled()
    await _tick(monkeypatch, wake)
    async with session_scope() as db:
        assert not (await current_ticket_availability(db, ACTOR, now=wake)).busy
        assert not await db.scalar(select(SelfExperienceRow.id))


@pytest.mark.parametrize("takeover", [True, False])
@pytest.mark.parametrize(("origin", "state"), [("tool_receipt", "focus"), ("simulated", "chat")])
async def test_expiry_leaves_unrelated_scene_alone(logged_in, monkeypatch, takeover, origin, state):
    item = await _legacy(logged_in, monkeypatch)
    if takeover:
        await _insert_plan(DAY)
    async with session_scope() as db:
        key = None
        if origin == "tool_receipt":
            activity = ActivityService(db, actor_id=ACTOR)
            tool = await activity.propose(kind="writing", origin=origin, plan_id=item.plan_id, now=START)
            key = tool.activity_id
            await activity.transition(key, "running", now=END)
        await PresenceService(db, actor_id=ACTOR).commit_scene(state=state, origin=origin, activity_id=key, now=END)
    await _tick(monkeypatch, END)
    async with session_scope() as db:
        scene = await PresenceService(db, actor_id=ACTOR).scene(now=END)
        assert (scene.state, scene.origin, scene.activity_id) == (state, origin, key)
        if key:
            assert (await current_ticket_availability(db, ACTOR, now=END)).busy
