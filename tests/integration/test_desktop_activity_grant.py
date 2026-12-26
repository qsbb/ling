"""Run approved Notepad activities from the real life worker to its fact view."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from ling import worker
from ling.api.routes import desktop
from ling.domains.evidence_kinds import schedule_outcome
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, OutboxEvent, Persona, ScheduleSegmentRow
from ling.kernel.desktop_activity import AUTONOMY_TOPIC, RECHECK_DELAY
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration.test_activity_boundaries import DAY, _at, _freeze, _seed_day, _seed_routine
from tests.integration.test_desktop_tasks import PATH, POLL, _claim, _report
from tests.integration.test_desktop_tasks import linked as linked

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("outcome", [
    "verified", "rest", "chose_rest", "invalid", "revoked", "revoked_during_choice",
    "changed_during_choice", "expired", "locked", "mismatch", "missing_query",
])
async def test_life_worker_spends_one_grant_and_records_only_verified_activity(
    linked, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    owner, companion = linked
    clock = _at(10 * 60)
    _freeze(monkeypatch, clock)
    monkeypatch.setattr(desktop, "utcnow", lambda: clock)
    ids = await _seed_day()
    await _seed_routine()
    persona_text = "你喜欢在上午写短文，也会按自己的状态安排休息。"
    async with session_scope() as session:
        segment = await session.get(ScheduleSegmentRow, ids["work"])
        assert segment is not None
        segment.kind = "rest" if outcome == "rest" else "hobby"
        persona_id = worker.get_settings().persona_id
        persona = await session.get(Persona, persona_id)
        if persona is None:
            session.add(Persona(id=persona_id, system_prompt=persona_text))
        else:
            persona.system_prompt = persona_text

    request_id = str(uuid4())
    note = "今夜记下三颗星\n春天要去天台。"
    expires = clock + timedelta(seconds=8 if outcome == "expired" else 120)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[list] = []
    paused_choice = outcome in {"revoked_during_choice", "changed_during_choice"}

    async def stream(config, *, profile, messages, **kwargs):
        assert profile == "life.action" and kwargs["allow_fallback"] is False
        assert note not in str(messages)
        assert persona_text in messages[1].content
        calls.append(messages)
        if paused_choice:
            started.set()
            await release.wait()
        output = {
            "rest": '{"action":"write"}',
            "chose_rest": '{"action":"rest"}',
            "invalid": "我去写一段吧",
            "missing_query": '{"action":"search"}',
        }.get(outcome, '{"action":"write"}')
        yield ModelChunk(delta=output), StreamOutcome()
        yield ModelChunk(done=True, finish_reason="stop"), StreamOutcome(text=output)

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=stream))
    body = {
        "request_id": request_id,
        "start_at": (clock - timedelta(seconds=10)).isoformat(),
        "end_at": expires.isoformat(),
        "text": note,
    }
    stored = await owner.put(f"{PATH}/autonomy", json=body)
    assert stored.status_code == 200, stored.text
    assert stored.json()["grant"]["decision"] == "pending"
    assert (await companion.post(POLL, json={"ready": True})).json() == {"task": None}
    await worker.handle_life_tick({})
    await worker.handle_life_tick({})
    pending = (await owner.get(f"{PATH}/autonomy")).json()["grant"]
    assert pending["decision"] == "deciding"
    assert (await owner.get(PATH)).json()["tasks"] == [] and calls == []
    drain = asyncio.create_task(worker.drain_outbox(only_topic=AUTONOMY_TOPIC))
    if paused_choice:
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if outcome == "revoked_during_choice":
                revoked = await asyncio.wait_for(owner.delete(f"{PATH}/autonomy"), timeout=3)
                assert revoked.json()["grant"]["decision"] == "revoked"
            else:
                async with session_scope() as session:
                    leaf = await session.get(ScheduleSegmentRow, ids["work"])
                    assert leaf is not None
                    leaf.kind = "work"
        finally:
            release.set()
    assert await asyncio.wait_for(drain, timeout=8) == 1
    assert len(calls) == 1
    state = (await owner.get(f"{PATH}/autonomy")).json()["grant"]
    decision = {
        "rest": "queued", "chose_rest": "rest", "invalid": "pending", "missing_query": "pending",
        "revoked_during_choice": "revoked", "changed_during_choice": "queued",
    }.get(outcome, "queued")
    assert state["decision"] == decision
    async with session_scope() as session:
        offer, = (await session.scalars(select(ActivityRow).where(ActivityRow.schedule_segment_id == ids["work"]))).all()
        assert schedule_outcome(offer) == {"queued": "delegated", "rest": "skipped"}.get(decision, "pending")

    if decision != "queued":
        assert await _claim(companion) is None
        assert (await owner.get(PATH)).json()["tasks"] == []
    else:
        task = await _claim(companion)
        assert task["id"] == request_id and task["text"] == note
        assert await _report(companion, task, "opened")
        assert await _report(companion, task, "written")
        if outcome == "expired":
            assert task["lease_seconds"] == 8
            clock += timedelta(seconds=9)
        elif outcome == "revoked":
            removed = await owner.delete(f"{PATH}/autonomy")
            assert removed.status_code == 200 and removed.json()["grant"]["decision"] == "revoked"
        elif outcome == "locked":
            await companion.post(POLL, json={"ready": False})
        elif outcome == "verified":
            clock += timedelta(seconds=1)
        assert await _report(
            companion, task, "verified", readback="不同的内容" if outcome == "mismatch" else note,
        ) is (outcome in {"verified", "mismatch", "rest", "changed_during_choice"})
        assert not await _report(companion, task, "verified", readback=note)
        all_tasks = (await owner.get(PATH)).json()["tasks"]
        recorded, = all_tasks
        assert recorded["source"] == "life" and recorded["source_segment_id"] == ids["work"]
        expected = {
            "verified": ("succeeded", None),
            "rest": ("succeeded", None),
            "changed_during_choice": ("succeeded", None),
            "revoked": ("interrupted", "authorization_revoked"),
            "expired": ("interrupted", "authorization_expired"),
            "locked": ("interrupted", "desktop_unavailable"),
            "mismatch": ("failed", "readback_mismatch"),
        }
        assert (recorded["state"], recorded["reason"]) == expected[outcome]
        await worker.handle_life_tick({})
        assert (await owner.get(PATH)).json()["tasks"] == all_tasks

    async with session_scope() as session:
        facts = list(await session.scalars(select(ActivityRow).where(ActivityRow.origin == "tool_receipt", ActivityRow.state == "completed")))
        assert len(facts) == (1 if outcome in {"verified", "rest", "changed_during_choice"} else 0)
        if facts:
            fact, = facts
            assert fact.state == "completed" and fact.kind == "writing"
            assert fact.completion_evidence.startswith("kind=observed;")
            assert fact.checkpoint == {"desktop_task_id": request_id}
    library = await owner.get("/v1/memory", params={"view": "library", "object_id": "self"})
    assert library.status_code == 200, library.text
    receipts = [row for row in library.json()["memories"] if row["origin"] == "tool_receipt"]
    assert len(receipts) == (1 if outcome in {"verified", "rest", "changed_during_choice"} else 0)
    if outcome in {"verified", "rest", "changed_during_choice"}:
        assert f"activity:{facts[0].id}" in receipts[0]["source_event_ids"]
        source = await owner.get(f"/v1/memory/{receipts[0]['memory_id']}/activity-source")
        assert source.status_code == 200, source.text
        assert source.json()["desktop_receipt_id"] == request_id
        assert source.json()["evidence_kind"] == "observed"
        assert source.json()["completed_at"] == clock.isoformat()
        response = await owner.get("/v1/life/timeline", params={"date": DAY.isoformat()})
        assert response.status_code == 200, response.text
        matching = [fact for fact in response.json()["facts"] if fact["activity_id"] == facts[0].id]
        assert len(matching) == 1 and matching[0]["kind"] == "writing"


async def test_a_grant_with_no_calendar_scope_does_not_consume_its_choice(linked, monkeypatch):
    owner, companion = linked
    now = _at(10 * 60)
    _freeze(monkeypatch, now)
    monkeypatch.setattr(desktop, "utcnow", lambda: now)
    ids = await _seed_day()
    await _seed_routine()
    async with session_scope() as db:
        block = await db.get_one(ScheduleSegmentRow, ids["work"])
        block.title, block.source_event_ids = "私人准备安排", ["life_calendar"]
    request_id = str(uuid4())
    result = await owner.put(f"{PATH}/autonomy", json={
        "request_id": request_id, "start_at": now.isoformat(),
        "end_at": (now + timedelta(minutes=2)).isoformat(), "text": "仅用于虚构测试的授权记录",
    })
    assert result.is_success
    await companion.post(POLL, json={"ready": True})
    await worker.handle_life_tick({})
    await worker.handle_life_tick({})
    async with session_scope() as db:
        events = list(await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == AUTONOMY_TOPIC)))
        entry, = (await db.scalars(select(ActivityRow).where(ActivityRow.schedule_segment_id == ids["work"]))).all()
        assert len(events) == 2
        assert sum(event.payload.get("source_activity_id") == entry.id for event in events) == 1
        device, = [event for event in events if event.payload.get("request_id") == request_id]
        assert device.payload["segment_id"] is None and "私人准备安排" not in str(device.payload)


@pytest.mark.parametrize("case", ["ready", "offline", "expired", "paused", "revoked", "unavailable", "stop", "rest"])
async def test_grant_retries_only_the_decision_with_current_authorization(linked, monkeypatch, case):
    from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

    owner, companion = linked
    now = _at(10 * 60)
    _freeze(monkeypatch, now)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    monkeypatch.setattr(desktop, "utcnow", lambda: now)
    monkeypatch.setattr(worker, "refresh_memory_router_if_stale", AsyncMock())
    stops = EmergencyStopRegistry(worker.get_settings().data_dir / EMERGENCY_STOP_FILENAME)
    await _seed_day()
    await _seed_routine()
    request_id = str(uuid4())
    body = {
        "request_id": request_id,
        "start_at": now.isoformat(),
        "end_at": (now + timedelta(minutes=2)).isoformat(),
        "text": "仅允许写入本条笔记一次",
    }
    attempts = []

    async def stream(*args, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            if case in {"offline", "rest"}:
                await companion.post(POLL, json={"ready": False})
            elif case != "rest":
                raise TimeoutError
        if case == "unavailable":
            raise TimeoutError
        answer = '{"action":"rest"}' if case == "rest" else '{"action":"write"}'
        yield ModelChunk(delta=answer, done=True, finish_reason="stop"), StreamOutcome()

    monkeypatch.setattr(worker, "_MEMORY_ROUTER", SimpleNamespace(stream=stream))
    assert (await owner.put(f"{PATH}/autonomy", json=body)).is_success
    await companion.post(POLL, json={"ready": True})
    await worker.handle_life_tick({})
    assert await worker.drain_outbox(only_topic=AUTONOMY_TOPIC) == 1
    assert len(attempts) == 1 and not (await owner.get(PATH)).json()["tasks"]
    assert (await owner.get(f"{PATH}/autonomy")).json()["grant"]["decision"] == (
        "rest" if case == "rest" else "pending"
    )

    if case == "paused":
        assert (await owner.put(f"{PATH}/control", json={"paused": True})).is_success
    elif case == "revoked":
        assert (await owner.delete(f"{PATH}/autonomy")).is_success
    elif case == "stop":
        stops.activate()
    try:
        now += timedelta(minutes=2) if case == "expired" else RECHECK_DELAY
        await companion.post(POLL, json={"ready": True})
        await worker.handle_life_tick({})
        await worker.drain_outbox(only_topic=AUTONOMY_TOPIC)
    finally:
        if case == "stop":
            stops.clear()
    state = (await owner.get(f"{PATH}/autonomy")).json()["grant"]["decision"]
    expected = {
        "ready": "queued", "offline": "queued", "expired": "expired",
        "paused": "unavailable", "revoked": "revoked", "unavailable": "unavailable",
        "stop": "unavailable", "rest": "rest",
    }
    assert state == expected[case]
    assert len(attempts) == (2 if case in {"ready", "offline", "unavailable"} else 1)
    async with session_scope() as db:
        events = list(await db.scalars(select(OutboxEvent).where(OutboxEvent.topic == AUTONOMY_TOPIC)))
        assert len(events) == (1 if case == "rest" else 2)
    for event in events:
        await worker.handle_activity_intent_consider(event.payload)
    tasks = (await owner.get(PATH)).json()["tasks"]
    assert [x["id"] for x in tasks] == ([request_id] if expected[case] == "queued" else [])
    assert len(attempts) == (2 if case in {"ready", "offline", "unavailable"} else 1)
