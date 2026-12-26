"""A private thought can lead to real work without becoming a contact or export grant."""

import asyncio
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.api.routes import work as work_api
from ling.domains.agenda.timeline import plan_day_for
from ling.domains.desktop import local_workshop
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, IntentRow, Message, ProactiveOpportunity, WorkRow
from ling.kernel import independent_activity
from ling.kernel.work.runtime import advance, claim
from ling.settings.user_preferences import save_user_timezone
from tests.integration.test_life_motives import MOTIVES, _delete_during_model, _visible
from tests.integration.test_life_motives import motive_gap as motive_gap  # noqa: F401
from tests.integration.test_life_phase2_simulation import ready_day
from tests.integration.test_life_timeline import TZ, _insert_segment
from tests.integration.test_solitude import _start
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_work import Model, command, get
from tests.integration.test_work_restart import _config, _environment, _settings

pytestmark = pytest.mark.w0_web
DRAFTS = "/v1/life/drafts"
IDEA = "想给一只缺口瓷杯写一篇小传"
FIRST = "杯子以为缺口是句号。"
LAST = "杯子把缺口转向窗外，接了一小片月亮。"
NOTE = "这个结尾收得太早"


@pytest.fixture
async def private_days(logged_in, route, motive_gap, monkeypatch):
    monkeypatch.setattr(work_api, "utcnow", lambda: route.now)
    response = await logged_in.client.put("/v1/life/observations/contact-pause", json={"paused": True})
    assert response.json()["contact_paused"]
    response = await logged_in.client.put("/v1/relationship/preferences/pause", json={"paused": True})
    assert response.json()["paused"]
    return motive_gap


@pytest.fixture
async def yesterday(logged_in, private_days):
    await private_days({"decision": "remember_motive", "note": IDEA, "basis": []})
    return (await _visible(logged_in))[IDEA]


async def _choose(env, route, choice):
    route.decision = choice
    payload = await _start(env, route.now, title="自由创作")
    claim = await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER)
    assert claim and claim.event_id == "offer_" + payload["source_activity_id"]
    assert await worker._run_claim(claim)
    return payload


async def _step(route, choice):
    route.decision = choice
    claim = await worker.claim_next_outbox_event(only_topic=independent_activity.STEP)
    assert claim and await worker._run_claim(claim)
    return json.loads(route.last_observation)


async def _erase(env, route, thought):
    await _delete_during_model(env, f"{MOTIVES}/{thought['id']}", thought["revision"])
    route.now += timedelta(minutes=1)


async def _one_work():
    async with session_scope() as db:
        return (await db.scalars(select(WorkRow))).one()


async def _scheduled_choice(env, route, choice):
    plan_id = await ready_day(worker.get_settings(), env, plan_day_for(route.now, TZ), TZ)
    await _insert_segment(
        plan_id, start_at=route.now, end_at=route.now + timedelta(minutes=20),
        title="自由创作", visibility="actor_private",
    )
    route.decision = choice
    await worker.handle_life_tick({})
    route.now += timedelta(minutes=1)
    await worker.handle_life_tick({})
    packets = []
    while event := await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER):
        if "life_boundary_id" in event.payload:
            # The idle interval following the previous slot uses the same queue.
            route.answers.append({"decision": "pass", "basis": []})
        assert await worker._run_claim(event)
        if "life_boundary_id" not in event.payload:
            packets.append(json.loads(route.last_observation))
    [packet] = packets
    return packet


