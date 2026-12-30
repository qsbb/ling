"""A voluntary return to one question, using the real planner and isolated persistence."""
from __future__ import annotations

import asyncio
import json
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
    AgendaObservationCheckpointRow,
    AgendaObservationControlRow,
    AgendaObservationItemRow,
    BehaviorModelCallRow,
    BodyEpisode,
    DayPlanRow,
    OutboxEvent,
    PresenceState,
    ProactiveOpportunity,
    ScheduleSegmentRow,
    SpeakLeaseRow,
    WorkAttempt,
    WorkRow,
)
from ling.ports.agenda import PagePlanningScope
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
from tests.integration.test_schedule_outline import _config, _StubConfig, _StubRouter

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


@pytest.mark.parametrize("rewrite", [True, False])
async def test_outline_cannot_replace_a_new_question_at_the_same_revision(enabled, rewrite):
    first, _ = await _outline(enabled, _ask("keep"))

    async def change_time():
        async with session_scope() as db:
            plan = await db.scalar(select(DayPlanRow))
            assert plan.revision == first.revision
            revised = {**revisit.pending(plan), "request_id": "replacement", "at": _at(790).isoformat()}
            revisit.replace_request(plan, revised, _at(530))

    answer = _request(_item(MON)) if rewrite else _ask("keep", 680)
    result, _ = await _outline(enabled, answer, force=True, while_waiting=change_time)
    assert result.state == "busy" and result.reason_code == "stale_revision"
    assert (await _saved())["request_id"] == "replacement"
    async with session_scope() as db:
        assert not any(row.kind == "leisure" for row in await daily._segments(db))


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


class _Reply(_StubRouter):
    def __init__(self, *choices, wait=None):
        super().__init__([json.dumps(c, ensure_ascii=False) for c in choices])
        self.wait = wait
        self.material = []

    async def stream(self, config, **kwargs):
        assert kwargs["profile"] == "life.plan"
        self.material.append(json.loads(kwargs["messages"][-1].content.rsplit("\n", 1)[1]))
        if self.wait:
            await self.wait()
        async for result in super().stream(config, **kwargs):
            yield result


KEEP = {"decision": "keep", "items": []}


async def _scan(router, minute=635, *, manual=False, job="manual-1", config=None):
    now = _at(minute)
    async with session_scope() as db:
        args = {"actor_id": ACTOR, "now": now, "router": router, "config_reader": config or _StubConfig(_with_action())}
        if not manual:
            return await state_replan.replan_on_observation_change(db, **args)

        async def current(_):
            return True

        plan = await timeline.load_day_plan(db, actor_id=ACTOR, plan_day=MON)
        return await state_replan.review_day(
            db, day=MON, revision=plan.revision, timezone=ZONE, job_id=job, page=PagePlanningScope(now, current), **args,
        )


async def _new_fact():
    async with session_scope() as db:
        db.add(AgendaObservationItemRow(
            actor_id=ACTOR, key="sketchbook", content={"text": "铅笔已经削好了"},
            updated_at=_at(600), created_at=_at(600),
        ))


@pytest.mark.parametrize("choice", ["keep", "leave_open", "need_info", "revise"])
async def test_due_time_is_a_single_decision_even_when_nothing_changed(enabled, choice):
    payload = _ask()
    payload["day_focus"] = FOCUS
    await _outline(enabled, payload)
    router = _Reply(_request(_item(MON)) if choice == "revise" else {"decision": choice, "items": []})
    assert await _scan(router, 620) == "unchanged" and not router.material
    assert await _scan(router) == {"revise": "revised", "need_info": "need_info"}.get(choice, "kept")
    assert len(router.material) == 1 and router.material[0]["day_focus"] == FOCUS
    trigger = router.material[0]["revisit"]
    assert trigger["note"] == NOTE and trigger["due"] and "evidence" not in trigger
    assert "自选时刻" in router.prompts[0] and "revisit.evidence" not in router.prompts[0]
    assert not await _saved()
    assert await _scan(router, 652) == "unchanged" and len(router.material) == 1


async def test_due_change_and_question_combine_without_a_follow_up_or_new_timer(enabled):
    await _outline(enabled, _ask())
    await _new_fact()
    router = _Reply({**_request(_item(MON)), "revisit": _when(720)})
    assert await _scan(router) == "revised"
    assert "铅笔已经削好了" in router.prompts[0] and NOTE in router.prompts[0]
    assert not await _saved() and await _scan(router, 750) == "unchanged"
    assert len(router.material) == 1


