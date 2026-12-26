"""实际睡眠只来自角色亲历的时间段，安排与执行分开读。"""

from datetime import date, datetime, timedelta

import pytest

from ling.api.routes import dashboard, life_timeline
from ling.domains.presence.outcomes import Proposal, Result
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, BodyEpisode, PresenceState, ScheduleSegmentRow
from tests.integration.test_body_coordination import DONE, body
from tests.integration.test_life_timeline import (
    ACTOR,
    _at,
    _core,
    _create_member,
    _freeze_dashboard,
    _insert_activity,
    _insert_plan,
    _insert_segment,
    _login,
    _member_client,
)

pytestmark = pytest.mark.w0_web
DAY = date(2030, 1, 7)
TOMORROW = DAY + timedelta(days=1)


def freeze(monkeypatch, now):
    _freeze_dashboard(monkeypatch, now)
    monkeypatch.setattr(life_timeline, "datetime", dashboard.datetime)


async def timeline(client, day=DAY):
    response = await client.get("/v1/life/timeline", params={"date": day.isoformat()})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["state"] != "unavailable"
    return {item["segment_id"]: item for item in data["segments"]}


async def outline(client):
    return {item["segment_id"]: item for item in (await _core(client))["today_outline"]["data"]["items"]}


async def body_version(client):
    response = await client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    assert response.status_code == 200 and response.json()["state"] != "unavailable"
    return response.json()["body_generation"]


async def night(plan, start, end, **extra):
    return await _insert_segment(
        plan, start_at=start, end_at=end, title="预计休息", anchor_kind="sleep",
        is_leaf=False, **extra,
    )


async def record(env, segment, now, *, key="slept", kind="sleep", minutes=45, activity=None,
                 outcome="done", generation=0):
    async with session_scope() as db:
        event = await body(db, env).record(
            key=key, now=now, generation=generation, segment_id=segment, activity_id=activity,
            proposal=Proposal(action="body", kind=kind, movement="关上门躺下来", minutes=minutes),
            result=Result.model_validate({**DONE, "outcome": outcome}),
        )
        assert event is not None


def times(item):
    return [
        (p["kind"], datetime.fromisoformat(p["started_at"]),
         datetime.fromisoformat(p["ended_at"]) if p["ended_at"] else None,
         datetime.fromisoformat(p["valid_until"]) if p["valid_until"] else None,
         p["interrupted"])
        for p in item["rest_periods"]
    ]


async def test_sleep_changes_from_plan_to_record_and_early_waking(logged_in, monkeypatch):
    client = logged_in.client
    plan = await _insert_plan(DAY)
    bed = await night(plan, _at(DAY, 21), _at(DAY, 23))
    future = await night(plan, _at(DAY, 23), _at(TOMORROW, 0))
    freeze(monkeypatch, _at(DAY, 20))
    assert await body_version(client) == 0
    for read in (timeline, outline):
        item = (await read(client))[bed]
        assert item["title"] == "预计休息" and item["anchor_kind"] == "sleep"
        assert item["source"] == "model"
        assert times(item) == []

    start = _at(DAY, 21, 18)
    await record(logged_in, bed, start)
    freeze(monkeypatch, start)
    assert await body_version(client) == 1
    for read in (timeline, outline):
        items = await read(client)
        assert items[bed]["title"] == "休息时段" and items[future]["title"] == "预计休息"
        assert times(items[bed]) == [("sleep", start, None, _at(DAY, 22, 3), False)]
        assert "关上门" not in str(items) and "slept" not in str(items)

    end = _at(DAY, 21, 42)
    async with session_scope() as db:
        assert await body(db, logged_in).interrupt(end, 1)
    freeze(monkeypatch, end)
    assert await body_version(client) == 2
    for read in (timeline, outline):
        assert times((await read(client))[bed]) == [("sleep", start, end, None, True)]
    await record(logged_in, bed, _at(DAY, 21, 50), key="rested", kind="rest", minutes=20, generation=2)
    freeze(monkeypatch, _at(DAY, 22, 10))
    assert times((await timeline(client))[bed]) == [
        ("sleep", start, end, None, True), ("rest", _at(DAY, 21, 50), _at(DAY, 22, 10), None, False),
    ]


