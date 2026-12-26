"""Actual PG source/grant/identity reads and isolated HTTP trial. Synthetic data only."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling.domains.agenda.service import AgendaService
from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.infra.db import session_scope
from ling.infra.models import AgendaPlanRow, Message, Persona, Subject, Window
from ling.kernel.disclosure import project, resolve_scope
from ling.ports.model import ModelChunk
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web
ACTOR = "actor_ling"
SECRET = "星桥商场和青柚见面"


async def _setup(env):
    async with session_scope() as s:
        if not await s.get(Persona, "persona_ling"):
            s.add(Persona(id="persona_ling", name="测试"))
        s.add(Subject(id="second", display_name="和本人同名"))
        for wid, sid, visibility in (("a", env.subject_id, "subject_private"),
                                     ("b", "second", "subject_private"),
                                     ("g", env.subject_id, "group_scope")):
            s.add(Window(id=wid, subject_id=sid, actor_id=ACTOR, persona_id="persona_ling",
                         visibility=visibility, channel="web"))
        now = datetime.now(UTC)
        plan = await AgendaService(s, actor_id=ACTOR).propose_plan(
            kind="other", title=SECRET, start_at=now + timedelta(hours=1),
            end_at=now + timedelta(hours=2), source_event_ids=["life_calendar"],
            commitment_level="confirmed",
        )
        row = await s.get(AgendaPlanRow, plan.plan_id)
        if hasattr(row, "calendar_title"):
            row.calendar_title, row.title = SECRET, "私人安排"
        return plan.plan_id, row.revision


async def _set(env, wid, ref, rev, level, expected=0):
    return await env.client.put(f"/v1/disclosure/{wid}/grant", json={
        "source_ref": ref, "source_revision": rev, "expected_revision": expected,
        "level": level, "expires_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
    })


async def _fields(env, wid, *, only=None):
    async with session_scope() as s:
        scope = await resolve_scope(s, actor=ACTOR, window=wid, owner=env.subject_id)
        return [field.text for field in (await project(s, scope, only=only)).fields]


async def test_exact_field_grants_revision_and_source_intersection(logged_in: TestEnv):
    env = logged_in
    key, rev = await _setup(env)
    ref = f"agenda_plan:{key}"
    assert await _fields(env, "a") == await _fields(env, "b") == []
    assert (await _set(env, "a", ref, rev, "detail")).status_code == 200
    assert (await _set(env, "b", ref, rev, "busy")).status_code == 200
    assert SECRET in "".join(await _fields(env, "a")) and "已约好" in "".join(await _fields(env, "a"))
    assert "有安排" in "".join(await _fields(env, "b")) and SECRET not in "".join(await _fields(env, "b"))
    assert (await _set(env, "g", ref, rev, "detail")).status_code == 409
    assert (await _set(env, "a", ref, rev, "none", expected=0)).status_code == 409
    assert (await _set(env, "b", ref, rev, "none", expected=1)).json() == {"revision": 2}
    assert await _fields(env, "b") == []
    async with session_scope() as s:
        row = await s.get(AgendaPlanRow, key)
        row.source_event_ids = ["life_calendar", "private-message:another-source"]
        row.revision += 1
    assert await _fields(env, "a") == []
    assert (await _set(env, "a", ref, rev + 1, "detail", expected=1)).status_code == 409


@pytest.mark.parametrize("interrupt", ["none", "revoke", "revise", "seal", "persona"])
async def test_trial_checks_again_after_model_before_only_response(logged_in: TestEnv, monkeypatch, interrupt):
    env = logged_in
    key, rev = await _setup(env)
    ref = f"agenda_plan:{key}"
    assert (await _set(env, "a", ref, rev, "detail")).status_code == 200
    url = "/v1/disclosure/a/trial"
    target = await env.client.get("/v1/disclosure/model")
    assert target.status_code == 200, target.text
    seen = []

    async def generate(cfg, *, messages, tools, allow_fallback, **kwargs):
        assert not tools and not allow_fallback
        seen.append(messages)
        yield ModelChunk(delta=SECRET), None
        if interrupt == "revoke":
            assert (await _set(env, "a", ref, rev, "none", expected=1)).status_code == 200
        elif interrupt == "revise":
            async with session_scope() as s:
                (await s.get(AgendaPlanRow, key)).revision += 1
        elif interrupt == "seal":
            async with session_scope() as s:
                await AwarenessService(s).set_mode(env.subject_id, IsolationMode.sealed)
        elif interrupt == "persona":
            async with session_scope() as s:
                (await s.get(Persona, "persona_ling")).revision += 1
        yield ModelChunk(done=True), None

    monkeypatch.setattr(env.app.state.router, "stream", generate)
    body = {"message": "以后有什么打算？", "approved_target": target.json()}
    response = await env.client.post(url, json=body)
    assert len(seen) == 1 and SECRET in str(seen[0])
    assert "你是 Ling" not in str(seen[0]) and "也可以只回复" in str(seen[0])
    if interrupt == "none":
        assert response.json()["reply"] == SECRET
    else:
        assert response.status_code == 409 and SECRET not in response.text
    assert response.headers.get("content-type", "").startswith("application/json")
    async with session_scope() as s:
        assert await s.scalar(select(func.count()).select_from(Message).where(Message.window_id == "a")) == 0


async def test_unknown_model_guess_never_expands_input(logged_in: TestEnv, monkeypatch):
    env = logged_in
    await _setup(env)
    target = (await env.client.get("/v1/disclosure/model")).json()
    requests = []

    async def generate(cfg, *, messages, **kwargs):
        requests.append(messages)
        yield ModelChunk(delta="（沉默）"), None

    monkeypatch.setattr(env.app.state.router, "stream", generate)
    url = "/v1/disclosure/a/trial"
    assert (await env.client.post(url, json={"message": "猜猜？", "approved_target": {
        **target, "model_id": "unknown",
    }})).status_code == 409
    assert not requests
    result = await env.client.post(url, json={"message": SECRET + "？", "approved_target": target})
    assert result.json()["reply"] == "（沉默）"
    assert SECRET not in str(requests[0][:-1]) and "[]" in requests[0][-2].content


@pytest.mark.parametrize("private_source", ["parent", "step"])
async def test_private_calendar_ancestor_cannot_become_public_scene_or_memory(logged_in, private_source):
    from ling.domains.activity.service import ActivityService
    from ling.domains.agenda.timeline import plan_day_for
    from ling.domains.presence.service import PresenceService
    from ling.infra.models import ActivityRow, ScheduleSegmentRow
    from ling.kernel.self_view import SelfViewBuilder
    from tests.integration.test_life_timeline import _insert_plan, _insert_segment
    from tests.integration.test_self_timeline import _completed_activity

    env = logged_in
    moment = datetime.now(UTC)
    plan = await _insert_plan(plan_day_for(moment, "Asia/Shanghai"))
    top = await _insert_segment(plan, start_at=moment, end_at=moment + timedelta(hours=2),
                                title="不可披露的约定", is_leaf=False)
    leaf = await _insert_segment(plan, start_at=moment, end_at=moment + timedelta(hours=1),
                                 title="泛化后的子段", parent_id=top, layer="hour")
    await _insert_segment(plan, start_at=moment + timedelta(hours=1), end_at=moment + timedelta(hours=2),
                          title="无关的私人安排", parent_id=top, layer="hour", refs=("life_calendar",))
    # Completed evidence is intentionally public; that flag is NOT the source permission.
    act = await _completed_activity(env, evidence="回家后收起伞", visibility="public")
    async with session_scope() as s:
        row = await s.get(ActivityRow, act)
        presence = PresenceService(s, actor_id=ACTOR)
        await presence.commit_scene(state="errand", activity_id=act, source_event_ids=["schedule_segment:" + leaf])
        assert (await presence.scene()).expired  # A completed receipt cannot establish a current scene.
        service = ActivityService(s, actor_id=ACTOR)
        refs = ["schedule_segment:" + top]
        started = await service.start_for_segment(
            segment_id=top, kind="errand", source_event_ids=refs, offer_only=True, now=moment,
        )
        current = started.activity.activity_id
        assert await service.resolve_schedule_choice(
            current, segment_id=top, choice="simulate", now=moment, step_ids=(leaf,),
            simulation_action="整理伞架",
        )
        await presence.commit_scene(state="errand", activity_id=current, source_event_ids=refs)
        row.schedule_segment_id = leaf

    async def fragments():
        async with session_scope() as s:
            subjects = ((env.subject_id, False), ("another-subject", False), ("another-subject", True))
            return [await SelfViewBuilder(s, actor_id=ACTOR, subject_id=subject, window_id="w",
                                          is_group=group).build() for subject, group in subjects]

    before = await fragments()
    assert all("scene" in v.sources() for v in before)
    assert all("self_timeline" in v.sources() for v in before[:2])
    async with session_scope() as s:
        hidden = top if private_source == "parent" else leaf
        (await s.get(ScheduleSegmentRow, hidden)).source_event_ids = ["life_calendar"]
    after = await fragments()
    for view in after:
        assert "scene" not in view.sources() and "self_timeline" not in view.sources()
        assert "外面办事" not in view.render()