async def test_next_scheduled_slot_can_resume_a_private_work_without_leaking_its_draft(
    logged_in, route, yesterday,
):
    settings = worker.get_settings()
    await _scheduled_choice(logged_in, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    assert await advance(settings, Model(dict(action="write", text=FIRST, note=NOTE)), clock=lambda: route.now)
    ref = (await get(logged_in, wid))["latest"]
    route.now += timedelta(minutes=20)
    await worker.handle_life_tick({})
    route.now += timedelta(days=1)
    decision = await _scheduled_choice(logged_in, route, {"action": "resume_work", "target": wid})
    [item] = decision["自己在做或做过的事"]
    assert item["id"] == wid and item["可继续"] and item["现存稿号"] == ref
    assert item["当时选用的灵感"] == "m1"
    assert item["objective"] == "私人创作"
    assert NOTE not in route.last_observation and FIRST not in route.last_observation
    assert (await get(logged_in, wid, "/events"))[-1]["kind"] == "priority"
    review = Model(dict(action="submit", ref=ref, note="愿意保留这个结尾"))
    assert await advance(settings, review, clock=lambda: route.now)
    assert review.inputs[0]["已读回的最新稿"]["body"] == FIRST
    assert review.inputs[0]["现在"] == route.now.astimezone(ZoneInfo(TZ)).isoformat()
    assert (await _one_work()).state == "completed"
    async with session_scope() as db:
        assert not await db.scalar(select(Message.id))
        assert not await db.scalar(select(ProactiveOpportunity.id))
        assert not await db.scalar(select(IntentRow.id).where(IntentRow.kind == "reach_out"))


@pytest.mark.parametrize("change", ["new_number", "revised", "independent"])
async def test_later_creation_links_the_original_choice_only_in_this_private_menu(
    logged_in, route, yesterday, private_days, change,
):
    await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    wid = (await _one_work()).id
    settings = worker.get_settings()
    assert await advance(settings, Model(dict(action="write", text=FIRST)), clock=lambda: route.now)
    ref = (await get(logged_in, wid))["latest"]
    assert await advance(settings, Model(dict(action="submit", ref=ref, note=NOTE)), clock=lambda: route.now)
    route.now += timedelta(days=1)
    other = "换个角度，想写写柜子旁的旧台灯"
    if change == "revised":
        await private_days({"decision": "revise_motive", "ref": "m1", "note": other, "basis": ["m1"]})
    else:
        await private_days({"decision": "remember_motive", "note": other, "basis": []})
    original = route.stream
    packets = []

    async def choose(*args, **kwargs):
        packets.append(json.loads(kwargs["messages"][-1].content))
        if len(packets) == 2:
            route.decision = {"action": "rest"}
        async for chunk in original(*args, **kwargs):
            yield chunk

    route.stream = choose
    action = "independent" if change == "independent" else "rest"
    await _choose(logged_in, route, {"action": action})
    [prior] = packets[0]["自己在做或做过的事"]
    assert prior["id"] == wid and prior["state"] == "completed"
    assert FIRST not in str(packets) and NOTE not in str(packets)
    assert yesterday["id"] not in str(packets)
    current = packets[0]["最近仍在意、可以改口的几件事（不是事实）"]
    assert current[0]["id"] == "m1" and current[0]["text"] == other
    if change == "revised":
        assert "当时选用的灵感" not in prior and IDEA not in str(packets)
    else:
        assert current[1]["text"] == IDEA and prior["当时选用的灵感"] == current[1]["id"] == "m2"
    if change == "independent":
        [clean] = packets[1]["自己在做或做过的事"]
        assert clean["id"] == wid and "当时选用的灵感" not in clean
        assert IDEA not in str(packets[1]) and other not in str(packets[1])


async def test_forgetting_the_work_while_queued_withdraws_the_link_but_keeps_the_thought(
    logged_in, route, private_days,
):
    from ling.kernel.life_association import Withdrawn

    await private_days({"decision": "keep", "note": IDEA, "basis": []})
    await _choose(logged_in, route, {"action": "work", "ref": "n1"})
    wid = (await _one_work()).id
    route.now += timedelta(days=1)
    stream = route.stream
    attempts = []

    async def queued(*args, **kwargs):
        [item] = json.loads(kwargs["messages"][-1].content)["自己在做或做过的事"]
        attempts.append(item.get("当时选用的灵感"))
        await command(logged_in, wid, "forget")
        try:
            await kwargs["recheck_authorization"]()
        except Withdrawn:
            attempts.append("withdrawn")
            raise
        attempts.append("sent")
        async for chunk in stream(*args, **kwargs):
            yield chunk

    route.stream = queued
    await _choose(logged_in, route, {"action": "work", "ref": "n1"})
    assert attempts == ["n1", "withdrawn"]
    assert (await logged_in.client.get("/v1/work")).json() == []
    assert (await logged_in.client.get("/v1/life/reflection")).json()["text"] == IDEA
    route.stream = stream
    route.now += timedelta(days=1)
    await _choose(logged_in, route, {"action": "work", "ref": "n1"})
    assert wid not in route.last_observation and IDEA in route.last_observation
    [fresh] = (await logged_in.client.get("/v1/work")).json()
    assert fresh["id"] != wid


@pytest.mark.parametrize("attribution", ["estimated", "self_assessment", "owner", "unknown"])
async def test_a_new_battery_reading_does_not_withdraw_a_private_work(logged_in, route, yesterday, attribution):
    from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore

    env = logged_in
    store = LivingStateStore(env.settings.data_dir / LIVING_STATE_FILENAME)
    store.update(env.settings.actor_id, mood_label="平静", mood_source=attribution,
                 social_battery=0.81, battery_source="estimated")
    await _choose(env, route, {"action": "work", "ref": "m1"})
    assert "社交电量" in route.last_observation and "平静" in route.last_observation
    wid = (await _one_work()).id
    store.update(env.settings.actor_id, social_battery=0.53, battery_source="estimated")
    assert (await get(env, wid))["private_creation"]
    assert await advance(worker.get_settings(), Model(dict(action="write", text=FIRST)), clock=lambda: route.now)
    # A new generated mood estimate is a moving gauge. A changed free-form
    # label, even if the same words are now attributed to someone else, is not.
    if attribution == "estimated":
        store.update(env.settings.actor_id, mood_label="轻快", mood_source="estimated")
        assert (await get(env, wid))["latest"]
        await _erase(env, route, yesterday)
    else:
        store.update(env.settings.actor_id, mood_label="平静", mood_source="estimated")
    await get(env, wid, code=404)


async def _writer(cfg, timestamp, interrupt):
    """Only the isolated database and its clock are passed from the first worker."""
    from ling.infra.db import dispose_engine, init_engine

    settings = _settings({**cfg, "autonomous_life_enabled": True, "life_motives_enabled": True})
    now = datetime.fromisoformat(timestamp)
    init_engine(settings)
    try:
        if interrupt:
            assert await advance(settings, Model(dict(action="write", text=FIRST, note=NOTE)), clock=lambda: now)
            assert await claim(settings, now)
            return  # The process exits without completing the second decision.
        model = Model(dict(action="write", text=LAST))
        assert await advance(settings, model, clock=lambda: now)
        assert model.inputs[0]["已读回的最新稿"]["body"] == FIRST
        assert model.inputs[0]["便笺"] == NOTE
    finally:
        await dispose_engine()


async def test_another_process_recovers_only_the_saved_version(logged_in, route, yesterday):
    payload = await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    cfg = _config(logged_in)
    script = """import asyncio,json,sys
from tests.integration.test_life_creation import _writer
asyncio.run(_writer(*json.load(sys.stdin)))"""
    for interrupt in (True, False):
        proc = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-c", script], env=_environment(cfg), capture_output=True,
            input=json.dumps([cfg, route.now.isoformat(), interrupt]).encode(), timeout=30,
        )
        assert proc.returncode == 0, proc.stderr.decode()[-1400:]
        work = await _one_work()
        ref = (await get(logged_in, work.id))["latest"]
        body = (await get(logged_in, work.id, f"/artifacts/{ref}"))["body"]
        assert body == (FIRST if interrupt else LAST)
        if interrupt:
            assert work.state == "thinking"
            await independent_activity.consider(worker.get_settings(), route, now=route.now, **payload)
            route.now += timedelta(days=1)
    assert work.state == "ready"
    events = await get(logged_in, work.id, "/events")
    assert [event["kind"] for event in events].count("lost_decision") == 1
    assert [event["kind"] for event in events].count("artifact") == 2


