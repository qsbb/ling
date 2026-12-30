"""A lost model opportunity must never replay an action, lookup or voluntary decision."""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.infra.db import session_scope
from ling.infra.models import AgendaObservationControlRow, IdempotencyKey, OutboxEvent
from ling.kernel import life_boundary, reflection, solitude
from ling.ports.model import ModelError, ModelErrorKind
from tests.integration.test_gap_solitude_life import NOTE, OBSERVATION
from tests.integration.test_gap_solitude_life import gap as gap  # noqa: F401
from tests.integration.test_schedule_opportunity import _busy, _release
from tests.integration.test_solitude import _desk, _history
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web
PASS = {"decision": "pass", "basis": []}
KEEP = {"decision": "keep", "basis": [], "note": NOTE}
SAVE = {"decision": "choose", "ref": "o1", "basis": ["n1"]}


async def _issue(clock, monkeypatch):
    monkeypatch.setattr(reflection, "utcnow", lambda: clock.now)
    async with session_scope() as db:
        assert await life_boundary.offer_if_free(db, worker.get_settings(), now=clock.now)
    claim = await _next()
    assert claim and claim.payload.get("life_boundary_id")
    return claim


async def _next():
    return await worker.claim_next_outbox_event(only_topic=life_boundary.TOPIC)


async def _event(claim):
    async with session_scope() as db:
        return await db.get_one(OutboxEvent, claim.event_id)


async def _result(claim):
    async with session_scope() as db:
        return (await db.scalars(select(IdempotencyKey.result_ref).where(
            IdempotencyKey.scope == solitude.TRIGGER,
            IdempotencyKey.key == claim.payload["life_boundary_id"],
        ))).one_or_none()


async def _recover(claim, clock, monkeypatch):
    waiting = await _event(claim)
    assert waiting.state == "pending" and waiting.attempts == 0
    assert clock.now < waiting.available_at < datetime.fromisoformat(claim.payload["end_at"])
    assert not await _next()
    assert NOTE not in str(waiting.payload)
    clock.now = waiting.available_at
    monkeypatch.setattr(worker, "WORKER_ID", "new-process")
    owner, = [ticket for ticket in await asyncio.gather(_next(), _next()) if ticket]
    assert owner.event_id == claim.event_id and await worker._run_claim(owner)
    assert (await _event(owner)).state == "done" and not await _next()
    async with session_scope() as db:
        assert not await life_boundary.offer_if_free(db, worker.get_settings(), now=clock.now)


@pytest.mark.parametrize("kind", ["busy", "model"])
async def test_gap_can_wait_for_a_real_chance_before_spending_its_ticket(logged_in, gap, route, monkeypatch, kind):
    claim = await _issue(route, monkeypatch)
    if kind == "busy":
        await _busy(logged_in, route)
    else:
        monkeypatch.setattr(worker, "_MEMORY_ROUTER", None)
    assert await worker._run_claim(claim)
    assert not route.calls and not await _result(claim)
    if kind == "busy":
        await _release()
    model = Model(KEEP)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    await _recover(claim, route, monkeypatch)
    assert len(model.inputs) == 1 and "临时对话" not in str(model.inputs)
    assert len(await _history()) == 1 and await _result(claim) == "keep"


@pytest.mark.parametrize("kind", ["timeout", "busy_provider", "empty", "quota", "auth", "permanent", "pass", "unknown_ref"])
async def test_gap_reasks_only_after_a_correctable_failure(gap, route, monkeypatch, kind):
    async def respond():
        if kind == "timeout":
            raise TimeoutError
        if kind == "pass":
            return PASS
        if kind == "unknown_ref":
            return {**SAVE, "ref": "other"}
        if kind == "empty":
            return {}
        code = {
            "busy_provider": ModelErrorKind.unavailable, "quota": ModelErrorKind.quota_exhausted,
            "auth": ModelErrorKind.auth, "permanent": ModelErrorKind.error,
        }[kind]
        raise ModelError(code, "未公开的错误", retriable=kind != "permanent")

    model = Model(respond, KEEP)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    claim = await _issue(route, monkeypatch)
    assert await worker._run_claim(claim)
    assert len(model.inputs) == 1 and not await _history()
    if kind in {"timeout", "busy_provider", "empty"}:
        await _recover(claim, route, monkeypatch)
        assert await _result(claim) == "keep"
        assert len(await _history()) == 1 and len(model.inputs) == 2
        assert model.inputs[0]["now"] != model.inputs[1]["now"]
        assert "未公开的错误" not in str(model.inputs)
    else:
        assert (await _event(claim)).state == "done"
        assert await _result(claim) == {"pass": "pass", "unknown_ref": "invalid_response"}.get(kind, "error")


