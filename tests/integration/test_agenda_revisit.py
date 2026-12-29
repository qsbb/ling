"""A voluntary return to one question, using the real planner and isolated persistence."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from ling.domains.activity.service import ActivityService
from ling.domains.agenda import revisit, state_replan, timeline
from ling.domains.presence.outcomes import Proposal, Result
from ling.infra.db import session_scope
from ling.infra.models import (
    ActivityRow,
    AgendaObservationControlRow,
    BodyEpisode,
    DayPlanRow,
    PresenceState,
    ScheduleSegmentRow,
)
from ling.ports.config import ProfileBinding
from tests.integration import test_daily_focus as daily
from tests.integration.test_body_coordination import DONE, body
from tests.integration.test_daily_focus import (
    ACTOR,
    FOCUS,
    MON,
    ZONE,
    _item,
    _outline,
    _request,
    _seed,
)
from tests.integration.test_life_timeline import _insert_activity
from tests.integration.test_schedule_outline import _config, _StubConfig

pytestmark = pytest.mark.w0_web
NOTE = "回头想想下午要不要去看湖。"


def _at(minute=630):
    return timeline.local_minute_instant(MON, minute, ZONE)


def _when(minute=630):
    return {"at": _at(minute).astimezone(ZoneInfo(ZONE)).isoformat(), "note": NOTE}


def _ask(choice="leave_open", minute=630):
    return {"decision": choice, "items": [], "revisit": _when(minute)}


def _with_action():
    cfg = _config()
    binding = ProfileBinding(profile="life.action", provider_id="fake-main", model_id="plan-lite")
    return replace(cfg, profiles={**cfg.profiles, "life.action": binding})


@pytest.fixture()
async def enabled(logged_in, monkeypatch):
    await _seed()
    monkeypatch.setattr("ling.config.get_settings", lambda: logged_in.settings)
    monkeypatch.setattr(daily, "_config", _with_action)
    return logged_in


async def _saved():
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == MON))
        return (plan.outline or {}).get("revisit")


async def _meal():
    async with session_scope() as db:
        return (await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.status == "current", ScheduleSegmentRow.kind == "meal",
        ).order_by(ScheduleSegmentRow.start_at))).all()


def _breakfast(index=2):
    return {
        **_request(
            _item(MON, 790, 820, title="午餐", kind="meal"),
            _item(MON, 550, 575, title="早餐", kind="meal"),
        ),
        "revisit": {"after_eat": index, "note": NOTE},
    }


@pytest.mark.parametrize("decision", ["keep", "leave_open", "revise"])
async def test_choice_can_wait_for_a_time_with_or_without_new_items(enabled, decision):
    payload = _ask(decision)
    if decision == "revise":
        payload.update(_request(_item(MON)))
    outcome, prompts = await _outline(enabled, payload)
    assert outcome.state == "ready" and len(prompts) == 1
    assert "revisit" in prompts[0] and "after_eat" in prompts[0]
    saved = await _saved()
    assert saved["request_id"] and saved["note"] == NOTE and datetime.fromisoformat(saved["at"]) == _at()
    assert "内心推演" not in str(saved)


async def test_original_item_number_survives_sorting_and_has_no_model_supplied_id(enabled):
    outcome, _ = await _outline(enabled, _breakfast())
    assert outcome.state == "ready"
    breakfast, lunch = await _meal()
    saved = await _saved()
    assert saved["segment"] == breakfast.id and lunch.id not in str(saved)
    assert "after_eat" not in saved and "at" not in saved


@pytest.mark.parametrize("bad", [
    {"after_eat": True}, {"after_eat": 0}, {"after_eat": 3}, {"after_eat": "2"},
    {"at": "2030-01-07T12:00"}, {"at": "2030-01-07T12:00+09:00"},
    {"at": "2030-01-08T00:00+08:00"}, {"at": "2030-01-07T12:01:02+08:00"},
    {"at": "2030-01-07T12:00+08:00", "after_eat": 1},
    {"note": "   ", "after_eat": 1}, {"note": "多" * 121, "after_eat": 1},
    {"after_eat": 1, "to": "x"}, {"if": "看心情"}, {"request_id": "self"}, None,
])
async def test_bad_request_never_removes_valid_meals_or_promises_a_return(enabled, bad):
    payload = _breakfast()
    payload["revisit"] = {"note": NOTE, **bad} if bad is not None else None
    outcome, prompts = await _outline(enabled, payload)
    assert outcome.state == "ready" and len(prompts) == 1 and len(await _meal()) == 2
    assert outcome.reason_code == "revisit_not_recorded" and await _saved() is None
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow))
        assert FOCUS not in str(plan.outline) and NOTE not in str(plan.outline)


@pytest.mark.parametrize("gate", ["model", "food", "pause", "observation"])
async def test_offer_only_when_the_corresponding_result_can_be_seen(enabled, monkeypatch, gate):
    if gate == "model":
        monkeypatch.setattr(daily, "_config", _config)
    if gate == "food":
        async with session_scope() as db:
            db.add(PresenceState(actor_id=ACTOR, body={"profile": {"food": False}}))
    if gate == "pause":
        async with session_scope() as db:
            db.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=True))
    if gate == "observation":
        enabled = replace(enabled, settings=replace(enabled.settings, agenda_observation_enabled=False))
    outcome, prompts = await _outline(enabled, _breakfast())
    assert "after_eat" not in prompts[0] and not await _saved()
    assert ("revisit" in prompts[0]) == (gate in {"model", "food"})
    if gate != "observation":
        assert outcome.state == "ready" and len(await _meal()) == 2


async def test_pause_during_offer_fences_the_decision(enabled):
    async def pause():
        async with session_scope() as db:
            db.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=True, autonomous_epoch=1))

    outcome, _ = await _outline(enabled, _ask(), while_waiting=pause)
    assert outcome.state == "busy" and not await _saved()


async def test_adding_a_time_only_does_not_recreate_a_valid_schedule(enabled):
    old, _ = await _outline(enabled, _request(_item(MON)))
    async with session_scope() as db:
        ids = [s.id for s in await daily._segments(db)]
    new, _ = await _outline(enabled, _ask("keep"), force=True)
    assert new.state == "unchanged" and new.reason_code == "revisit_registered"
    assert old.revision == new.revision and (await _saved())["note"] == NOTE
    async with session_scope() as db:
        assert [s.id for s in await daily._segments(db)] == ids and FOCUS in str((await db.scalar(select(DayPlanRow))).outline)


async def _question(minute=605):
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow).where(DayPlanRow.plan_day == MON))
        offered = await revisit.offer(db, ACTOR, _StubConfig(_with_action()), enabled=True)
        return await revisit.read(db, plan, actor_id=ACTOR, now=_at(minute), offered=offered, timezone=ZONE)


async def _record(env, *, kind="eat", outcome="partial", finish=True, meal=0):
    seg = (await _meal())[meal]
    aid = await _insert_activity(started_at=seg.start_at)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, aid)
        row.kind, row.visibility, row.schedule_segment_id = "meal", "actor_private", seg.id
        await db.flush()
        actor = body(db, env)
        now = seg.start_at + timedelta(minutes=5)
        assert await actor.record(
            key="meal-test", now=now, generation=(await actor.view(now))["generation"], segment_id=seg.id,
            activity_id=aid, proposal=Proposal(action="body", kind=kind, movement="私下动作"),
            result=Result.model_validate({**DONE, "outcome": outcome, "portion": 40 if outcome == "partial" else 100}),
        )
    if finish:
        async with session_scope() as db:
            assert await ActivityService(db, actor_id=ACTOR).advance_simulation(seg.id, now=seg.end_at, active=False)
    return aid


@pytest.mark.parametrize("outcome", ["partial", "done"])
async def test_meal_requires_a_current_private_receipt_and_respects_withdrawal(enabled, outcome):
    await _outline(enabled, _breakfast())
    question = await _question(551)
    assert question and not question.due and not question.receipt
    assert await _question(590) is None
    await _record(enabled, outcome=outcome)
    ready = await _question()
    assert ready.due and ready.receipt[-1] == outcome
    material = ready.material(ZoneInfo(ZONE))
    assert "模拟进食" in material["evidence"] and "私下动作" not in str(material)
    assert ("部分" in material["evidence"]) == (outcome == "partial")
    assert all(value not in str(material) for value in (ready.request_id, ready.segment, *ready.receipt[:2]))
    async with session_scope() as db:
        actor = body(db, enabled)
        assert await actor.correct(_at(), (await actor.view(_at()))["generation"], "meal-test", interpretation_only=False)
    assert not await _question()


@pytest.mark.parametrize("wrong", [
    "actor_id", "persona_id", "activity_id", "segment_id", "after_window", "drink", "missing", "unknown",
])
async def test_another_action_or_title_cannot_answer_the_question(enabled, wrong):
    await _outline(enabled, _breakfast())
    if wrong != "missing":
        await _record(enabled, kind="drink" if wrong == "drink" else "eat")
        async with session_scope() as db:
            item = await db.get_one(BodyEpisode, "meal-test")
            if wrong == "after_window":
                item.occurred_at = _at(575)
            elif wrong == "unknown":
                item.result = {"outcome": "unknown"}
            elif wrong != "drink":
                setattr(item, wrong, "different")
    assert await _question() is None


async def _edit(row, *, operation="move", minute=600, duration=25):
    async with session_scope() as db:
        plan = await db.get(DayPlanRow, row.plan_id, with_for_update=True)
        assert await state_replan.edit_future_segment(
            db, plan=plan, row=row, now=_at(502), operation=operation, title=row.title,
            start=_at(minute), end=_at(minute + duration),
        )


async def test_only_a_rigid_move_carries_the_question_with_the_original_item(enabled):
    await _outline(enabled, _breakfast())
    original = await _question(510)
    await _edit((await _meal())[0])
    moved = await _question(511)
    assert moved.request_id == original.request_id and moved.segment != original.segment
    assert (await _meal())[0].id == moved.segment
    await _edit((await _meal())[0], duration=30)
    assert not await _saved() and not await _question(512)


async def test_cancellation_clears_the_note_and_an_unrelated_edit_leaves_it_alone(enabled):
    await _outline(enabled, _breakfast())
    original = await _question(510)
    await _edit((await _meal())[1], operation="cancel")
    assert original == await _question(510)
    await _edit((await _meal())[0], operation="cancel")
    assert not await _saved()


def test_repeated_clock_times_are_distinguishable_and_missing_wall_time_is_rejected():
    zone = ZoneInfo("America/New_York")
    now = datetime(2028, 1, 1, tzinfo=UTC)
    start, end = timeline.plan_day_window(datetime(2028, 11, 5).date(), zone.key)
    first, second = [revisit.local_instant("2028-11-05T01:30" + off, zone, start, end, now)
                     for off in ["-04:00", "-05:00"]]
    assert second - first == timedelta(hours=1)
    assert revisit.local_instant("2028-11-05T01:30-04:00", zone, start, end, first) is None
    start, end = timeline.plan_day_window(datetime(2028, 3, 12).date(), zone.key)
    assert revisit.local_instant("2028-03-12T02:30-05:00", zone, start, end, now) is None