@pytest.mark.parametrize("change", ["correct", "clear", "expire", "correct_while_disabled"])
async def test_private_reflection_can_inspire_a_work_and_be_withdrawn(
    logged_in, route, private_days, change, monkeypatch,
):
    from dataclasses import replace

    from ling.api.deps import get_settings_dep

    settings = worker.get_settings()
    await private_days({"decision": "keep", "note": IDEA, "basis": []})
    path = "/v1/life/reflection"
    note = (await logged_in.client.get(path)).json()
    assert note["text"] == IDEA
    await _choose(logged_in, route, {"action": "work", "ref": "n1"})
    work = await _one_work()
    model = Model(dict(action="write", text=FIRST))
    assert await advance(settings, model, clock=lambda: route.now)
    assert IDEA in model.inputs[0]["授权材料"]
    ref = (await get(logged_in, work.id))["latest"]
    body = {"expected_activity_id": note["activity_id"]}
    if change == "expire":
        route.now += timedelta(days=3651)
    elif change == "clear":
        assert (await logged_in.client.post(path + "/clear", json=body)).status_code == 204
    else:
        with monkeypatch.context() as ctx:
            if change == "correct_while_disabled":
                ctx.setitem(logged_in.app.dependency_overrides, get_settings_dep, lambda: replace(
                    settings, life_motives_enabled=False, autonomous_life_enabled=False,
                ))
            assert (await logged_in.client.put(path, json={**body, "text": "想到的是一盏旧灯"})).is_success
    assert (await logged_in.client.get("/v1/work")).json() == []
    await get(logged_in, work.id, f"/artifacts/{ref}", code=404)