async def test_wake_during_read_does_not_pair_an_old_clock_with_a_new_body(logged_in, monkeypatch):
    start, end = _at(DAY, 21, 20), _at(DAY, 21, 42)
    bed = await night(await _insert_plan(DAY), _at(DAY, 21), _at(DAY, 23))
    await record(logged_in, bed, start)
    freeze(monkeypatch, start)
    original = life_timeline.owner_subject_id

    async def wake_while_reading(session):
        monkeypatch.setattr(life_timeline, "owner_subject_id", original)
        owner = await original(session)
        async with session_scope() as db:
            assert await body(db, logged_in).interrupt(end, 1)
        freeze(monkeypatch, end)
        return owner

    monkeypatch.setattr(life_timeline, "owner_subject_id", wake_while_reading)
    response = await logged_in.client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
    data = response.json()
    assert data["body_generation"] == 2
    item, = data["segments"]
    assert times(item) == [("sleep", start, end, None, True)]


async def test_elapsed_anchors_do_not_certify_sleep_or_rewrite_free_text(logged_in, monkeypatch):
    plan = await _insert_plan(DAY)
    bed = await night(plan, _at(DAY, 12), _at(DAY, 14))
    title = "预计休息区域的平面图"
    draft = await _insert_segment(plan, start_at=_at(DAY, 10), end_at=_at(DAY, 11), title=title)
    await record(logged_in, bed, _at(DAY, 12), outcome="blocked")
    for now in (_at(DAY, 12), _at(DAY, 14), _at(TOMORROW, 10)):
        freeze(monkeypatch, now)
        items = await timeline(logged_in.client)
        assert items[bed]["title"] == "休息时段" and times(items[bed]) == []
        assert items[draft]["title"] == title and not times(items[draft])


async def test_authored_sleep_title_keeps_its_original_words_on_both_views(logged_in, monkeypatch):
    bed = await night(await _insert_plan(DAY), _at(DAY, 21), _at(DAY, 22))
    async with session_scope() as db:
        (await db.get_one(ScheduleSegmentRow, bed)).source = "user"
    freeze(monkeypatch, _at(DAY, 21, 20))
    for read in (timeline, outline):
        item = (await read(logged_in.client))[bed]
        assert item["title"] == "预计休息" and item["source"] == "user"
        assert not times(item)


async def test_sleep_across_touching_midnight_keeps_original_times(logged_in, monkeypatch):
    start, midnight = _at(DAY, 23, 47), _at(TOMORROW, 0)
    first = await night(await _insert_plan(DAY), _at(DAY, 23), midnight)
    other = await _insert_plan(TOMORROW)
    second = await night(other, midnight, _at(TOMORROW, 7))
    later = await night(other, _at(TOMORROW, 7), _at(TOMORROW, 8))
    await record(logged_in, first, start, minutes=410)
    freeze(monkeypatch, start)
    assert times((await timeline(logged_in.client, TOMORROW))[second]) == []
    freeze(monkeypatch, midnight)
    for day, key in ((DAY, first), (TOMORROW, second)):
        item = (await timeline(logged_in.client, day))[key]
        assert times(item) == [("sleep", start, None, _at(TOMORROW, 6, 37), False)]
    assert times((await outline(logged_in.client))[second]) == times(item)
    freeze(monkeypatch, _at(TOMORROW, 9))
    items = await timeline(logged_in.client, TOMORROW)
    assert times(items[second]) == [("sleep", start, _at(TOMORROW, 6, 37), None, False)]
    assert not times(items[later])
    async with session_scope() as db:
        (await db.get_one(ScheduleSegmentRow, first)).status = "superseded"
    assert not times((await timeline(logged_in.client, TOMORROW))[second])


async def test_short_break_uses_the_linked_activity_only(logged_in, monkeypatch):
    start = _at(DAY, 10, 20)
    plan = await _insert_plan(DAY)
    seg = await _insert_segment(plan, start_at=_at(DAY, 10), end_at=_at(DAY, 12), title="整理书架")
    aid = await _insert_activity(started_at=_at(DAY, 10))
    async with session_scope() as db:
        (await db.get_one(ActivityRow, aid)).schedule_segment_id = seg
    await record(logged_in, seg, start, kind="rest", activity=aid, minutes=5)
    freeze(monkeypatch, _at(DAY, 11))
    for read in (timeline, outline):
        item = (await read(logged_in.client))[seg]
        assert item["title"] == "整理书架"
        assert times(item) == [("rest", start, _at(DAY, 10, 25), None, False)]
        # Only the full timeline also contains the corresponding activity.
        assert item["rest_periods"][0].get("activity_id") == (aid if read is timeline else None)
    async with session_scope() as db:
        (await db.get_one(ActivityRow, aid)).schedule_segment_id = None
    assert not times((await timeline(logged_in.client))[seg])


