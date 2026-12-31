"""A schedule title is preserved independently from the action witnessed in the simulation."""
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from ling.api.routes import living_soul
from ling.contracts.v1 import Visibility
from ling.domains.activity.service import ActivityService
from ling.domains.agenda.contacts import PlanningContext
from ling.domains.agenda.observation import Observation, ObservedFact, ObserveRequest
from ling.domains.agenda.observation_sources import (
    observation_dependencies,
    observation_dependencies_current,
    read_observation,
)
from ling.domains.agenda.timeline import RoutineSnapshot, _persona_situation, build_outline_prompt
from ling.domains.memory.service import MemoryAudience
from ling.domains.memory.sleep_review import _night_life
from ling.domains.presence import service as presence
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, MemoryConsolidationRow, PresenceState, ScheduleSegmentRow
from ling.kernel import self_view
from ling.kernel.attention_state import current_attention
from ling.kernel.materials import ChatScope, MaterialReader
from tests.integration import test_schedule_execution as execution
from tests.integration.test_life_timeline import (
    ACTOR,
    DAY,
    TZ,
    _core,
    _create_member,
    _freeze_dashboard,
    _login,
    _member_client,
)
from tests.integration.test_schedule_execution import END, START
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web
TITLE = "打算沿河堤散步，看看水鸟"
DURING = START + timedelta(minutes=2)


async def _start(env, kind, title, model):
    key = await execution.outline()
    async with session_scope() as db:
        db.add(PresenceState(actor_id=ACTOR, settled_at=START))
        segment = await db.get_one(ScheduleSegmentRow, key)
        segment.kind, segment.title, segment.visibility = kind, title, "actor_private"
    await execution.tick(START)
    await execution.consider(env, model)
    await execution.tick(DURING)
    return key


async def _actual(env, at, mode="solitude", **kwargs):
    settings = replace(env.settings, autonomous_life_enabled=True, agenda_observation_enabled=True)
    req = ObserveRequest(ACTOR, mode, at, TZ, at, at + timedelta(hours=1), budget=2000, **kwargs)
    async with session_scope() as db:
        read = await read_observation(db, req, settings)
        return [item.fact for item in read.facts if item.source == "actual"]


async def test_schedule_active_and_ended_are_distinct_from_original_title(logged_in):
    model = Model({"action": "simulate"})
    key = await _start(logged_in, "walk", TITLE, model)
    assert TITLE in str(model.inputs)
    running, = await _actual(logged_in, DURING)
    assert "正在散步" in running.text and TITLE not in running.text
    assert TITLE in running.explanation and "计划" in running.explanation
    await execution.tick(END)
    row = await execution.one_activity()
    assert row.simulation_action == TITLE
    assert "散步已结束" in row.completion_evidence and "水鸟" not in row.completion_evidence
    async with session_scope() as db:
        assert (await db.get_one(ScheduleSegmentRow, key)).title == TITLE
    for mode in ("solitude", "outline"):
        ended, = await _actual(logged_in, END, mode)
        assert "散步已结束" in ended.text and "水鸟" not in ended.text
        assert TITLE in ended.explanation and "计划" in ended.explanation
    assert not await _actual(logged_in, END, audience="recipient", subject_id=logged_in.subject_id)
    tomorrow = END + timedelta(hours=14)
    observation = Observation((ObservedFact("f1", "actual", ended),), "test")
    prompt = build_outline_prompt(
        persona={}, plan_day=DAY + timedelta(days=1), timezone=TZ, now=END,
        window_start=tomorrow, window_end=tomorrow + timedelta(days=1), not_before=tomorrow,
        routine=RoutineSnapshot(480, 1380, 1, TZ), anchors=[], experiences=[], presence=None,
        places=[], planning=PlanningContext(observation=observation),
    )
    rules, snapshot = prompt.rsplit("输入快照（JSON）：", 1)
    assert '"title":"打算"' not in rules
    assert "可能/打算/也许" not in rules and "intention_proposals" not in rules
    assert "leave_open" in rules and "reserve_time" in rules
    fact, = json.loads(snapshot)["life"]["facts"]
    assert "散步已结束" in fact["text"] and TITLE in fact["explanation"]
    assert "打算" not in fact["text"] and "水鸟" not in fact["text"]