@pytest.mark.parametrize(("start", "end"), [
    ("2030-03-10T01:55:00-05:00", "2030-03-10T03:05:00-04:00"),
    ("2030-11-03T01:55:00-04:00", "2030-11-03T01:05:00-05:00"),
])
async def test_slot_clock_shows_both_offsets_across_daylight_saving(logged_in, route, private_days, start, end):
    route.now = datetime.fromisoformat(start).astimezone(UTC)
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=logged_in.subject_id, raw="America/New_York")
    await _choose(logged_in, route, {"action": "rest"})
    packet = json.loads(route.last_observation)
    assert packet["当前时间"] == start
    assert packet["时段结束"] == end
    assert "跨天续写" not in str(packet["可用能力"])


@pytest.mark.parametrize(("desk", "can_start"), [(False, False), (False, True), (True, False), (True, True)])
async def test_slot_creative_capabilities_match_this_decision(
    logged_in, route, yesterday, monkeypatch, desk, can_start,
):
    if desk:
        (logged_in.settings.data_dir / "actor-workspaces" / logged_in.settings.actor_id).mkdir(parents=True)
    if not can_start:
        async def unavailable(*args, **kwargs):
            return None

        monkeypatch.setattr(independent_activity, "_initiative_context", unavailable)
    await _choose(logged_in, route, {"action": "rest"})
    packet = json.loads(route.last_observation)
    choices = str(packet["可用能力"])
    assert ("试写" in choices) == desk
    assert ("跨天续写" in choices) == can_start
    assert ('"action":"act","ref"' in route.entries[-1]) == desk
    assert ('"action":"work","ref"' in route.entries[-1]) == can_start
    async with session_scope() as db:
        assert await db.scalar(select(WorkRow.id)) is None


async def test_tomorrow_revision_readback_and_withdrawal(logged_in, route, yesterday):
    settings = worker.get_settings()
    async with session_scope() as db:
        before = await db.scalar(select(func.count(Message.id)))
    payload = await _choose(logged_in, route, {"action": "work", "ref": "m1"})
    assert IDEA in route.entries[-1]
    await independent_activity.consider(settings, route, now=route.now, **payload)
    assert route.calls == ["reflection", "life.action"]
    work = await _one_work()
    wid = work.id
    assert not work.window_id and not work.subject_id
    first = Model(dict(action="write", text=FIRST, note=NOTE))
    assert await advance(settings, first, clock=lambda: route.now)
    assert IDEA in first.inputs[0]["授权材料"]
    assert not {"invoke", "delegate", "switch"}.intersection(first.inputs[0]["动作"])
    ref = (await get(logged_in, wid))["latest"]
    assert (await logged_in.client.get("/v1/work")).json()[0]["private_creation"]
    assert (await get(logged_in, wid, f"/artifacts/{ref}"))["body"] == FIRST
    await command(logged_in, wid, "pause")
    assert not await advance(settings, Model(), clock=lambda: route.now)
    route.now += timedelta(days=1)
    await command(logged_in, wid, "resume")
    fresh = Model(dict(action="write", text=LAST))
    assert await advance(settings, fresh, clock=lambda: route.now)
    assert fresh.inputs[0]["已读回的最新稿"]["body"] == FIRST
    assert fresh.inputs[0]["便笺"] == NOTE
    final = (await get(logged_in, wid))["latest"]
    assert final != ref
    assert await advance(settings, Model(dict(action="submit", ref=final, note="新结尾已读回")), clock=lambda: route.now)
    status = await get(logged_in, wid)
    assert status["state"] == "completed" and status["delivery"]["state"] == "none"
    assert (await get(logged_in, wid, f"/artifacts/{final}"))["body"] == LAST
    async with session_scope() as db:
        assert await db.scalar(select(func.count(Message.id))) == before
    await _erase(logged_in, route, yesterday)
    listing = await logged_in.client.get("/v1/work")
    assert listing.status_code == 200
    assert all(value not in listing.text for value in (IDEA, FIRST, NOTE, LAST))
    for path in ("", "/events", f"/artifacts/{ref}", f"/artifacts/{final}"):
        await get(logged_in, wid, path, code=404)
    await _choose(logged_in, route, {"action": "rest"})
    assert all(value not in route.entries[-1] for value in (wid, IDEA, FIRST, NOTE, LAST))