async def test_meal_keeps_actual_drinking_and_partial_food_separate_from_the_plan(logged_in, monkeypatch):
    from ling.domains.activity.service import ActivityService

    start, end = _at(DAY, 8), _at(DAY, 9)
    seg = await _insert_segment(
        await _insert_plan(DAY), start_at=start, end_at=end, title="打算吃早餐和喝水", visibility="public",
    )
    aid = await _insert_activity(started_at=start)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        row.kind, row.visibility, row.schedule_segment_id = "meal", "public", seg
        (await db.get_one(ScheduleSegmentRow, seg)).kind = "meal"

    async def action(kind, minute, outcome, portion):
        async with session_scope() as db:
            actor = body(db, logged_in)
            now = _at(DAY, 8, minute)
            assert await actor.record(
                key=kind, now=now, generation=(await actor.view(now))["generation"], segment_id=seg, activity_id=aid,
                proposal=Proposal(action="body", kind=kind, movement="私下动作"),
                result=Result.model_validate({**DONE, "outcome": outcome, "portion": portion}),
            )

    async def fact(client):
        response = await client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
        assert response.status_code == 200 and "私下动作" not in response.text
        return next(f for f in response.json()["facts"] if f["activity_id"] == aid)

    await action("drink", 5, "done", 100)
    freeze(monkeypatch, _at(DAY, 8, 6))
    first = await fact(logged_in.client)
    assert first["kind"] == "meal" and first["schedule_outcome"] == "simulating"
    water, = first["body_actions"]
    assert first["simulation_name"] == "日常活动" and water["description"] == "喝了水"
    assert datetime.fromisoformat(water["occurred_at"]) == _at(DAY, 8, 5)

    await action("eat", 8, "partial", 40)
    async with session_scope() as db:
        assert await ActivityService(db, actor_id=ACTOR).advance_simulation(seg, now=end, active=False)
    freeze(monkeypatch, end)
    final = await fact(logged_in.client)
    assert final["schedule_outcome"] == "simulated"
    assert [a["description"] for a in final["body_actions"]] == ["喝了水", "吃了一部分"]

    async def history(client):
        response = await client.get("/v1/activity")
        assert response.status_code == 200
        return next(a for a in response.json()["history"] if a["activity_id"] == aid)

    private = await history(logged_in.client)
    assert private["simulation_name"] == "日常活动"
    assert "吃了一部分" in private["completion_evidence"]
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        shared = await fact(member)
        assert shared["body_actions"] == [] and shared["simulation_name"] == "日常活动"
        public = await history(member)
        assert public["simulation_name"] == "日常活动"
        assert public["state"] == "completed" and public["schedule_outcome"] == "simulated"
        assert not public["completion_evidence"]
        assert all(word not in str(public) for word in ("喝了水", "吃了一部分", "私下动作"))
    async with session_scope() as db:
        actor = body(db, logged_in)
        assert await actor.correct(end, (await actor.view(end))["generation"], "eat", interpretation_only=False)
    assert (await fact(logged_in.client))["body_actions"] == [water]
    async with session_scope() as db:
        actor = body(db, logged_in)
        assert await actor.correct(end, (await actor.view(end))["generation"], "drink", interpretation_only=False)
    withdrawn = await fact(logged_in.client)
    assert not withdrawn["body_actions"] and withdrawn["schedule_outcome"] == "unverified"


@pytest.mark.parametrize("state", ["paused", "cancelled", "failed"])
async def test_stopping_an_activity_preserves_an_earlier_drink_until_withdrawn(logged_in, monkeypatch, state):
    from ling.domains.activity.service import ActivityService

    start, sip, stop = _at(DAY, 9), _at(DAY, 9, 3), _at(DAY, 9, 5)
    seg = await _insert_segment(
        await _insert_plan(DAY), start_at=start, end_at=_at(DAY, 10), title="打算整理房间", visibility="public",
    )
    aid = await _insert_activity(started_at=start)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        row.visibility, row.schedule_segment_id = "public", seg
        await db.flush()
        actor = body(db, logged_in)
        assert await actor.record(
            key="sip", now=sip, generation=(await actor.view(sip))["generation"], segment_id=seg, activity_id=aid,
            proposal=Proposal(action="body", kind="drink", movement="拿起水杯"),
            result=Result.model_validate({**DONE, "portion": 100}),
        )
        await ActivityService(db, actor_id=ACTOR).transition(aid, state, now=stop)
    freeze(monkeypatch, stop)

    async def facts(client):
        response = await client.get("/v1/life/timeline", params={"date": DAY.isoformat()})
        assert response.status_code == 200 and "拿起水杯" not in response.text
        fact, = response.json()["facts"]
        assert fact["activity_id"] == aid and fact["state"] == state
        assert fact["schedule_outcome"] == "unverified" and fact["scene_valid_until"] is None
        return fact["body_actions"]

    drink, = await facts(logged_in.client)
    assert drink["description"] == "喝了水" and datetime.fromisoformat(drink["occurred_at"]) == sip
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        assert not await facts(member)
    async with session_scope() as db:
        actor = body(db, logged_in)
        assert await actor.correct(stop, (await actor.view(stop))["generation"], "sip", interpretation_only=False)
    assert not await facts(logged_in.client)


