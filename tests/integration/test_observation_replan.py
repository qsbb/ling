"""Final provider request and real transactions for observation-driven replanning."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from ling.domains.agenda.state_replan import replan_on_observation_change
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    AffectState,
    AgendaObservationItemRow,
    DayPlanRow,
    ProactiveOpportunity,
    ScheduleSegmentRow,
)
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_schedule_replan import (
    ACTOR,
    _at,
    _config,
    _replan,
    _reply,
    _seed_day,
    _seed_replan_call,
    _seed_routine,
    _StubConfig,
)

pytestmark = pytest.mark.w0_web
LABEL = "未经预设的冷凝收集瓶余量"


@pytest.fixture(autouse=True)
def _replan_settings(web_env, monkeypatch):
    # Both replanning paths resolve their settings independently of the web app.
    monkeypatch.setattr("ling.config.get_settings", lambda: web_env.settings)


async def _publish():
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="new.condenser.reserves", enabled=True, revision=1,
            content={"label": LABEL, "unit": "只", "value": 0},
            created_at=_at(18 * 60 + 10), updated_at=_at(18 * 60 + 10),
        ))


class _DecisionRouter:
    """A controlled provider, consuming only the real model messages it receives."""

    def __init__(self, advance=None, move=False, conflict=False):
        self.conflict = conflict
        self.calls = 0
        self.advance = advance
        self.move = move
        self.requests = []

    async def stream(self, *_args, **kwargs):
        self.calls += 1
        assert [m.role for m in kwargs["messages"]] == ["system", "user"]
        material = json.loads(kwargs["messages"][-1].content.rsplit("\n", 1)[1])
        self.requests.append(material)
        fact = next((f for f in material["facts"] if f.get("label") == LABEL and f.get("value") == 0), None)
        result = {
            "decision": "revise" if fact else "keep",
            "items": [{"op": "release", "ref": "c1", "based_on": [fact["id"]]}] if fact else [],
            "reason": "现在不需要另行联系",
        }
        if fact and self.move:
            result["items"][0].update(op="move", window=[_at(20 * 60 + 30).isoformat(),
                                                          _at(21 * 60 + 30).isoformat()])
        if fact and self.conflict:
            result["items"] = [{
                "op": "reserve_time", "title": "打算散步", "kind": "leisure", "based_on": [fact["id"]],
                "window": [_at(19 * 60 + 30).isoformat(), _at(20 * 60).isoformat()],
            }]
        if self.advance:
            await self.advance()
        raw = json.dumps(result, ensure_ascii=False)
        yield ModelChunk(delta=raw), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome()


async def _opp(plan, *, uncertain=False):
    async with session_scope() as db:
        db.add(ProactiveOpportunity(
            id="action-stable-observation", actor_id=ACTOR,
            subject_id="approved-recipient", target_window_id="private-window",
            kind="schedule_contact", reason_code="schedule_contact",
            reason=json.dumps({"motive": "想借一个收集瓶", "cue": "借东西", "topic": None}, ensure_ascii=False),
            state="candidate", created_at=_at(17 * 60), not_before=_at(20 * 60),
            best_until=_at(21 * 60), expires_at=_at(21 * 60), visibility="actor_private",
            source_event_id=f"agenda-plan:{plan}", dedupe_key="one-physical-action",
            delivery_operation_id="ops-possibly-submitted" if uncertain else None,
            delivery_state="uncertain" if uncertain else None,
        ))


async def _state(router, *, minute=18 * 60 + 30):
    async with session_scope() as db:
        return await replan_on_observation_change(
            db, actor_id=ACTOR, now=_at(minute), router=router,
            config_reader=_StubConfig(_config()), lease_owner="test",
        )


async def test_current_activity_blocks_now_but_not_later(web_env):
    await _seed_routine()
    ids = await _seed_day()
    await _publish()
    async with session_scope() as db:
        db.add(ActivityRow(id="running-now", actor_id=ACTOR, state="running", kind="meal",
                           started_at=_at(18 * 60), schedule_segment_id=ids["dinner"]))
    outcome, bad = await _replan(_at(18 * 60 + 30), "我们现在去看电影吧", turn_id="now")
    assert outcome.reason_code == "activity_running"
    assert bad.calls == 0
    outcome, good = await _replan(
        _at(18 * 60 + 30), "我们19:00去看电影吧", turn_id="later",
        responses=[_reply(spans=[(19 * 60, 20 * 60)])],
    )
    assert outcome.state == "accepted", outcome
    assert good.calls == 1
    assert LABEL in good.prompts[0] and "当前忙闲不能当作未来忙闲" in good.prompts[0]
    async with session_scope() as db:
        assert (await db.get(ActivityRow, "running-now")).state == "running"
        assert (await db.get(ScheduleSegmentRow, ids["dinner"])).status == "current"
        assert (await db.get(ScheduleSegmentRow, ids["reading"])).status == "current"


async def test_replan_reads_the_local_self_assessment_once_per_change(web_env):
    await _seed_routine()
    await _seed_day()
    router = _DecisionRouter()
    assert await _state(router) == "no_observation_change"
    assert router.calls == 0

    mood = "期待周末去看芦苇"
    LivingStateStore(web_env.settings.data_dir / LIVING_STATE_FILENAME).update(ACTOR, mood_label=mood)
    assert await _state(router) == "kept"
    assert router.calls == 1
    assert any(mood in fact.get("text", "") for fact in router.requests[0]["facts"])
    assert await _state(router) == "unchanged"
    assert router.calls == 1


async def test_automatic_replan_uses_source_changes_not_decay_as_triggers(web_env, monkeypatch):
    settings = replace(web_env.settings, autonomous_life_enabled=True)
    monkeypatch.setattr("ling.config.get_settings", lambda: settings)
    await _seed_routine()
    await _seed_day()
    t = _at(18 * 60)
    async with session_scope() as db:
        db.add(AffectState(id="gentle", actor_id=ACTOR, emotion="自在", updated_at=t, intensity=0.902,
                           decay_per_hour=0.15))
    router = _DecisionRouter()
    assert await _state(router) == "kept"
    assert await _state(router, minute=18 * 60 + 45) == "unchanged"
    assert router.calls == 1
    first = router.requests[0]
    fact = next(f for f in first["facts"] if f["kind"] == "对自己的感受")
    assert datetime.fromisoformat(fact["sampled_at"]) == t + timedelta(minutes=30)
    assert datetime.fromisoformat(fact["observed_at"]) == t
    assert datetime.fromisoformat(first["free_windows"][0][0]) == _at(22 * 60)
    async with session_scope() as db:
        state = await db.get(AffectState, "gentle")
        state.intensity, state.updated_at = 0.4, t + timedelta(minutes=46)
    assert await _state(router, minute=18 * 60 + 47) == "kept"
    assert router.calls == 2 and router.requests[1]["facts"] != first["facts"]


async def test_replan_rechecks_at_original_sample_but_still_blocks_withdrawal(web_env, monkeypatch):
    from sqlalchemy import update

    settings = replace(web_env.settings, autonomous_life_enabled=True)
    monkeypatch.setattr("ling.config.get_settings", lambda: settings)
    await _seed_routine()
    ids = await _seed_day()
    await _opp(ids["plan"])
    async with session_scope() as db:
        db.add(AffectState(id="steady", actor_id=ACTOR, emotion="自在", updated_at=_at(18 * 60),
                           intensity=0.9, decay_per_hour=0.4))
    clock = [0.0]

    async def advance():
        clock[0] += 110

    monkeypatch.setattr("ling.domains.agenda.state_replan.monotonic", lambda: clock[0])
    router = _DecisionRouter(advance=advance)
    assert await _state(router) == "kept"
    assert await _state(router, minute=18 * 60 + 33) == "unchanged"
    await _publish()

    async def revoke():
        async with session_scope() as db:
            await db.execute(update(AgendaObservationItemRow).where(
                AgendaObservationItemRow.actor_id == ACTOR,
            ).values(enabled=False, revision=2))

    router.advance = revoke
    assert await _state(router, minute=18 * 60 + 35) == "stale"
    async with session_scope() as db:
        assert (await db.get(ProactiveOpportunity, "action-stable-observation")).state == "candidate"
        assert (await db.get(DayPlanRow, ids["plan"])).revision == 1


async def test_failed_observation_does_not_poll_forever_or_consume_other_changes(web_env):
    await _seed_routine()
    await _seed_day()
    state = LivingStateStore(web_env.settings.data_dir / LIVING_STATE_FILENAME)
    state.update(ACTOR, mood_label="期待周末去看芦苇")

    async def fail():
        raise TimeoutError

    router = _DecisionRouter(advance=fail)
    assert await _state(router) == "model_error"
    assert await _state(router, minute=18 * 60 + 31) == "busy"
    assert await _state(router, minute=18 * 60 + 36) == "model_error"
    assert await _state(router, minute=18 * 60 + 42) == "retry_deferred"
    assert router.calls == 2
    router.advance = None
    for offset in range(3):
        state.update(ACTOR, mood_label=f"准备雨天的午餐，想到第{offset + 1}种做法")
        assert await _state(router, minute=18 * 60 + 43 + offset) == "kept"
    assert router.calls == 5


async def test_conflicting_observation_cannot_retry_each_poll(web_env):
    await _seed_routine()
    ids = await _seed_day()
    await _publish()
    router = _DecisionRouter(conflict=True)
    # The response is valid but overlaps the existing 19:00–21:00 work segment.
    assert await _state(router) == "stale"
    assert await _state(router, minute=18 * 60 + 31) == "busy"
    assert await _state(router, minute=18 * 60 + 36) == "stale"
    assert await _state(router, minute=18 * 60 + 42) == "retry_deferred"
    assert router.calls == 2
    async with session_scope() as db:
        assert (await db.get(DayPlanRow, ids["plan"])).revision == 1
        assert (await db.get(ScheduleSegmentRow, ids["work"])).status == "current"


async def test_new_observation_releases_only_identified_action(web_env):
    await _seed_routine()
    ids = await _seed_day()
    await _opp(ids["plan"])
    router = _DecisionRouter()
    assert await _state(router) == "no_observation_change"
    assert router.calls == 0
    for _ in range(3):
        await _seed_replan_call(window_id="other", at=_at(18 * 60), reserved_input=6000)
    await _publish()  # Add to one source only; no previous reference, config, or parser edit.
    assert await _state(router) == "revised"
    assert await _state(router) == "unchanged"
    assert router.calls == 1
    assert LABEL in json.dumps(router.requests[0], ensure_ascii=False)
    assert any(f.get("label") == LABEL and f.get("value") == 0 for f in router.requests[0]["facts"])
    async with session_scope() as db:
        action = await db.get(ProactiveOpportunity, "action-stable-observation")
        assert action.state == "rejected" and action.dedupe_key == "one-physical-action"
        assert (await db.get(DayPlanRow, ids["plan"])).revision == 2
        assert (await db.get(ScheduleSegmentRow, ids["work"])).status == "current"
        assert (await db.get(ScheduleSegmentRow, ids["reading"])).status == "current"


async def test_observation_does_not_edit_unknown_handoff(web_env):
    await _seed_routine()
    ids = await _seed_day()
    await _opp(ids["plan"], uncertain=True)
    await _publish()
    assert await _state(_DecisionRouter()) == "invalid"
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, "action-stable-observation")
        assert row.delivery_state == "uncertain" and row.delivery_operation_id == "ops-possibly-submitted"
        assert (await db.get(DayPlanRow, ids["plan"])).revision == 1


async def test_old_observation_cannot_apply_after_new_plan_version(web_env):
    await _seed_routine()
    ids = await _seed_day()
    await _opp(ids["plan"])
    await _publish()

    async def advance_plan():
        async with session_scope() as db:
            (await db.get(DayPlanRow, ids["plan"], with_for_update=True)).revision = 2

    assert await _state(_DecisionRouter(advance_plan)) == "stale"
    async with session_scope() as db:
        assert (await db.get(ProactiveOpportunity, "action-stable-observation")).state == "candidate"
        assert (await db.get(DayPlanRow, ids["plan"])).revision == 2


async def test_redistributing_window_keeps_action_identity_and_does_not_occupy_time(web_env):
    await _seed_routine()
    ids = await _seed_day()
    await _opp(ids["plan"])
    await _publish()
    assert await _state(_DecisionRouter(move=True)) == "revised"
    async with session_scope() as db:
        row = await db.get(ProactiveOpportunity, "action-stable-observation")
        assert row.not_before == _at(20 * 60 + 30) and row.expires_at == _at(21 * 60 + 30)
        assert row.dedupe_key == "one-physical-action" and row.state == "candidate"
        assert (await db.get(ScheduleSegmentRow, ids["work"])).status == "current"
        assert (await db.get(ScheduleSegmentRow, ids["reading"])).status == "current"


async def test_state_lease_commits_before_model_and_only_winner_calls(web_env):
    await _seed_routine()
    ids = await _seed_day()
    await _opp(ids["plan"])
    await _publish()
    asked, resume = asyncio.Event(), asyncio.Event()

    async def stall():
        asked.set()
        await resume.wait()

    first = _DecisionRouter(stall)
    second = _DecisionRouter()
    running = asyncio.create_task(_state(first))
    try:
        await asyncio.wait_for(asked.wait(), timeout=10)
        assert await asyncio.wait_for(_state(second), timeout=5) == "busy"
        assert second.calls == 0
    finally:
        resume.set()
        result = await asyncio.wait_for(running, timeout=10)
    assert result == "revised" and first.calls == 1