async def test_legacy_summary_is_projected_without_rewriting_or_disclosing_the_plan(logged_in, monkeypatch):
    await _start(logged_in, "walk", TITLE, Model({"action": "simulate"}))
    await execution.tick(END)
    row = await execution.one_activity()
    original = f"kind=simulated_outcome;模拟生活中参与了「{TITLE}」，未核实实际成果"
    async with session_scope() as db:
        (await db.get_one(ActivityRow, row.id)).completion_evidence = original
    at = END + timedelta(minutes=5)
    monkeypatch.setattr(self_view, "utcnow", lambda: at)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    monkeypatch.setattr(living_soul, "datetime", Clock)
    window = (await logged_in.client.post("/v1/sessions", json={"title": "聊聊今天"})).json()["session_id"]
    preview = await logged_in.client.get("/v1/living/self-canon", params={"window_id": window})
    assert preview.status_code == 200 and "散步已结束" in preview.json()["simulation"]
    async with session_scope() as db:
        view, = await ActivityService(db, actor_id=ACTOR).history()
        scope = ChatScope(ACTOR, at, logged_in.subject_id, "win", False, False)
        simulation = (await MaterialReader(db, scope).timeline()).simulation
        assert simulation and not (await MaterialReader(db, replace(scope, is_group=True)).timeline()).simulation
        chat = await self_view.SelfViewBuilder(
            db, actor_id=ACTOR, subject_id=logged_in.subject_id, window_id="win",
        ).build()
        fragment, = [item.text for item in chat.fragments if item.source == "simulated_activity"]
        assert fragment == simulation.action
        night = MemoryConsolidationRow(actor_id=ACTOR, subject_id=logged_in.subject_id, sleep_date=DAY, review_bedtime=at)
        review, = await _night_life(db, night, audience_type=MemoryAudience)
    reflection, = await _actual(logged_in, at)
    for text in (view.completion_evidence, simulation.action, fragment, review.text, reflection.text):
        assert "散步已结束" in text and "打算" not in text and "水鸟" not in text
    assert (await execution.one_activity()).completion_evidence == original
    settings = replace(logged_in.settings, autonomous_life_enabled=True, agenda_observation_enabled=True)
    request = ObserveRequest(ACTOR, "solitude", at, TZ, at, at + timedelta(hours=1))
    old_fact = replace(reflection, text=original.split(";", 1)[1], explanation="", previous_text=None)

    def refs(fact):
        return observation_dependencies(Observation((ObservedFact("f1", "actual", fact),), "test"), request)

    async with session_scope() as db:
        assert await observation_dependencies_current(db, settings, refs(old_fact), now=at)
        assert await observation_dependencies_current(db, settings, refs(reflection), now=at)
        assert not await observation_dependencies_current(db, settings, refs(replace(old_fact, revision="other")), now=at)
        (await db.get_one(ScheduleSegmentRow, row.schedule_segment_id)).source_event_ids = ["agenda_fact:authored:gone"]
    assert not await _actual(logged_in, at)
    async with session_scope() as db:
        assert not (await MaterialReader(db, scope).timeline()).simulation
        assert not await observation_dependencies_current(db, settings, refs(old_fact), now=at)
        assert not await observation_dependencies_current(db, settings, refs(reflection), now=at)


@pytest.mark.parametrize(("kind", "portion", "expected"), [("drink", 100, "喝了水"), ("eat", 40, "吃了一部分")])
async def test_meal_action_reports_only_confirmed_body_result(logged_in, kind, portion, expected):
    model = Model(
        {"action": "body", "kind": kind, "movement": "私人动作"},
        {"subject": "self", "recipient": "self", "outcome": "done" if portion == 100 else "partial",
         "portion": portion, "sensation": "不外传的感受"},
    )
    await _start(logged_in, "meal", "预计吃完午餐并补水", model)
    running, = await _actual(logged_in, DURING)
    assert "进行中" not in running.text and "进行" not in running.kind
    assert running.observed_at == (await execution.one_activity()).simulation_observed_at
    assert not await _actual(logged_in, DURING, audience="recipient", subject_id=logged_in.subject_id)
    async with session_scope() as db:
        attention = await current_attention(db, ACTOR, DURING)
        assert not attention.kind and not attention.resting
    await execution.tick(END)
    row = await execution.one_activity()
    ended, = await _actual(logged_in, END)
    for text in (running.text, row.completion_evidence, ended.text):
        assert expected in text and "午餐" not in text and "私人动作" not in text and "感受" not in text
    assert "已结束" not in running.text and "已结束" in ended.text


