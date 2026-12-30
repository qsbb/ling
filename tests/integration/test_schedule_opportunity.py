"""A missed opening is different from an explicit choice to skip the scheduled opportunity."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.evidence_kinds import schedule_outcome
from ling.infra.db import session_scope
from ling.infra.models import (
    AgendaObservationControlRow,
    OutboxEvent,
    PresenceState,
    ScheduleSegmentRow,
    Turn,
    Window,
)
from ling.kernel import independent_activity, reflection
from tests.integration.test_schedule_execution import ACTOR, END, START, one_activity, outline, tick
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web
REST = {"action": "rest"}
JOIN = {"action": "simulate"}


@pytest.fixture
async def opening(logged_in, monkeypatch):
    class Clock:
        now = START

    clock = Clock()
    settings = replace(logged_in.settings, autonomous_life_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "utcnow", lambda: clock.now)
    monkeypatch.setattr(reflection, "utcnow", lambda: clock.now)
    await outline()
    await tick(clock.now)
    return clock


async def _offer():
    async with session_scope() as db:
        return (await db.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == independent_activity.CONSIDER,
        ))).one()


async def _claim():
    return await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER)


async def _busy(env, clock):
    async with session_scope() as db:
        db.add(Window(
            id="slot-chat", actor_id=ACTOR, subject_id=env.subject_id, persona_id=env.settings.persona_id,
            title="临时对话", channel="web", visibility="subject_private", origin_status="not_applicable",
        ))
        await db.flush()
        db.add(Turn(
            id="slot-turn", window_id="slot-chat", client_turn_id="test", state="streaming",
            created_at=clock.now, updated_at=clock.now,
        ))


async def _release():
    async with session_scope() as db:
        (await db.get_one(Turn, "slot-turn")).state = "completed"


@pytest.mark.parametrize("blocked", ["turn", "router", "rest"])
async def test_opening_recovers_once_after_availability_returns(logged_in, opening, monkeypatch, blocked):
    model = Model(JOIN)
    if blocked == "turn":
        await _busy(logged_in, opening)
    elif blocked == "rest":
        async with session_scope() as db:
            (await db.get_one(PresenceState, ACTOR)).body = {
                "mode": "rest", "since": START.isoformat(), "generation": 1,
                "until": (START + timedelta(seconds=25)).isoformat(),
            }
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", None if blocked == "router" else model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    event = await _offer()
    assert not model.inputs and not (await one_activity()).started_at
    assert event.state == "pending" and event.attempts == 0 and START < event.available_at < END
    assert not await _claim()
    if blocked == "turn":
        await _release()
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    monkeypatch.setattr(worker, "WORKER_ID", "replacement")
    opening.now = START + timedelta(seconds=30)
    await tick(opening.now)
    claims = [item for item in await asyncio.gather(_claim(), _claim()) if item]
    assert len(claims) == 1 and claims[0].event_id == first.event_id
    assert await worker._run_claim(claims[0])
    current = await one_activity()
    assert schedule_outcome(current) == "simulating" and current.started_at >= opening.now
    assert (await _offer()).state == "done"
    opening.now += timedelta(minutes=5)
    await tick(opening.now)
    assert not await _claim() and len(model.inputs) == 1
    assert "临时对话" not in str(model.inputs)


@pytest.mark.parametrize("result", [REST, JOIN, {}])
async def test_one_fresh_selection_after_an_invalid_local_answer(opening, monkeypatch, result):
    model = Model({}, result)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    waiting = await _offer()
    assert waiting.state == "pending" and not await _claim() and len(model.inputs) == 1
    assert START < waiting.available_at < END
    opening.now = waiting.available_at
    second = await _claim()
    assert second and await worker._run_claim(second)
    assert (await _offer()).state == "done" and len(model.inputs) == 2
    assert model.inputs[0]["当前时间"] != model.inputs[1]["当前时间"]
    if result:
        assert schedule_outcome(await one_activity()) == ("skipped" if result == REST else "simulating")
    else:
        assert not (await one_activity()).started_at
    opening.now += timedelta(minutes=10)
    await tick(opening.now)
    assert not await _claim()


@pytest.mark.parametrize("invalid", [
    {"action": "   "}, {"action": "undefined_selection"}, {**JOIN, "note": "是这样吗"},
])
async def test_unrecognized_or_malformed_local_answer_is_never_an_execution(opening, monkeypatch, invalid):
    model = Model(invalid, REST)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    waiting = await _offer()
    assert not (await one_activity()).started_at
    assert waiting.state == "pending" and "是这样吗" not in str(waiting.payload)
    opening.now = waiting.available_at
    second = await _claim()
    assert second and await worker._run_claim(second)
    assert schedule_outcome(await one_activity()) == "skipped"
    assert len(model.inputs) == 2 and "是这样吗" not in str(model.inputs[1])


@pytest.mark.parametrize("payload_key", ["life_boundary_id", "request_id"])
async def test_unrelated_choices_preserve_their_original_acknowledgement(opening, payload_key):
    async with session_scope() as db:
        event = await db.get_one(OutboxEvent, (await _offer()).id)
        event.payload = {payload_key: "separate"}
    first = await _claim()
    assert first
    opening.now = first.lease_until + timedelta(seconds=1)
    await worker.settle_outbox_event(first, ok=True)
    assert (await _offer()).state == "done"


@pytest.mark.parametrize("changed", ["ended", "rescheduled", "revoked", "paused", "lost_lease"])
async def test_deferred_opportunity_cannot_outlive_its_clock_authority_or_claim(
    logged_in, opening, monkeypatch, changed,
):
    await _busy(logged_in, opening)
    model = Model(JOIN)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    assert (await _offer()).state == "pending"
    opening.now += timedelta(minutes=1)
    await _release()
    current = await one_activity()
    async with session_scope() as db:
        if changed == "ended":
            opening.now = END
        elif changed == "paused":
            db.add(AgendaObservationControlRow(actor_id=ACTOR, autonomous_paused=False, autonomous_epoch=2))
        elif changed in {"rescheduled", "revoked"}:
            block = await db.get_one(ScheduleSegmentRow, current.schedule_segment_id)
            if changed == "rescheduled":
                block.title = "被替换后的另一件事"
            else:
                block.source_event_ids = [*block.source_event_ids, "agenda_fact:authored:withdrawn"]
    claim = await _claim()
    assert claim
    if changed == "lost_lease":
        async with session_scope() as db:
            (await db.get_one(OutboxEvent, claim.event_id)).processed_by = "another"
    await worker._run_claim(claim)
    assert not model.inputs and not (await one_activity()).started_at
    if changed == "lost_lease":
        assert (await _offer()).processed_by == "another"
    else:
        assert (await _offer()).state == "done"


async def test_a_declined_opportunity_is_final_even_across_restarts(opening, monkeypatch):
    model = Model(REST)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    assert schedule_outcome(await one_activity()) == "skipped"
    assert (await _offer()).state == "done"
    for _ in range(3):
        opening.now += timedelta(minutes=5)
        await tick(opening.now)
        assert not await _claim()
    assert len(model.inputs) == 1

async def test_busy_checks_back_off_without_spending_decisions_or_worker_failures(logged_in, opening, monkeypatch):
    model = Model(REST)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _busy(logged_in, opening)
    offers = []
    for _ in range(worker.MAX_ATTEMPTS + 1):
        current = await _claim()
        assert current and await worker._run_claim(current)
        event = await _offer()
        assert event.attempts == 0 and event.state == "pending" and not model.inputs
        assert event.id == current.event_id and event.processed_by is None
        assert not await _claim()
        offers.append(event.available_at - opening.now)
        opening.now = event.available_at
    assert offers == sorted(offers) and offers[0] < offers[-1]
    await _release()
    pending = await _claim()
    assert pending and await worker._run_claim(pending)
    assert schedule_outcome(await one_activity()) == "skipped" and len(model.inputs) == 1


@pytest.mark.parametrize("answer", [REST, JOIN])
async def test_conversation_starting_during_a_choice_cannot_execute_a_stale_action(
    logged_in, opening, monkeypatch, answer,
):
    async def interrupted():
        await _busy(logged_in, opening)
        return answer

    model = Model(interrupted, REST)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    event = await _offer()
    assert not (await one_activity()).started_at
    await _release()
    if answer == REST:
        assert event.state == "done" and len(model.inputs) == 1
    else:
        assert event.state == "pending"
        opening.now = event.available_at
        next_offer = await _claim()
        assert next_offer and await worker._run_claim(next_offer)
        assert len(model.inputs) == 2
    assert schedule_outcome(await one_activity()) == "skipped"


@pytest.mark.parametrize("failure", ["timeout", "transient", "quota", "auth", "permanent"])
async def test_one_later_model_attempt_only_for_transient_service_failures(opening, monkeypatch, failure):
    from ling.ports.model import ModelError, ModelErrorKind

    async def lose_model():
        if failure == "timeout":
            raise TimeoutError
        kind = {
            "transient": ModelErrorKind.unavailable, "quota": ModelErrorKind.quota_exhausted,
            "auth": ModelErrorKind.auth, "permanent": ModelErrorKind.error,
        }[failure]
        raise ModelError(kind, "虚构的本地错误", retriable=failure != "permanent")

    model = Model(lose_model, REST)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    event = await _offer()
    assert "虚构的本地错误" not in str(event.payload)
    if failure in {"auth", "quota", "permanent"}:
        assert event.state == "done" and not await _claim() and len(model.inputs) == 1
        return
    assert event.state == "pending" and not await _claim() and len(model.inputs) == 1
    opening.now = event.available_at
    next_offer = await _claim()
    assert next_offer and await worker._run_claim(next_offer)
    assert schedule_outcome(await one_activity()) == "skipped" and len(model.inputs) == 2


async def test_expired_claim_cannot_run_the_model_or_consume_another_attempt(opening, monkeypatch):
    model = Model(JOIN)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first
    opening.now = first.lease_until + timedelta(seconds=1)
    await worker._run_claim(first)
    assert not model.inputs
    assert await worker.reclaim_expired_outbox_leases() == 1
    next_offer = await _claim()
    assert next_offer and await worker._run_claim(next_offer)
    assert len(model.inputs) == 1 and schedule_outcome(await one_activity()) == "simulating"


async def test_repair_never_queues_a_new_attempt_outside_the_slot(opening, monkeypatch):
    recorded = []
    monkeypatch.setattr(worker.diag, "record", lambda *args, **kwargs: recorded.append((args, kwargs)))
    opening.now = END - timedelta(seconds=2)
    model = Model({})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    first = await _claim()
    assert first and await worker._run_claim(first)
    assert (await _offer()).state == "done" and len(model.inputs) == 1
    assert any(
        args == ("activity", "activity_decision", "degraded") and fields.get("code") == "decision_unavailable"
        and fields.get("owner_only") for args, fields in recorded
    )
    await tick(END)
    assert schedule_outcome(await one_activity()) == "elapsed"