@pytest.mark.parametrize("manual_first", [False, True])
async def test_manual_and_automatic_share_a_committed_claim(enabled, manual_first):
    await _outline(enabled, _ask())
    await _new_fact()
    loser = _Reply(KEEP)

    async def race():
        assert await asyncio.wait_for(_scan(loser, manual=not manual_first), timeout=3) == "busy"

    winner = _Reply(KEEP, wait=race)
    assert await _scan(winner, manual=manual_first) == ("keep" if manual_first else "kept")
    assert not loser.material and not await _saved()
    assert await _scan(loser, 650) == "unchanged" and not loser.material
    async with session_scope() as db:
        cursor = await db.get_one(AgendaObservationCheckpointRow, (ACTOR, MON))
        assert cursor.generation == 1 and not cursor.pending_stamp and not cursor.lease_until
        assert len(list(await db.scalars(select(BehaviorModelCallRow)))) == 2


@pytest.mark.parametrize("event", ["pause", "working", "withdraw", "later", "changed"])
async def test_late_result_cannot_consume_a_question_with_new_authority_or_evidence(enabled, monkeypatch, event):
    await _outline(enabled, _breakfast())
    await _record(enabled)
    clock = [0.0]
    monkeypatch.setattr(state_replan, "monotonic", lambda: clock[0])

    async def change():
        if event == "later":
            clock[0] = 24 * 3600
        elif event == "working":
            await _insert_activity(started_at=_at(633))
        else:
            async with session_scope() as db:
                if event == "pause":
                    db.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=True, autonomous_epoch=1))
                if event == "withdraw":
                    (await db.get_one(BodyEpisode, "meal-test")).invalidated_at = _at(635)
                if event == "changed":
                    row = await db.scalar(select(DayPlanRow))
                    other = {**revisit.pending(row), "request_id": "replacement"}
                    revisit.replace_request(row, other, _at(635))

    router = _Reply(_request(_item(MON)), wait=change)
    assert await _scan(router) == "stale"
    saved = await _saved()
    assert saved and (event != "changed" or saved["request_id"] == "replacement")
    async with session_scope() as db:
        assert (await db.scalar(select(DayPlanRow))).revision == 1
        assert daily.OTHER not in str([s.title for s in await daily._segments(db)])


@pytest.mark.parametrize("delay,expected", [(0, 636), (30.45, 636), (60, 637), (70, 637)])
async def test_immediate_reservation_uses_only_full_minutes_left_in_the_requested_window(
    enabled, monkeypatch, delay, expected,
):
    await _outline(enabled, _ask())
    clock = [0.0]
    monkeypatch.setattr(state_replan, "monotonic", lambda: clock[0])

    async def wait():
        clock[0] += delay

    router = _Reply(_request(_item(MON, 635, 665)), wait=wait)
    assert await _scan(router, 635) == "revised"
    async with session_scope() as db:
        item, = [r for r in await daily._segments(db) if r.title == daily.OTHER]
        assert item.start_at == _at(expected) and item.end_at == _at(665)
    assert len(router.material) == 1 and not await _saved()


@pytest.mark.parametrize("start,end,delay", [(635, 636, 31), (636, 655, 62), (640, 650, 450)])
async def test_missed_window_or_specific_later_minute_cannot_be_extended_or_backdated(
    enabled, monkeypatch, start, end, delay,
):
    await _outline(enabled, _ask())
    clock = [0.0]
    monkeypatch.setattr(state_replan, "monotonic", lambda: clock[0])

    async def wait():
        clock[0] += delay

    assert await _scan(_Reply(_request(_item(MON, start, end)), wait=wait), 635) == "stale"
    assert await _saved()
    async with session_scope() as db:
        assert daily.OTHER not in str([s.title for s in await daily._segments(db)])


async def test_simulated_meal_waits_for_attention_and_consumes_only_one_decision(enabled):
    await _outline(enabled, _breakfast())
    router = _Reply(KEEP)
    await _record(enabled, finish=False)
    await _scan(router, 565)
    assert not router.material and await _saved()
    seg = (await _meal())[0]
    async with session_scope() as db:
        assert await ActivityService(db, actor_id=ACTOR).advance_simulation(seg.id, now=seg.end_at, active=False)
    assert await _scan(router, 580) == "kept"
    trigger = router.material[0]["revisit"]
    assert trigger["due"] and trigger["evidence"] == "有过部分模拟进食"
    assert "revisit.evidence" in router.prompts[0] and "已经核验" in router.prompts[0]
    assert "没有模拟进食证据" not in router.prompts[0] and router.prompts[0].count("有过部分模拟进食") == 1
    assert "私下动作" not in router.prompts[0] and seg.id not in router.prompts[0]
    assert await _scan(router, 600) == "unchanged" and not await _saved()
    assert len(router.material) == 1


async def test_drinking_clears_a_meal_request_without_asking_the_question(enabled):
    await _outline(enabled, _breakfast())
    await _record(enabled, kind="drink", finish=False)
    router = _Reply(KEEP)
    await _scan(router, 566)
    assert not await _saved() and all(NOTE not in str(item) for item in router.material)