async def test_scene_does_not_turn_a_schedule_category_into_a_specific_claim(logged_in, monkeypatch):
    await _start(logged_in, "walk", TITLE, Model({"action": "simulate"}))
    monkeypatch.setattr(self_view, "utcnow", lambda: DURING)
    monkeypatch.setattr(presence, "utcnow", lambda: DURING)
    async with session_scope() as db:
        situation = await _persona_situation(db, ACTOR, DURING)
        availability = (await current_attention(db, ACTOR, DURING)).availability
        assert availability.kind == "errand"  # Leave the notification cadence alone.
        descriptions = [*situation, availability.ordinary.label]
        for subject, group in ((logged_in.subject_id, False), ("another_person", False), ("group", True)):
            view = await self_view.SelfViewBuilder(
                db, actor_id=ACTOR, subject_id=subject, window_id="win", is_group=group,
            ).build()
            descriptions.extend(item.text for item in view.fragments if item.source == "scene")
    assert "模拟" in str(descriptions)
    for text in descriptions:
        assert all(token not in text for token in ("外面办事", "沿河堤", "水鸟", "散步")), text


async def test_dashboard_distinguishes_a_walk_from_its_attention_category(logged_in, monkeypatch):
    key = await _start(logged_in, "walk", TITLE, Model({"action": "simulate"}))
    activity = await execution.one_activity()
    _freeze_dashboard(monkeypatch, DURING)
    monkeypatch.setattr(presence, "utcnow", lambda: DURING)

    async def scene(client):
        return (await _core(client))["presence"]["data"]["scene"]

    owner = await scene(logged_in.client)
    assert owner["state"] == "errand"  # use only for attention
    assert "外出办事" not in owner["note"] and TITLE not in str(owner)
    assert owner["simulation_name"] == "散步"
    assert DURING < datetime.fromisoformat(owner["valid_until"]) <= END
    await _create_member()
    async with _member_client(logged_in) as member:
        await _login(member)
        hidden = await scene(member)
        assert hidden["state"] == "unknown" and not hidden.get("simulation_name")
        async with session_scope() as db:
            (await db.get_one(ScheduleSegmentRow, key)).visibility = "public"
            (await db.get_one(ActivityRow, activity.id)).visibility = "public"
        assert (await scene(member))["simulation_name"] == "散步"
        async with session_scope() as db:
            (await db.get_one(ActivityRow, activity.id)).visibility = "actor_private"
        assert (await scene(member))["state"] == "unknown"

    await execution.tick(END)
    _freeze_dashboard(monkeypatch, END)
    monkeypatch.setattr(presence, "utcnow", lambda: END)
    assert not (await scene(logged_in.client)).get("simulation_name")
    history = (await logged_in.client.get("/v1/activity")).json()["history"]
    record, = [item for item in history if item["activity_id"] == activity.id]
    assert record["simulation_name"] == "散步" and TITLE not in str(record)


async def test_public_schedule_cannot_disclose_a_body_result_to_ordinary_chat(logged_in, monkeypatch):
    model = Model(
        {"action": "body", "kind": "drink", "movement": "私人动作"},
        {"subject": "self", "recipient": "self", "outcome": "done", "portion": 100},
    )
    key = await _start(logged_in, "meal", "预计喝水", model)
    row = await execution.one_activity()
    async with session_scope() as db:
        (await db.get_one(ScheduleSegmentRow, key)).visibility = "public"
        (await db.get_one(ActivityRow, row.id)).visibility = "public"
    monkeypatch.setattr(self_view, "utcnow", lambda: DURING)
    monkeypatch.setattr(presence, "utcnow", lambda: DURING)
    async with session_scope() as db:
        for group in (False, True):
            view = await self_view.SelfViewBuilder(
                db, actor_id=ACTOR, subject_id="another_person", window_id="win", is_group=group,
            ).build()
            scene = [item.text for item in view.fragments if item.source == "scene"]
            assert all(token not in str(scene) for token in ("喝水", "喝了水", "私人动作"))
    await execution.tick(END)
    async with session_scope() as db:
        scope = ChatScope(ACTOR, END, logged_in.subject_id, "win", False, False)
        visible = (await MaterialReader(db, scope).timeline()).simulation
        assert visible and "喝了水" in visible.action
        assert visible.visibility is Visibility.actor_private
        for other in (replace(scope, subject_id="another_person"), replace(scope, is_group=True)):
            assert not (await MaterialReader(db, other).timeline()).simulation
