"""Exercise the worker, life model, work model, owner UI and simulated time together."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.presence import service as presence
from ling.domains.presence.body import Body
from ling.domains.presence.outcomes import Proposal, Result
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    BodyEpisode,
    OutboxEvent,
    SceneCommitRow,
    ScheduleSegmentRow,
    Turn,
    utcnow,
)
from ling.kernel.independent_activity import consider
from ling.kernel.ticket_availability import current_ticket_availability
from ling.ports.config import LifePolicy
from ling.settings.user_preferences import save_user_timezone
from tests.integration import test_phone_schedule_fallback as phone
from tests.integration.test_life_timeline import DAY, _at, _core
from tests.integration.test_solitude import _start
from tests.integration.test_work import Model, advance, get, post

pytestmark = pytest.mark.w0_web
PATH = "/v1/life/body"
DONE = {"subject": "self", "recipient": "self", "outcome": "done"}
WRIST = dict(action="body", kind="practice", movement="钩针编织", region="右腕", method="粗柄")


async def state(env):
    response = await env.client.get(PATH)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    return response.json()


async def change(env, action, generation=0, *, status=200, **extra):
    response = await env.client.post(
        PATH,
        headers={"Origin": "http://testserver"},
        json=dict(action=action, generation=generation, **extra),
    )
    assert response.status_code == status, response.text
    return response.json()


async def start(env, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    await phone._seed_ready_segment(kind="rest", title="钩针编织")
    await worker.handle_life_tick({})
    async with session_scope() as db:
        return await db.scalar(
            select(ActivityRow.id).where(ActivityRow.schedule_segment_id == "seg_qa_now")
        )


async def bedtime(env):
    now = utcnow()
    async with session_scope() as db:
        prev = await db.get_one(ScheduleSegmentRow, "seg_qa_now")
        prev.end_at = now - timedelta(seconds=1)
        db.add(
            ScheduleSegmentRow(
                id="seg_bed",
                plan_id=prev.plan_id,
                actor_id=env.settings.actor_id,
                parent_id=None,
                parent_key="",
                layer="block",
                kind="sleep",
                anchor_kind="sleep",
                title="就寝",
                start_at=prev.end_at,
                end_at=now + timedelta(hours=2),
                commitment_level="confirmed",
                status="current",
                is_leaf=True,
                revision_created=prev.revision_created,
                source="rule",
            )
        )
    await worker.handle_life_tick({})
    await worker.handle_life_tick({})
    async with session_scope() as db:
        return (
            (await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "life.bedtime")))
            .one()
            .payload
        )


def body(db, env):
    return Body(db, env.settings.actor_id, env.settings.persona_id, LifePolicy())


async def record(env, aid, key, choice, result, when, generation=0):
    from ling.domains.activity.service import ActivityService

    async with session_scope() as db:
        activity = await db.get(ActivityRow, aid, with_for_update=True)
        if activity and activity.state == "proposed":
            await ActivityService(db, actor_id=env.settings.actor_id).transition(aid, "running", now=when)
        return await body(db, env).record(
            key=key,
            now=when,
            generation=generation,
            segment_id=activity.schedule_segment_id if activity else "seg_qa_now",
            activity_id=aid,
            proposal=Proposal.model_validate(choice),
            result=Result.model_validate(result),
        )


async def next_opportunity():
    """The earlier drink is a separate action. Its remaining serving survives a new slot."""
    from tests.integration.test_activity_boundaries import _insert_segment

    now = utcnow()
    async with session_scope() as db:
        first = await db.get_one(ScheduleSegmentRow, "seg_qa_now")
        end, first.end_at = first.end_at, now
        plan = first.plan_id
    key = await _insert_segment(plan, start_at=now, end_at=end, title="稍后继续喝水", kind="rest")
    await worker.handle_life_tick({})
    async with session_scope() as db:
        return await db.scalar(select(ActivityRow.id).where(ActivityRow.schedule_segment_id == key))


async def test_partial_replay_resume_and_correction(logged_in, monkeypatch):
    env = logged_in
    aid = await start(env, monkeypatch)
    choice = dict(action="body", kind="eat", movement="吃午饭", meal="lunch")
    assert (await state(env))["satiety"] == 70
    model = Model(choice, {**DONE, "outcome": "partial", "portion": 40})
    for _ in range(2):
        await consider(env.settings, model, source_activity_id=aid, now=utcnow())
    view = await state(env)
    assert len(model.inputs) == 2
    assert view["satiety"] == 82
    (first,) = view["events"]
    assert first["remaining"] == 60
    resume = {**choice, "resume": first["id"]}
    when = utcnow()
    await asyncio.gather(
        *(record(env, aid, "same", resume, {**DONE, "portion": 60}, when) for _ in range(2))
    )
    assert not await record(env, aid, "again", resume, {**DONE, "portion": 60}, utcnow())
    view = await state(env)
    assert view["satiety"] == 100 and len(view["events"]) == 2
    view = await change(env, "withdraw", event="same")
    assert view["satiety"] == 82 and view["events"][0]["remaining"] == 60
    await change(env, "withdraw", event=first["id"], status=409)
    view = await change(env, "withdraw", generation=1, event=first["id"])
    assert view["satiety"] == 70 and not view["events"]


@pytest.mark.parametrize(("resume", "amount"), [("", 100), ("cup", 40)])
async def test_new_drink_or_remainder_uses_the_selected_serving(logged_in, monkeypatch, resume, amount):
    env = logged_in
    aid = await start(env, monkeypatch)
    drink = dict(action="body", kind="drink", movement="喝水")
    assert await record(env, aid, "cup", drink, {**DONE, "outcome": "partial", "portion": 60}, utcnow())
    before = await state(env)
    choice = {**drink, "resume": resume}
    for outcome, portion in (("done", 0), ("partial", amount), ("done", amount - 1)):
        assert not await record(
            env, aid, "invalid", choice, {**DONE, "outcome": outcome, "portion": portion}, utcnow(),
        )
    unchanged = await state(env)
    assert unchanged["events"] == before["events"] and unchanged["water"] == before["water"]
    aid = await next_opportunity()
    model = Model(choice, {**DONE, "portion": amount})
    await consider(env.settings, model, source_activity_id=aid, now=utcnow())
    simulation = model.inputs[-1]
    assert simulation["尝试的动作"]["resume"] == resume
    assert simulation["自己的模拟身体"]["events"][0]["remaining"] == 40
    assert simulation["本次开始时的余量（整份百分比）"] == amount
    after = await state(env)
    report, old = after["events"]
    assert report["portion"] == amount and report["remaining"] == 0
    assert old["remaining"] == (0 if resume else 40)
    assert after["water"] == min(100, before["water"] + amount / 4)


async def test_the_last_sip_cannot_be_charged_twice_while_the_model_runs(logged_in, monkeypatch):
    env = logged_in
    aid = await start(env, monkeypatch)
    drink = dict(action="body", kind="drink", movement="喝水")
    assert await record(env, aid, "cup", drink, {**DONE, "outcome": "partial", "portion": 99}, utcnow())
    aid = await next_opportunity()
    choice = {**drink, "resume": "cup"}
    last = {**DONE, "portion": 1}

    async def finish():
        assert await record(env, aid, "last", choice, last, utcnow())
        return last

    model = Model(choice, finish)
    await consider(env.settings, model, source_activity_id=aid, now=utcnow())
    assert model.inputs[-1]["本次开始时的余量（整份百分比）"] == 1
    assert "1 至 0" not in model.rules[-1]
    view = await state(env)
    assert [(item["id"], item["remaining"]) for item in view["events"]] == [("last", 0), ("cup", 0)]
    assert view["water"] == 95


async def test_separate_action_subject_capability_and_experience(logged_in, monkeypatch):
    env = logged_in
    aid = await start(env, monkeypatch)
    for i, (kind, result) in enumerate(
        [
            ("prepare", DONE),
            ("eat", {**DONE, "recipient": "other", "portion": 100}),
            ("drink", {**DONE, "subject": "other"}),
            ("voice", {**DONE, "outcome": "blocked"}),
        ]
    ):
        await record(
            env,
            aid,
            str(i),
            dict(action="body", kind=kind, movement="准备或尝试"),
            result,
            utcnow(),
        )
    assert (await state(env))["satiety"] == (await state(env))["water"] == 70
    await record(
        env,
        aid,
        "water",
        dict(action="body", kind="drink", movement="喝水"),
        {**DONE, "portion": 100},
        utcnow(),
    )
    assert (await state(env))["water"] == 95
    await change(env, "profile", profile={"voice": False, "food": False, "traits": "靠光充能"})
    await record(env, aid, "muted", {**WRIST, "kind": "voice"}, DONE, utcnow(), 1)
    view = await state(env)
    assert view["satiety"] is None
    assert view["events"][0]["outcome"] == "blocked"
    assert not await record(env, "wrong", "wrong", WRIST, DONE, utcnow(), 1)


@pytest.mark.parametrize("hour", [0, 14])
async def test_noticed_condition_and_tomorrow(logged_in, monkeypatch, hour):
    env = logged_in
    # At 00:30 in Shanghai the UTC date still belongs to the previous day.
    now = _at(DAY, hour, 30)
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=env.subject_id, raw=phone.TZ)
    monkeypatch.setattr(phone, "_today", lambda: now)
    monkeypatch.setattr(presence, "utcnow", lambda: now)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    aid = await start(env, monkeypatch)
    await record(
        env,
        aid,
        "first",
        WRIST,
        {
            **DONE,
            "sensation": "右手放松了",
            "condition": "钩针编织",
            "delay_minutes": 2,
            "lasts_minutes": 30,
        },
        now,
    )

    async def view(title, minutes):
        async with session_scope() as db:
            return str(await body(db, env).view(now + timedelta(minutes=minutes), movement=title))

    assert "右手放松了" not in await view("钩针编织", 3)
    await record(env, aid, "left", {**WRIST, "region": "左腕"}, DONE, now + timedelta(minutes=4))
    assert "右手放松了" not in await view("钩针编织", 4)
    await record(env, aid, "second", WRIST, DONE, now + timedelta(minutes=5))
    assert "右手放松了" in await view("钩针编织", 6)
    assert "粗柄" not in await view("听音乐", 6)
    tomorrow = now + timedelta(days=1)
    opportunity = await _start(env, tomorrow, title="继续钩针编织")
    model = Model(dict(action="rest"))
    await consider(env.settings, model, now=tomorrow, **opportunity)
    memories = model.inputs[0]["自己的模拟身体"]["events"]
    assert any(
        item.get("sensation") == "右手放松了" and item["current"] is False for item in memories
    )
    assert len(memories) == 3
    async with session_scope() as db:
        assert await body(db, env).correct(tomorrow, 0, "second", interpretation_only=False)
    assert "右手放松了" not in await view("钩针编织", 1441)


@pytest.mark.parametrize("when", ["scheduled", "before", "during"])
async def test_sleep_and_work(logged_in, monkeypatch, when):
    env = logged_in
    wid = (await post(env, dict(objective="水彩笔")))["id"]
    await start(env, monkeypatch)
    payload = await bedtime(env)
    sim = Model(dict(action="body", kind="sleep", movement="闭眼入睡", minutes=90), DONE)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", sim)
    plan = await state(env)
    assert plan["bedtime"] and plan["mode"] == "awake" and not plan["events"]

    async def fall_asleep():
        await worker.handle_bedtime(payload)
        await worker.handle_bedtime(payload)
        assert (await state(env))["mode"] == "sleep"
        assert len(sim.inputs) == 2
        async with session_scope() as db:
            assert (await current_ticket_availability(db, env.settings.actor_id)).asleep
        return dict(action="write", text="过时的稿")

    if when == "before":
        await fall_asleep()
    model = Model(fall_asleep if when == "during" else dict(action="write", text="收笔"))
    await advance(env.settings, model)
    assert len(model.inputs) == (0 if when == "before" else 1)
    if model.inputs:
        assert "计划就寝" in model.inputs[0]["生活"]["作息"]
    saved = await get(env, wid)
    assert (saved["latest"] is not None) == (when == "scheduled")
    if when != "scheduled":
        awake = await change(env, "interrupt", generation=1)
        assert awake["mode"] == "awake" and awake["events"][0]["interrupted"]
        late = utcnow() + timedelta(minutes=10)
        assert await advance(
            env.settings, Model(dict(action="write", text="醒后续写")), clock=lambda: late
        )
        assert (await get(env, wid))["latest"] is not None


@pytest.mark.parametrize(("result", "outcome"), [
    (DONE, "done"),
    ({**DONE, "outcome": "blocked"}, "blocked"),
    ({**DONE, "action": "body", "kind": "rest"}, "unknown"),
])
async def test_rest_observation_is_a_separate_result_not_an_echoed_action(logged_in, monkeypatch, result, outcome):
    env = logged_in
    await start(env, monkeypatch)
    payload = await bedtime(env)
    choice = dict(action="body", kind="rest", movement="靠着沙发小休", minutes=10)
    model = Model(choice, result)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_bedtime(payload)
    view = await state(env)
    assert view["mode"] == ("rest" if outcome == "done" else "awake")
    assert [event["outcome"] for event in view["events"]] == [outcome]
    assert model.inputs[-1]["尝试的动作"]["movement"] == choice["movement"]
    assert "必填字段只有 subject、recipient、outcome" in model.rules[-1]


@pytest.mark.parametrize("end", ["interrupt", "withdraw", "elapsed", "renewal"])
async def test_rest_scene_ends_without_another_tick(logged_in, monkeypatch, end):
    env = logged_in
    await start(env, monkeypatch)
    payload = await bedtime(env)
    minutes = 20 if end == "renewal" else 5
    kind = "rest" if end == "withdraw" else "sleep"
    choice = dict(action="body", kind=kind, movement="闭眼小憩", minutes=minutes)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", Model(choice, DONE))
    await worker.handle_bedtime(payload)
    await worker.handle_life_tick({})
    view = await state(env)
    assert view["mode"] == kind
    until = datetime.fromisoformat(view["until"])
    assert (await _core(env.client))["presence"]["data"]["scene"]["state"] == "rest"

    if end in {"interrupt", "withdraw"}:
        awake = await change(env, end, generation=view["generation"], event=view["events"][0]["id"])
        assert awake["mode"] == "awake"
    else:
        if end == "renewal":
            monkeypatch.setattr(worker, "utcnow", lambda: until - timedelta(minutes=10))
            await worker.handle_life_tick({})
        async with session_scope() as db:
            scene = await db.get_one(SceneCommitRow, env.settings.actor_id)
            assert scene.valid_until == until
            # Older workers wrote a full TTL, possibly beyond the end of rest.
            scene.valid_until = until + timedelta(minutes=5)
        monkeypatch.setattr(presence, "utcnow", lambda: until)
    assert (await _core(env.client))["presence"]["data"]["scene"]["state"] == "unknown"
    async with session_scope() as db:
        service = body(db, env).presence
        assert not (await service.scene()).describe()
        assert not await service.refresh_scene_ttl(reason=presence.SCENE_REFRESH_REASON_SLEEP)


@pytest.mark.parametrize("end", ["interrupt", "withdraw", "elapsed", "previous_worker"])
async def test_first_tick_after_short_rest_does_not_restart_the_planned_scene(logged_in, monkeypatch, end):
    env = logged_in
    aid = await start(env, monkeypatch)
    kind = "sleep" if end == "previous_worker" else "rest"
    choice = dict(action="body", kind=kind, movement="闭眼小憩", minutes=5)
    await consider(env.settings, Model(choice, DONE), source_activity_id=aid, now=utcnow())
    view = await state(env)
    assert view["mode"] == kind
    if end in {"elapsed", "previous_worker"}:
        now = datetime.fromisoformat(view["until"])
        if end == "previous_worker":
            async with session_scope() as db:
                service = body(db, env).presence
                await service.commit_scene(
                    state="rest", activity_id=aid, source_event_ids=["schedule_segment:seg_qa_now"], now=now,
                )
                assert (await service.scene(now=now)).expired
    else:
        awake = await change(env, end, generation=view["generation"], event=view["events"][0]["id"])
        assert awake["mode"] == "awake"
        now = utcnow()
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    monkeypatch.setattr(presence, "utcnow", lambda: now)
    await worker.handle_life_tick({})
    assert (await _core(env.client))["presence"]["data"]["scene"]["state"] == "unknown"
    async with session_scope() as db:
        scene = await body(db, env).presence.scene(now=now)
        assert not scene.describe()
        activity = await db.get_one(ActivityRow, aid)
        assert activity.state != "completed"
        if end != "withdraw":
            assert activity.state == "paused" and activity.simulation_observed_at


async def test_sleep_end_and_partial_settle(logged_in, monkeypatch):
    env = logged_in
    aid = await start(env, monkeypatch)
    now = utcnow()
    await record(
        env, aid, "nap", dict(action="body", kind="sleep", movement="小睡", minutes=30), DONE, now
    )
    async with session_scope() as db:
        svc = body(db, env)
        after = now + timedelta(hours=1)
        expected = await svc.view(after)
        for step in range(1, 61):
            await svc.presence.settle(now=now + timedelta(minutes=step))
        actual = await svc.view(after)
        assert actual == expected
        assert actual["mode"] == "awake" and actual["satiety"] == 66
        assert await db.get(BodyEpisode, "nap")


@pytest.mark.parametrize("outcome", ["blocked", "partial", "done"])
async def test_actual_action_supersedes_title_even_after_retraction(
    logged_in, monkeypatch, outcome
):
    from ling.domains.activity.service import ActivityService

    env = logged_in
    aid = await start(env, monkeypatch)
    await worker.handle_life_tick({})
    await record(
        env,
        aid,
        "listen",
        {**WRIST, "kind": "voice", "movement": "试唱"},
        {**DONE, "outcome": outcome, "sensation": "不公开的感受"},
        utcnow(),
    )
    await worker.handle_life_tick({})
    async with session_scope() as db:
        act = await db.get(ActivityRow, aid)
        assert "钩针编织" not in str(act.simulation_action)
        assert bool(act.simulation_action) == (outcome != "blocked")
        segment = await db.get_one(ScheduleSegmentRow, "seg_qa_now")
        status = await ActivityService(db, actor_id=env.settings.actor_id).advance_simulation(
            segment.id,
            now=segment.end_at,
            active=False,
        )
        if outcome == "blocked":
            assert status is None and not act.completion_evidence
        else:
            assert status == "completed" and "用嗓" in act.completion_evidence
            assert ("部分" in act.completion_evidence) == (outcome == "partial")
            assert "不公开" not in act.completion_evidence
    await change(env, "withdraw", event="listen")
    async with session_scope() as db:
        act = await db.get(ActivityRow, aid)
        assert not act.simulation_observed_at and not act.simulation_action
        assert "用嗓" not in (act.completion_evidence or "")


@pytest.mark.parametrize(
    ("choice", "outcome", "mode"),
    [
        (dict(action="body", kind="sleep", movement="放下书闭眼", minutes=50), "done", "sleep"),
        (dict(action="body", kind="rest", movement="靠一会儿", minutes=20), "done", "rest"),
        (dict(action="body", kind="sleep", movement="闭上眼"), "blocked", "awake"),
        (dict(action="body", kind="sleep", movement="拉上被子"), "partial", "awake"),
        (dict(action="body", kind="rest", movement="靠着窗台"), "unknown", "awake"),
        (dict(action="body", kind="sleep", method="放下书闭眼"), None, "awake"),
        (dict(action="body", kind="eat", movement="吃点心"), None, "awake"),
    ],
)
async def test_bedtime_offers_only_its_own_choices(logged_in, monkeypatch, choice, outcome, mode):
    await start(logged_in, monkeypatch)
    payload = await bedtime(logged_in)
    model = Model(choice, {**DONE, "outcome": outcome})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await worker.handle_bedtime(payload)
    view = await state(logged_in)
    assert view["mode"] == mode
    if outcome is None:
        assert len(model.inputs) == 1 and not view["events"]
    else:
        assert len(model.inputs) == 2
        assert model.inputs[1]["尝试的动作"]["movement"] == choice["movement"]
        assert view["events"][0]["outcome"] == ("unknown" if outcome == "partial" else outcome)
        if mode == "awake":
            assert not view["events"][0].get("until")
        assert all(key in model.rules[1] for key in ("done", "blocked", "unknown"))
        assert "partial" not in model.rules[1] and "portion" not in model.rules[1]
    # The night menu used to offer meals, practice and a second action field.
    prompt = model.rules[0]
    assert all(key in prompt for key in ("body", "movement", "sleep", "rest", "wait", "minutes"))
    assert not any(key in prompt for key in ("method", "meal", "practice", "voice", "prepare"))


async def test_repeated_wait_follows_the_sleep_window(logged_in, monkeypatch):
    from ling.kernel.simulated_life import bedtime as choose

    env = logged_in
    await start(env, monkeypatch)
    payload = await bedtime(env)
    sim = Model(*[dict(action="wait", minutes=5)] * 5, dict(action="wait", minutes=100))
    now = utcnow()
    for attempt in range(6):
        await choose(env.settings, sim, **payload, clock=lambda now=now: now)
        async with session_scope() as db:
            upcoming = (await db.scalars(select(OutboxEvent).where(
                OutboxEvent.topic == "life.bedtime",
                OutboxEvent.payload["attempt"].as_integer() == attempt + 1,
            ))).one_or_none()
        if attempt == 5:
            assert upcoming is None
        else:
            assert upcoming is not None and upcoming.available_at == now + timedelta(minutes=5)
            payload, now = upcoming.payload, upcoming.available_at
    assert len(sim.inputs) == 6 and (await state(env))["mode"] == "awake"


async def test_wait_interrupt_and_decide_again(logged_in, monkeypatch):
    env = logged_in
    await start(env, monkeypatch)
    payload = await bedtime(env)
    async with session_scope() as db:
        plan = await current_ticket_availability(db, env.settings.actor_id)
        assert not plan.asleep and not plan.ordinary.asleep
    sleep = dict(action="body", kind="sleep", movement="闭眼", minutes=45)
    sim = Model(sleep, DONE, dict(action="wait", minutes=5), sleep, DONE)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", sim)
    await worker.handle_bedtime(payload)
    async with session_scope() as db:
        assert (await current_ticket_availability(db, env.settings.actor_id)).ordinary.asleep
        after = utcnow() + timedelta(minutes=60)
        assert not (
            await current_ticket_availability(db, env.settings.actor_id, now=after)
        ).ordinary.asleep
    awake = await change(env, "interrupt", generation=1)
    assert awake["mode"] == "awake"
    await worker.handle_life_tick({})
    async with session_scope() as db:
        # The next scan must not treat the interruption as a second, natural wake.
        offers = list(await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == "life.bedtime")))
        assert len(offers) == 2
        again = (
            await db.scalars(
                select(OutboxEvent.payload).where(
                    OutboxEvent.topic == "life.bedtime",
                    OutboxEvent.payload["after"].as_integer() == 2,
                )
            )
        ).one()
    await worker.handle_bedtime(again)
    await worker.handle_bedtime(again)
    assert len(sim.inputs) == 3 and sim.inputs[-1]["刚才的休息已中断"]
    assert (await state(env))["mode"] == "awake"
    async with session_scope() as db:
        retry = (
            await db.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.topic == "life.bedtime",
                    OutboxEvent.payload["attempt"].as_integer() == 1,
                )
            )
        ).one()
    from ling.kernel.simulated_life import bedtime as choose

    assert retry.available_at > utcnow()
    await choose(env.settings, sim, **retry.payload, clock=lambda: retry.available_at)
    async with session_scope() as db:
        view = await body(db, env).view(retry.available_at, owner=True)
        assert view["mode"] == "sleep" and len(view["events"]) == 2
        assert not view["events"][0]["interrupted"] and view["events"][1]["interrupted"]


async def test_work_only_gets_applicable_meters(logged_in, monkeypatch):
    env = logged_in
    await start(env, monkeypatch)
    await change(env, "profile", profile={"water": False, "food": False, "traits": "靠光充能"})
    await post(env, dict(objective="水彩笔"))
    model = Model(dict(action="write", text="一个开头"))
    assert await advance(env.settings, model)
    shared = model.inputs[0]["生活"]
    assert "social_load" in shared and "energy" not in shared and "satiety" not in shared and "water" not in shared
    assert "靠光充能" not in str(model.inputs)
    async with session_scope() as db:
        other = Body(db, env.settings.actor_id, "other", LifePolicy())
        assert "靠光充能" not in str(await other.view(utcnow(), owner=True))
        assert "靠光充能" in str(await body(db, env).view(utcnow(), owner=True))


@pytest.mark.parametrize("result", ["blocked", "unknown", "done"])
async def test_only_reverse_a_consumed_portion(logged_in, monkeypatch, result):
    env = logged_in
    aid = await start(env, monkeypatch)
    food = dict(action="body", kind="eat", movement="尝一口", meal="lunch")
    await record(env, aid, "first", food, {**DONE, "outcome": "partial", "portion": 40}, utcnow())
    await record(
        env,
        aid,
        "more",
        dict(food, resume="first"),
        {**DONE, "outcome": result, "portion": 60 if result == "done" else 0},
        utcnow(),
    )
    before = await state(env)
    assert before["satiety"] == (100 if result == "done" else 82)
    after = await change(env, "withdraw", event="more")
    assert after["satiety"] == 82
    assert [(item["id"], item["remaining"]) for item in after["events"]] == [("first", 60)]


async def test_conversation_only_postpones_bedtime(logged_in, monkeypatch):
    from tests.integration.test_work_chat_terms import open_window

    env = logged_in
    win = await open_window(env)
    await start(env, monkeypatch)
    await bedtime(env)
    sim = Model(dict(action="body", kind="sleep", movement="躺下", minutes=60), DONE)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", sim)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    async with session_scope() as db:
        db.add(Turn(id="busy", window_id=win, client_turn_id="busy", state="streaming"))
    assert await worker.drain_outbox(only_topic="life.bedtime") == 1
    await worker.handle_life_tick({})
    assert not sim.inputs
    async with session_scope() as db:
        (await db.get_one(Turn, "busy")).state = "completed"
        pending = (
            await db.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.topic == "life.bedtime", OutboxEvent.state == "pending"
                )
            )
        ).one()
        assert pending.available_at > utcnow()
        pending.available_at = utcnow() - timedelta(seconds=1)
    assert await worker.drain_outbox(only_topic="life.bedtime") == 1
    assert (await state(env))["mode"] == "sleep" and len(sim.inputs) == 2


async def _night(env, day, *, morning=True):
    from ling.domains.agenda import timeline

    async with session_scope() as db:
        await save_user_timezone(db, subject_id=env.subject_id, raw="Asia/Shanghai")
        for d in ([day, day + timedelta(days=1)] if morning else [day]):
            await timeline.ensure_day_plan(
                db, actor_id=env.settings.actor_id, plan_day=d, now=_at(day, 20), timezone="Asia/Shanghai",
            )


@pytest.mark.parametrize("mode", ["joining", "missing", "wait", "interrupt"])
async def test_one_sleep_choice_across_midnight(logged_in, monkeypatch, mode):
    from datetime import date

    from ling.domains.presence.body import rest
    from ling.kernel.simulated_life import bedtime as choose

    env, day = logged_in, date(2027, 1, 12)
    actor = env.settings.actor_id
    tomorrow = day + timedelta(days=1)
    now, midnight = _at(day, 23, 5), _at(tomorrow, 0)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    await _night(env, day, morning=mode != "missing")

    async def offer(attempt):
        async with session_scope() as db:
            events = await db.scalars(select(OutboxEvent).where(
                OutboxEvent.topic == "life.bedtime", OutboxEvent.payload["attempt"].as_integer() == attempt,
            ))
            return events.one()

    await worker.handle_life_tick({})
    event = await offer(0)
    sleep = dict(action="body", kind="sleep", movement="闭眼", minutes=480)
    sim = Model(*([dict(action="wait", minutes=65)] if mode == "wait" else []), sleep, DONE)
    await choose(env.settings, sim, **event.payload, clock=lambda: now)
    assert sim.inputs[0]["时段剩余分钟"] == 535  # 23:05 to 08:00
    now = midnight
    await worker.handle_life_tick({})
    assert (await offer(0)).id == event.id
    if mode == "wait":
        async with session_scope() as db:
            assert not (await rest(db, actor, now)).occupied
        retry = await offer(1)
        now = retry.available_at
        assert now == _at(tomorrow, 0, 10)
        await choose(env.settings, sim, **retry.payload, clock=lambda: now)
        await worker.handle_life_tick({})

    async with session_scope() as db:
        active = await rest(db, actor, now)
        assert active.mode == "sleep"
        assert active.until == (_at(tomorrow, 8) if mode == "wait" else _at(tomorrow, 7, 5))
        scene = await presence.PresenceService(db, actor_id=actor).scene(now=now)
        assert scene.state == "rest" and scene.activity_id is None
        assert (await current_ticket_availability(db, actor, now=now)).asleep
        if mode == "interrupt":
            assert await body(db, env).interrupt(now, active.generation)
            assert (await rest(db, actor, now)).mode == "awake"
        else:
            assert (await rest(db, actor, active.until - timedelta(seconds=1))).occupied
            assert (await rest(db, actor, active.until)).mode == "awake"


async def test_natural_wake_offers_one_choice_per_episode_across_midnight(logged_in, monkeypatch):
    from datetime import date

    from ling.kernel.simulated_life import bedtime as choose

    env, day = logged_in, date(2027, 1, 12)
    tomorrow = day + timedelta(days=1)
    now = _at(day, 23, 5)
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    await _night(env, day)
    sim = Model(
        dict(action="wait", minutes=30),
        dict(action="body", kind="rest", movement="闭目养神", minutes=30), DONE,
        dict(action="wait", minutes=10),
        dict(action="body", kind="sleep", movement="盖好被子入睡", minutes=15), DONE,
        dict(action="wait", minutes=480),
    )

    async def offers():
        await worker.handle_life_tick({})
        async with session_scope() as db:
            return list(await db.scalars(select(OutboxEvent).where(
                OutboxEvent.topic == "life.bedtime",
            ).order_by(OutboxEvent.available_at)))

    async def decide(event):
        assert event.available_at == now
        await choose(env.settings, sim, **event.payload, clock=lambda: now)

    first, = await offers()
    await decide(first)
    now = _at(day, 23, 35)
    _, retry = await offers()
    await decide(retry)
    now = _at(tomorrow, 0, 4)
    assert len(await offers()) == 2
    now = _at(tomorrow, 0, 5)
    _, _, awake = await offers()
    assert [e.id for e in await offers()] == [first.id, retry.id, awake.id]
    await decide(awake)
    await decide(awake)
    assert len(sim.inputs) == 4
    assert sim.inputs[-1]["上次自然结束的休息"] == {"类型": "小休", "持续分钟": 30}
    assert not sim.inputs[-1]["刚才的休息已中断"]
    now = _at(tomorrow, 0, 15)
    _, _, _, again = await offers()
    await decide(again)
    assert sim.inputs[-2]["上次自然结束的休息"]["类型"] == "小休"
    now = _at(tomorrow, 0, 30)
    _, _, _, _, later = await offers()
    await decide(later)
    assert sim.inputs[-1]["上次自然结束的休息"] == {"类型": "睡眠", "持续分钟": 15}
    now = _at(tomorrow, 7, 58)
    assert len(await offers()) == 5
    async with session_scope() as db:
        assert (await body(db, env).view(now))["mode"] == "awake"


@pytest.mark.parametrize("change_source", ["withdraw", "cancel", "expired"])
async def test_natural_wake_rechecks_its_episode_and_night(logged_in, monkeypatch, change_source):
    from ling.kernel.simulated_life import bedtime as choose

    env = logged_in
    await start(env, monkeypatch)
    initial = await bedtime(env)
    sim = Model(dict(action="body", kind="sleep", movement="躺下", minutes=15), DONE)
    await choose(env.settings, sim, **initial)
    view = await state(env)
    now = datetime.fromisoformat(view["until"])
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    await worker.handle_life_tick({})
    async with session_scope() as db:
        wake = (await db.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == "life.bedtime", OutboxEvent.available_at == now,
        ))).one()
        if change_source == "withdraw":
            assert await body(db, env).correct(
                now, view["generation"], view["events"][0]["id"], interpretation_only=False,
            )
        elif change_source == "cancel":
            (await db.get_one(ScheduleSegmentRow, initial["segment"])).status = "cancelled"
        else:
            now = (await db.get_one(ScheduleSegmentRow, initial["segment"])).end_at
    await choose(env.settings, sim, **wake.payload, clock=lambda: now)
    assert len(sim.inputs) == 2