@pytest.mark.parametrize("during", [False, True])
@pytest.mark.parametrize("independent", [False, True])
async def test_drink_and_activity_end_do_not_request_another_opinion_by_themselves(enabled, during, independent):
    await _outline(enabled, _breakfast())
    aid = await _record(enabled, kind="drink", finish=not during)
    router = _Reply(KEEP, KEEP)
    if during:
        await _scan(router, 565)
        assert not router.prompts and not await _saved()
        seg = (await _meal())[0]
        async with session_scope() as db:
            assert await ActivityService(db, actor_id=ACTOR).advance_simulation(seg.id, now=seg.end_at, active=False)
    if independent:
        await _new_fact()
    await _scan(router, 605)
    assert not await _saved()
    assert len(router.material) == int(independent)
    if independent:
        assert "铅笔已经削好了" in router.prompts[0] and "喝了一部分水" in router.prompts[0]
        assert NOTE not in router.prompts[0] and aid not in router.prompts[0]
    assert await _scan(router, 611) == "unchanged"
    assert len(router.material) == int(independent)
    if not independent:
        await _new_fact()
        assert await _scan(router, 615) == "kept"
        assert "铅笔已经削好了" in router.prompts[0] and "喝了一部分水" in router.prompts[0]


async def test_failed_return_waits_for_manual_or_new_evidence_after_one_retry(enabled):
    await _outline(enabled, _ask())
    router = _Reply({}, {}, KEEP)
    assert await _scan(router) == "invalid" and await _saved()
    assert await _scan(router, 638) == "busy"
    assert await _scan(router, 641) == "invalid"
    assert await _scan(router, 650) == "retry_deferred" and await _saved()
    assert len(router.material) == 2
    assert await _scan(router, 651, manual=True) == "keep"
    assert not await _saved() and len(router.material) == 3


async def test_callback_crash_recovery_is_fenced_by_the_claim_lease(enabled):
    await _outline(enabled, _ask())

    async def stop():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _scan(_Reply(KEEP, wait=stop))
    retry = _Reply(KEEP)
    assert await _scan(retry, 636) == "busy" and not retry.material
    assert await _scan(retry, 665) == "kept" and not await _saved()
    assert await _scan(retry, 675) == "unchanged" and len(retry.material) == 1


@pytest.mark.parametrize("choice", ["keep", "leave_open"])
async def test_manual_refresh_can_register_replace_keep_and_drop_only_a_visible_request(enabled, choice):
    await _outline(enabled, _request(_item(MON)))
    router = _Reply(_ask(choice, 780), KEEP, _ask("keep", 950), {**KEEP, "revisit": None}, {**KEEP, "revisit": None})
    assert await _scan(router, manual=True) == "revisit_registered"
    initial = await _saved()
    assert initial and "revisit" not in router.material[0] and "revisit:null" not in router.prompts[0]
    assert await _scan(router, manual=True, job="2") == "keep"
    assert await _saved() == initial
    assert router.material[1]["revisit"]["due"] is False and "revisit:null" in router.prompts[1]
    assert await _scan(router, manual=True, job="3") == "revisit_registered"
    assert (await _saved())["request_id"] != initial["request_id"]
    assert await _scan(router, manual=True, job="4") == "revisit_cancelled"
    assert not await _saved()
    assert await _scan(router, manual=True, job="5") == "revisit_not_recorded"
    async with session_scope() as db:
        plan = await db.scalar(select(DayPlanRow))
        cursor = await db.get_one(AgendaObservationCheckpointRow, (ACTOR, MON))
        assert plan.revision == 1 and FOCUS in str(plan.outline) and cursor.generation == 0


async def test_manual_meal_points_to_real_ordinal_when_a_noop_is_omitted(enabled):
    await _outline(enabled, _request(_item(MON)))
    window = _item(MON)["window"]

    class Returning(_Reply):
        async def stream(self, config, **kwargs):
            material = json.loads(kwargs["messages"][-1].content.rsplit("\n", 1)[1])
            ref = next(r["id"] for r in material["plan"] if r["title"] == daily.OTHER)
            self._responses = [json.dumps({
                "decision": "revise", "items": [
                    {"op": "move", "ref": ref, "window": window, "based_on": []},
                    _item(MON, 790, 815, kind="meal", title="吃午饭"),
                ], "revisit": {"after_eat": 2, "note": NOTE},
            })]
            async for part in super().stream(config, **kwargs):
                yield part

    assert await _scan(Returning(), manual=True) == "revised"
    assert (await _saved())["segment"] == (await _meal())[0].id