@pytest.mark.parametrize("action", ["act", "work"])
async def test_new_unrelated_action_uses_a_fresh_packet(logged_in, route, yesterday, action):
    original = route.stream
    other = "给巷尾的钟塔记一笔"

    async def choose(*args, **kwargs):
        if route.calls[-1] == "life.action":
            route.decision = {"action": action, "goal": other}
        async for item in original(*args, **kwargs):
            yield item

    route.stream = choose
    await _choose(logged_in, route, {"action": "independent"})
    assert route.calls == ["reflection", "life.action", "life.action"]
    assert IDEA in route.entries[-2] and IDEA not in route.entries[-1]
    clean = json.loads(route.last_observation)
    assert "可用能力" in clean and "跨天续写" not in str(clean["可用能力"])
    assert "试写" not in str(clean["可用能力"])
    assert datetime.fromisoformat(clean["当前时间"]) == route.now
    assert datetime.fromisoformat(clean["时段结束"]) == route.now + timedelta(minutes=10)
    await _erase(logged_in, route, yesterday)
    if action == "work":
        work = await _one_work()
        assert (await get(logged_in, work.id))["objective"] == other
        assert await advance(worker.get_settings(), Model(dict(action="write", text=other)), clock=lambda: route.now)
    else:
        async with session_scope() as db:
            assert (await db.scalars(select(IntentRow.goal))).one() == other


async def test_one_private_action_reads_the_real_file_and_keeps_it_out_of_general_recall(
    logged_in, route, yesterday,
):
    settings = worker.get_settings()
    async with session_scope() as db:
        await save_user_timezone(db, subject_id=logged_in.subject_id, raw=TZ)
    folder = settings.data_dir / "actor-workspaces" / settings.actor_id
    folder.mkdir(parents=True)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    packet = await _step(route, {"action": "save_work", "format": "md", "text": FIRST})
    assert IDEA in json.dumps(packet, ensure_ascii=False)
    assert packet["工具"] == ["save_work"]
    assert local_workshop.inventory(settings.data_dir, settings.actor_id) == []
    assert [p.read_text() for p in folder.iterdir()] == [FIRST]
    async with session_scope() as db:
        action = (await db.scalars(select(ActivityRow).where(ActivityRow.intent_id.is_not(None)))).one()
        assert FIRST not in str(action.checkpoint) and IDEA not in str(action.checkpoint)
    packet = await _step(route, {"action": "finish"})
    assert packet["上一步真实结果"]["text"] == FIRST
    assert packet["当前时间"] == route.now.astimezone(ZoneInfo(TZ)).isoformat()
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, action.id)).state == "completed"
    assert (await logged_in.client.get("/v1/action-tests/works")).json() == []
    history = await logged_in.client.get("/v1/activity")
    assert all(s not in history.text for s in ("inspiration", "derived-", IDEA, FIRST, yesterday["id"]))
    saved = await logged_in.client.get(DRAFTS)
    assert saved.status_code == 200 and saved.headers["Cache-Control"] == "no-store"
    [item] = saved.json()
    assert item["state"] == "completed" and item["activity_id"] == action.id
    assert all(s not in saved.text for s in (FIRST, IDEA, "derived-", yesterday["id"]))
    path = f"{DRAFTS}/{action.id}?version={item['version']}"
    opened = await logged_in.client.get(path)
    assert opened.headers["Cache-Control"] == "no-store" and opened.json() == {"text": FIRST}
    await _erase(logged_in, route, yesterday)
    assert (await logged_in.client.get(DRAFTS)).json() == []
    assert (await logged_in.client.get(path)).status_code == 404