async def test_action_belongs_to_its_display_day_even_if_the_schedule_crosses_midnight(logged_in, monkeypatch):
    from ling.domains.activity.service import ActivityService
    from ling.settings.user_preferences import save_user_timezone

    start, end = _at(DAY, 7, 50), _at(DAY, 8, 10)
    seg = await _insert_segment(await _insert_plan(DAY), start_at=start, end_at=end, title="收拾行李")
    aid = await _insert_activity(started_at=start)
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=logged_in.subject_id, raw="UTC")
        (await db.get_one(ActivityRow, aid)).schedule_segment_id = seg
    await record(logged_in, seg, _at(DAY, 7, 55), activity=aid, key="earlier", kind="prepare")
    await record(logged_in, seg, _at(DAY, 8, 5), activity=aid, key="later", kind="voice")
    async with session_scope() as db:
        assert await ActivityService(db, actor_id=ACTOR).advance_simulation(seg, now=end, active=False)
    freeze(monkeypatch, end)
    for display_day, expected in [(DAY - timedelta(days=1), _at(DAY, 7, 55)), (DAY, _at(DAY, 8, 5))]:
        response = await logged_in.client.get("/v1/life/timeline", params={"date": display_day.isoformat()})
        data = response.json()
        assert data["display_timezone"] == "UTC"
        fact, = data["facts"]
        action, = fact["body_actions"]
        assert datetime.fromisoformat(action["occurred_at"]) == expected


async def test_unverified_or_private_body_is_never_projected(logged_in, monkeypatch):
    start = _at(DAY, 21, 30)
    bed = await night(await _insert_plan(DAY), _at(DAY, 21), _at(DAY, 23))
    await record(logged_in, bed, start)
    freeze(monkeypatch, start)
    assert times((await timeline(logged_in.client))[bed])
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        assert await body_version(member) is None
        for read in (timeline, outline):
            assert not times((await read(member))[bed])
    async with session_scope() as db:
        row = await db.get_one(PresenceState, ACTOR)
        row.body = {**row.body, "episode": "lost"}
    assert not times((await timeline(logged_in.client))[bed])
    freeze(monkeypatch, _at(DAY, 23))
    for attr, value in (("persona_id", "another"), ("actor_id", "other"),
                        ("invalidated_at", start), ("result", {"outcome": "blocked"})):
        async with session_scope() as db:
            event = await db.get_one(BodyEpisode, "slept")
            old = getattr(event, attr)
            setattr(event, attr, value)
        assert not times((await timeline(logged_in.client))[bed])
        async with session_scope() as db:
            setattr(await db.get_one(BodyEpisode, "slept"), attr, old)


async def test_previous_nights_withdrawn_source_does_not_expose_a_rest_after_midnight(logged_in, monkeypatch):
    from ling.infra.agenda_source_refs import current_authored_references
    from ling.infra.models import AgendaObservationItemRow

    start, midnight = _at(DAY, 23, 55), _at(TOMORROW, 0)
    async with session_scope() as db:
        fact = AgendaObservationItemRow(
            actor_id=ACTOR, key="quiet_night", content={"text": "今晚住在林间小屋"}, valid_until=midnight,
        )
        db.add(fact)
        await db.flush()
        ref, = await current_authored_references(db, ACTOR, start)
    first = await night(await _insert_plan(DAY), _at(DAY, 23), midnight, refs=(ref,))
    second = await night(await _insert_plan(TOMORROW), midnight, _at(TOMORROW, 7))
    await record(logged_in, first, start)
    freeze(monkeypatch, start)
    assert times((await timeline(logged_in.client))[first])
    freeze(monkeypatch, midnight)
    assert not times((await timeline(logged_in.client))[first])
    assert not times((await timeline(logged_in.client, TOMORROW))[second])
    assert not times((await outline(logged_in.client))[second])