@pytest.mark.parametrize("block", ["sleep", "rest", "speaking", "pause"])
async def test_do_not_wake_or_interrupt_and_resume_after_rechecking_the_condition(enabled, block):
    await _outline(enabled, _ask())
    router = _Reply(KEEP)
    async with session_scope() as db:
        if block == "pause":
            db.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=True, autonomous_epoch=1))
        elif block == "speaking":
            db.add(SpeakLeaseRow(actor_id=ACTOR, window_id="w", turn_id="t", expires_at=_at(645)))
        else:
            db.add(PresenceState(actor_id=ACTOR, body={
                "mode": block, "generation": 1, "since": _at(600).isoformat(), "until": _at(645).isoformat(),
            }))
    assert await _scan(router) == ("autonomous_paused" if block == "pause" else "busy")
    assert not router.material and await _saved()
    if block == "pause":
        async with session_scope() as db:
            control = await db.get_one(AgendaObservationControlRow, ACTOR)
            control.autonomous_paused, control.autonomous_epoch = False, 2
    assert await _scan(router, 650) == "kept" and len(router.material) == 1


async def test_no_private_contact_data_or_operations_in_a_question_only_review(enabled):
    plan, _ = await _outline(enabled, _ask())
    async with session_scope() as db:
        db.add(ProactiveOpportunity(
            id="unrelated-slot", actor_id=ACTOR, subject_id="other-person", target_window_id="private-contact",
            kind="schedule_contact", reason_code="schedule_contact",
            reason=json.dumps({"motive": "借一叠白纸", "cue": "借东西", "topic": None}, ensure_ascii=False),
            state="candidate", created_at=_at(600), not_before=_at(850), best_until=_at(870),
            expires_at=_at(870), visibility="actor_private", source_event_id=f"agenda-plan:{plan.plan_id}",
            dedupe_key="independent", delivery_operation_id="external-op", delivery_state="uncertain",
        ))
    router = _Reply({"decision": "revise", "items": [{"op": "release", "ref": "c1", "based_on": []}]}, KEEP, KEEP)
    assert await _scan(router) == "invalid" and await _saved()
    assert all(k not in router.prompts[0] for k in ("借一叠白纸", "联系执行记录", "c1", "private-contact", "other-person"))
    assert await _scan(router, 642) == "kept" and not await _saved()
    assert await _scan(router, 647) == "kept" and len(router.material) == 3
    assert "联系执行记录" in router.prompts[2] and NOTE not in router.prompts[2]
    async with session_scope() as db:
        assert (await db.get_one(ProactiveOpportunity, "unrelated-slot")).state == "candidate"


async def test_expiry_clears_the_private_note_even_if_the_scanner_missed_midnight(enabled):
    await _outline(enabled, _ask())
    async with session_scope() as db:
        router = _Reply(KEEP)
        assert await state_replan.replan_on_observation_change(
            db, actor_id=ACTOR, now=_at() + timedelta(days=1), router=router, config_reader=_StubConfig(_with_action()),
        ) == "no_plan"
    assert not await _saved() and not router.material


async def test_old_worker_cannot_win_after_a_reclaimed_generation(enabled):
    await _outline(enabled, _ask())
    late = _Reply(KEEP)

    async def expire():
        assert await _scan(late, 671) == "kept"

    assert await _scan(_Reply(_request(_item(MON)), wait=expire)) == "stale"
    async with session_scope() as db:
        cursor = await db.get_one(AgendaObservationCheckpointRow, (ACTOR, MON))
        assert cursor.generation == 2 and not cursor.pending_stamp
        assert (await db.scalar(select(DayPlanRow))).revision == 1
        assert sorted(await db.scalars(select(BehaviorModelCallRow.state))) == ["committed", "committed", "expired"]
    assert not await _saved() and len(late.material) == 1


@pytest.mark.parametrize("occupied", ["solitude", "work"])
async def test_inflight_thinking_yields_only_when_the_real_lease_ends(enabled, occupied):
    await _outline(enabled, _ask())
    async with session_scope() as db:
        if occupied == "solitude":
            db.add(OutboxEvent(
                id="offer_gap_qa", topic="activity.intent.consider", state="in_flight", processed_by="runner",
                payload={"actor_id": ACTOR, "life_boundary_id": "gap_qa"}, available_at=_at(646),
            ))
        else:
            db.add(WorkRow(
                id="w", actor_id=ACTOR, request_key="one", fingerprint="first", source={"kind": "life"},
                objective="看一封信", requirements="自己慢慢看", state="thinking", wake_at=_at(646), budget=2,
            ))
            await db.flush()
            db.add(WorkAttempt(
                id="attempt", work_id="w", revision=1, epoch=1, state="active", runner="self", expires_at=_at(646),
            ))
    router = _Reply(KEEP)
    assert await _scan(router) == "busy"
    assert not router.material and await _saved()
    assert await _scan(router, 647) == "kept" and not await _saved()