@pytest.mark.parametrize("answer", [SAVE, PASS, {}])
async def test_extra_note_cannot_create_a_draft_or_be_carried_to_the_new_choice(
    logged_in, gap, route, monkeypatch, answer,
):
    desk = _desk(logged_in)[0].parent
    await gap(KEEP)
    route.now += timedelta(days=1)
    claim = await _issue(route, monkeypatch)
    model = Model({**SAVE, "note": "不能把错误答案当正文"}, answer)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    assert await worker._run_claim(claim)
    assert not list(desk.glob("derived-*"))
    assert await _result(claim) == "invalid_response"
    await _recover(claim, route, monkeypatch)
    assert len(model.inputs) == 2 and "不能把错误答案当正文" not in str(model.inputs[1])
    files = list(desk.glob("derived-*.md"))
    if answer == SAVE:
        assert len(files) == 1 and files[0].read_text() == NOTE
    else:
        assert not files and await _result(claim) == ("pass" if answer == PASS else "invalid_response")
    route.now += timedelta(minutes=10)
    assert not await _next()


@pytest.mark.parametrize("change", ["source", "paused", "time", "lease", "replayed"])
async def test_a_changed_source_boundary_or_claim_cannot_reopen_the_previous_choice(
    logged_in, gap, route, monkeypatch, change,
):
    body = {"key": "window-test", "text": "展台旁有三只白鹭。"}
    assert (await logged_in.client.put(OBSERVATION, json=body)).status_code == 200
    model = Model({}, KEEP)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    claim = await _issue(route, monkeypatch)
    assert await worker._run_claim(claim)
    assert body["text"] in str(model.inputs)
    pending = await _event(claim)
    assert pending.state == "pending"
    route.now = pending.available_at
    if change == "source":
        assert (await logged_in.client.put(OBSERVATION, json={
            **body, "enabled": False, "expected_revision": 1,
        })).status_code == 200
    elif change == "paused":
        async with session_scope() as db:
            db.add(AgendaObservationControlRow(actor_id=worker.get_settings().actor_id, autonomous_paused=True))
    elif change == "time":
        route.now = datetime.fromisoformat(claim.payload["end_at"])
    second = await _next()
    assert second
    if change == "lease":
        route.now = second.lease_until + timedelta(seconds=1)
    elif change == "replayed":
        async with session_scope() as db:
            key = await db.scalar(select(IdempotencyKey).where(
                IdempotencyKey.scope == solitude.TRIGGER,
                IdempotencyKey.key == claim.payload["life_boundary_id"],
            ))
            key.result_ref = "pass"
    assert await worker._run_claim(second)
    assert len(model.inputs) == 1 and not await _history()
    if change == "lease":
        assert await worker.reclaim_expired_outbox_leases() == 1
        fresh = await _next()
        assert fresh and await worker._run_claim(fresh)
        assert len(model.inputs) == 2 and await _result(claim) == "keep"
    else:
        assert (await _event(claim)).state == "done"


async def test_never_restart_an_already_performed_private_lookup(logged_in, gap, route, monkeypatch):
    _desk(logged_in)
    claim = await _issue(route, monkeypatch)
    model = Model({"decision": "read", "ref": "r1", "basis": []}, {})
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    assert await worker._run_claim(claim)
    assert len(model.inputs) == 2 and await _result(claim) == "invalid_response"
    assert (await _event(claim)).state == "done" and not await _next()


@pytest.mark.parametrize("opportunity", ["schedule", "gap"])
async def test_worker_crash_after_correction_cannot_charge_a_third_model_call(
    gap, route, monkeypatch, opportunity,
):
    from tests.integration.test_schedule_execution import START, outline, tick

    model = Model({}, {}, KEEP)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    if opportunity == "schedule":
        route.now = START
        monkeypatch.setattr(reflection, "utcnow", lambda: route.now)
        await outline()
        await tick(route.now)
        claim = await _next()
    else:
        claim = await _issue(route, monkeypatch)
    assert claim and await worker._run_claim(claim)
    pending = await _event(claim)
    assert pending.state == "pending"
    route.now = pending.available_at
    retry = await _next()
    assert retry

    async def crash(*args, **kwargs):
        raise RuntimeError("exit before ack")

    with monkeypatch.context() as short:
        short.setattr(worker, "settle_outbox_event", crash)
        with pytest.raises(RuntimeError, match="exit before ack"):
            await worker._run_claim(retry)
    assert len(model.inputs) == 2
    route.now = retry.lease_until + timedelta(seconds=1)
    assert await worker.reclaim_expired_outbox_leases() == 1
    monkeypatch.setattr(worker, "WORKER_ID", "new-process")
    replacement = await _next()
    assert replacement and await worker._run_claim(replacement)
    assert (await _event(claim)).state == "done"
    assert len(model.inputs) == 2 and not await _history()


async def test_busy_before_a_correction_keeps_the_last_unused_opportunity(logged_in, gap, route, monkeypatch):
    model = Model({}, PASS)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", model)
    claim = await _issue(route, monkeypatch)
    assert await worker._run_claim(claim)
    route.now = (await _event(claim)).available_at
    await _busy(logged_in, route)
    busy = await _next()
    assert busy and await worker._run_claim(busy)
    assert len(model.inputs) == 1
    await _release()
    await _recover(claim, route, monkeypatch)
    assert len(model.inputs) == 2 and await _result(claim) == "pass"
