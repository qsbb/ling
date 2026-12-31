"""A single private sleep history from the body's committed events to the UI and the next choice."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from ling.api.routes import body as body_route
from ling.domains.presence.outcomes import BodyProfile, Proposal, Result
from ling.infra.db import session_scope
from ling.infra.models import BodyEpisode, OutboxEvent
from ling.kernel.simulated_life import wake_reflection
from tests.integration.test_body_coordination import DONE, body, change, state
from tests.integration.test_life_timeline import _at, _core, _insert_plan
from tests.integration.test_timeline_rest import DAY, TOMORROW, freeze, night, record
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web


async def anchor():
    start = _at(DAY, 23)
    first = await night(await _insert_plan(DAY), start, _at(TOMORROW, 0))
    second = await night(await _insert_plan(TOMORROW), _at(TOMORROW, 0), _at(TOMORROW, 7))
    return first, second


async def test_real_sleep_only_and_reproducible_wake_gap(logged_in, monkeypatch):
    env = logged_in
    first, second = await anchor()
    start, wake, back, end = _at(DAY, 23), _at(TOMORROW, 2), _at(TOMORROW, 3), _at(TOMORROW, 7)
    monkeypatch.setattr(body_route, "utcnow", lambda: now)
    now = start
    assert not (await state(env))["sleep_sessions"]
    await record(env, first, start, minutes=480)
    now = wake
    before = (await state(env))["sleep_sessions"][0]
    assert before["ended_at"] is None and before["sleep_seconds"] == 10800
    assert before["stages"] and datetime.fromisoformat(before["stages"][-1]["ended_at"]) == wake
    assert before["feeling"] is None and before["wake_reason"] is None
    paused = await change(env, "interrupt", generation=1)
    assert paused["sleep_sessions"][0]["wake_reason"] == "owner"
    await change(env, "interrupt", generation=1, status=409)
    now = back
    await record(env, second, back, key="return", minutes=300, generation=2)
    now = end
    freeze(monkeypatch, end)
    result = await state(env)
    assert "energy" not in result
    (report,) = result["sleep_sessions"]
    assert report["kind"] == "main" and report["day"] == TOMORROW.isoformat()
    assert report["sleep_seconds"] == 7 * 3600 and report["awake_seconds"] == 3600
    assert report["longest_seconds"] == 4 * 3600 and report["awakenings"] == 1
    assert "中途" in report["summary"] and report["feeling"] is None
    assert not report["interrupted"] and report["wake_reason"] is None
    assert report["stages"][: len(before["stages"])] == before["stages"]
    assert all(
        a["ended_at"] == b["started_at"]
        for a, b in zip(report["stages"], report["stages"][1:], strict=False)
    )
    (gap,) = [r for r in report["stages"] if r["stage"] == "W"]
    assert gap["wake_reason"] == "owner"
    assert (
        datetime.fromisoformat(gap["started_at"]) == wake
        and datetime.fromisoformat(gap["ended_at"]) == back
    )
    assert result["sleep_sessions"] == (await state(env))["sleep_sessions"]
    assert (await _core(env.client))["presence"]["data"]["sleep_summary"] == report["summary"]
    async with session_scope() as db:
        old, latest = (
            await db.get_one(BodyEpisode, "slept"),
            await db.get_one(BodyEpisode, "return"),
        )
        assert old.until == wake and latest.until == end
        assert await db.scalar(
            select(OutboxEvent.id).where(OutboxEvent.topic == "life.wake_reflection")
        )
        notice = (await body(db, env).view(now, zone=ZoneInfo(result["timezone"])))["sleep_summary"]
        assert notice == report["summary"] and "REM" not in notice
    model = Model({"feeling": "刚醒的时候还想在被窝里多躺一会儿。"})
    await wake_reflection(
        env.settings, model, episode="slept", end=end.isoformat(), clock=lambda: now
    )
    assert not model.inputs
    for _ in range(2):
        await wake_reflection(
            env.settings, model, episode="return", end=end.isoformat(), clock=lambda: now
        )
    assert len(model.inputs) == 1
    refreshed = (await state(env))["sleep_sessions"][0]
    assert "被窝" in refreshed["feeling"] and refreshed["stages"] == report["stages"]
    assert "被窝" not in (await _core(env.client))["presence"]["data"]["sleep_summary"]
    assert (await change(env, "withdraw", event="slept", generation=3))["sleep_sessions"][0][
        "feeling"
    ] is None
    (remaining,) = (await state(env))["sleep_sessions"]
    assert remaining["sleep_seconds"] == 4 * 3600 and remaining["awakenings"] == 0


async def test_rest_failed_attempt_and_unphased_doze(logged_in, monkeypatch):
    env = logged_in
    first, _ = await anchor()
    now = _at(DAY, 23)
    monkeypatch.setattr(body_route, "utcnow", lambda: now)
    await record(env, first, now, key="blocked", outcome="blocked")
    await record(env, first, now, key="rest", kind="rest", minutes=10)
    now += timedelta(minutes=10)
    assert not (await state(env))["sleep_sessions"]
    async with session_scope() as db:
        svc = body(db, env)
        assert await svc.configure(now, 1, BodyProfile(sleep_stages=False))
        event = await svc.record(
            key="doze",
            now=now,
            generation=2,
            segment_id=first,
            activity_id=None,
            proposal=Proposal(
                action="body", kind="sleep", sleep_kind="doze", movement="趴在桌边", minutes=4
            ),
            result=Result.model_validate(DONE),
        )
        assert event
    now += timedelta(minutes=4)
    (item,) = (await state(env))["sleep_sessions"]
    assert item["kind"] == "doze" and item["sleep_seconds"] == 240
    assert [r["stage"] for r in item["stages"]] == ["S"]
    assert "打了个盹" in item["summary"]
    model = Model({"feeling": "精力 97 分"})
    await wake_reflection(
        env.settings, model, episode="doze", end=now.isoformat(), clock=lambda: now
    )
    assert len(model.inputs) == 1 and (await state(env))["sleep_sessions"][0]["feeling"] is None


async def test_only_a_confirmed_get_up_releases_the_current_anchor(logged_in):
    from ling.domains.agenda.timeline import boundary_view
    from ling.kernel.simulated_life import bedtime

    env = logged_in
    first, second = await anchor()
    await record(env, first, _at(DAY, 23), minutes=420)
    now = _at(TOMORROW, 6)
    async with session_scope() as db:
        plan = await boundary_view(db, actor_id=env.settings.actor_id, now=now)
        assert plan.sleep and plan.sleep.segment_id == second
    model = Model({"action": "get_up"})
    for _ in range(2):
        await bedtime(env.settings, model, segment=second, ended="slept", clock=lambda: now)
    assert len(model.inputs) == 1
    async with session_scope() as db:
        assert not (await boundary_view(db, actor_id=env.settings.actor_id, now=now)).sleep
        assert (
            await boundary_view(db, actor_id=env.settings.actor_id, now=now - timedelta(minutes=1))
        ).sleep
        row = await db.get_one(BodyEpisode, "slept")
        assert row.until == now and row.result["got_up"]["segment"] == second


async def test_owner_gentle_wake_replay_and_unphased_return(logged_in, monkeypatch):
    from ling.kernel import sleep_interrupt
    from ling.kernel.sleep_context import sleep_note

    env = logged_in
    first, second = await anchor()
    await record(env, first, _at(DAY, 23), minutes=480)
    now = _at(TOMORROW, 2)
    monkeypatch.setattr(body_route, "utcnow", lambda: now)
    monkeypatch.setattr(sleep_interrupt, "utcnow", lambda: now)
    model = Model({"reaction": "stirred"}, {"reaction": "awake"})
    monkeypatch.setattr(env.app.state, "router", model)
    for _ in range(2):
        asleep = await change(env, "gentle_wake", generation=1, stimulus_id="first")
        assert asleep["wake_result"] == "stirred" and asleep["mode"] == "sleep"
    awake = await change(env, "gentle_wake", generation=1, stimulus_id="second")
    assert awake["mode"] == "awake" and awake["sleep_sessions"][0]["wake_reason"] == "gentle"
    assert len(model.inputs) == 2 and model.inputs[0]["刺激前的睡眠阶段"] in {
        "N1",
        "N2",
        "N3",
        "REM",
    }
    async with session_scope() as db:
        note = await sleep_note(db, env.settings.actor_id, now)
        assert "醒" in note and "被叫醒" not in note
        assert await body(db, env).configure(now, 2, BodyProfile(sleep_stages=False))
    now += timedelta(minutes=2)
    await record(env, second, now, key="later", generation=3, minutes=45)
    now += timedelta(minutes=46)
    (item,) = (await state(env))["sleep_sessions"]
    assert item["awake_seconds"] == 120 and item["sleep_seconds"] == 225 * 60
    assert [s["stage"] for s in item["stages"]][-2:] == ["W", "S"]


async def test_get_up_before_midnight_releases_only_the_same_night(logged_in):
    from ling.domains.agenda.timeline import boundary_view
    from ling.kernel.simulated_life import bedtime

    env = logged_in
    first, second = await anchor()
    await record(env, first, _at(DAY, 23), minutes=20)
    now = _at(DAY, 23, 20)
    midnight = _at(TOMORROW, 0, 1)
    async with session_scope() as db:
        assert (
            await boundary_view(db, actor_id=env.settings.actor_id, now=midnight)
        ).sleep.segment_id == second
    model = Model({"action": "get_up"})
    await bedtime(env.settings, model, segment=first, ended="slept", clock=lambda: now)
    async with session_scope() as db:
        for instant in (now, midnight, _at(TOMORROW, 6, 59)):
            assert not (await boundary_view(db, actor_id=env.settings.actor_id, now=instant)).sleep
        item = await body(db, env).view(midnight, zone=ZoneInfo("Asia/Shanghai"))
        assert "昨晚" in item["sleep_summary"]
        assert item["sleep_history"] == [{"醒来日期": DAY.isoformat(), "主睡": "20分钟"}]


async def test_switch_persona_can_end_occupancy_without_inheriting_sleep(logged_in):
    from ling.domains.presence.body import Body, rest
    from ling.ports.config import LifePolicy

    env = logged_in
    first, _ = await anchor()
    await record(env, first, _at(DAY, 23), minutes=420)
    now = _at(TOMORROW, 2)
    async with session_scope() as db:
        other = Body(db, env.settings.actor_id, "new-persona", LifePolicy())
        assert (await rest(db, env.settings.actor_id, now)).mode == "sleep"
        assert not (await other.view(now, owner=True))["sleep_sessions"]
        assert await other.interrupt(now, 1)
        assert (await rest(db, env.settings.actor_id, now)).mode == "awake"
        assert not (await other.view(now, owner=True))["events"]
        assert "sleep_history" not in (await other.view(now))
        (original,) = (await body(db, env).view(now, owner=True))["sleep_sessions"]
        assert original["ended_at"] == now and original["feeling"] is None


async def test_only_generic_sleep_context_can_enter_ordinary_private_chat(logged_in, monkeypatch):
    from ling.kernel import self_view
    from tests.integration.test_self_view import _build

    env = logged_in
    first, _ = await anchor()
    await record(env, first, _at(DAY, 23), minutes=420)
    now = _at(TOMORROW, 3)
    monkeypatch.setattr(self_view, "utcnow", lambda: now)
    async with session_scope() as db:
        assert await body(db, env).interrupt(now, 1, wake_reason="call")
    model = Model({"feeling": "醒来时嗓子还有点干。"})
    await wake_reflection(
        env.settings, model, episode="slept", end=now.isoformat(), clock=lambda: now
    )
    assert model.inputs[0]["这一觉的实际时长"]["主睡"] == "4小时"
    text, sources, _ = await _build(env)
    assert "sleep" in sources and "醒" in text
    assert all(word not in text for word in ("来电", "被叫醒", "嗓子", "REM", "4小时"))
    for args in ({"sealed": True}, {"is_group": True}):
        _, sources, _ = await _build(env, **args)
        assert "sleep" not in sources
