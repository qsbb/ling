"""Through the live tick, outbox, model wire, and owner control, using a local provider."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.domains.agenda import observation_sources
from ling.domains.agenda.observation import ObservationSource, OfferedFact
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, OutboxEvent
from ling.kernel.life_boundary import TOPIC
from tests.integration.test_solitude import route as route  # noqa: F401

pytestmark = pytest.mark.w0_web
DAY = datetime(2030, 2, 10, 6, tzinfo=UTC)
OWNER = "/v1/life/observations"


async def _offers():
    async with session_scope() as db:
        return list(await db.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == TOPIC,
            OutboxEvent.id.startswith("offer_gap_"),
        )))


@pytest.mark.parametrize(("state", "count"), [
    ("awake", 1), ("sleep", 0), ("pause", 0), ("contact_only_pause", 1), ("old", 0),
])
async def test_existing_tick_without_plan_respects_sleep_and_separate_owner_switches(
    logged_in, route, monkeypatch, state, count,
):
    settings = replace(logged_in.settings, autonomous_life_enabled=state != "old")
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    route.now = DAY if state != "sleep" else DAY - timedelta(hours=12)
    if state == "pause":
        saved = await logged_in.client.put(OWNER + "/autonomous-pause", json={"paused": True, "expected_revision": 0})
        assert saved.status_code == 200
        assert saved.json() == {"autonomous_paused": True, "revision": 1}
        state_read = (await logged_in.client.get(OWNER)).json()
        assert state_read["autonomous_paused"] and not state_read["contact_paused"]
    if state == "contact_only_pause":
        saved = await logged_in.client.put(OWNER + "/contact-pause", json={"paused": True, "expected_revision": 0})
        assert saved.status_code == 200
        state_read = (await logged_in.client.get(OWNER)).json()
        assert state_read["contact_paused"] and not state_read["autonomous_paused"]
        conflict = await logged_in.client.put(OWNER + "/autonomous-pause", json={"paused": True, "expected_revision": 0})
        assert conflict.status_code == 409

    await worker.handle_life_tick({})
    await worker.handle_life_tick({})
    assert len(await _offers()) == count
    if count:
        route.answers.append({"decision": "pass", "basis": []})
        # Let two ordinary real claims compete. Neither fabricates an input or a completion.
        claims = await asyncio.gather(*(
            worker.claim_next_outbox_event(only_topic=TOPIC) for _ in range(2)
        ))
        claim, = [c for c in claims if c is not None]
        await worker._run_claim(claim)
        entry, = await _offers()
        assert entry.state == "done"
        assert route.calls == ["reflection"]
    else:
        assert not route.calls
    async with session_scope() as db:
        assert not await db.scalar(select(func.count(ActivityRow.id)))


async def test_swap_novel_source_without_changing_worker_and_keep_recipient_data_out(
    logged_in, route, monkeypatch,
):
    settings = replace(logged_in.settings, autonomous_life_enabled=True, agenda_observation_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    route.now = DAY
    touched = []

    def provider(identity, label, value):
        def adapter(_db, _settings):
            async def read(request):
                touched.append((identity, request.mode))
                return (
                    OfferedFact("fact", request.actor_id, "对照仪表", "1", label=label, value=value,
                                evidence="observed"),
                    OfferedFact("outside", "unrelated-actor", "另一角色", "1", text="不会出现在模型输入的隔离原文"),
                    OfferedFact("private", request.actor_id, "其他人专属", "1", text="不会进入独处的另一受众原文",
                                visibility="subject_private", subject_id="other"),
                )
            return ObservationSource(identity, "合成原件", read)
        return adapter

    for name, label, value in (
        ("roof", "测试屋檐读数", 0),
        ("ankle", "测试手腕状态", False),
    ):
        monkeypatch.setattr(observation_sources, "_extra_sources", {name: provider(name, label, value)})
        await worker.handle_life_tick({})
        route.answers.append({"decision": "pass", "basis": []})
        claim = await worker.claim_next_outbox_event(only_topic=TOPIC)
        await worker._run_claim(claim)
        wire = route.entries[-1]
        assert label in wire and "另一受众原文" not in wire and "隔离原文" not in wire
        assert '"value": 0' in wire if type(value) is int else '"value": false' in wire
        route.now += timedelta(days=1)

    assert "测试屋檐读数" not in route.entries[-1]
    assert len(await _offers()) == 2 and route.calls == ["reflection", "reflection"]
    assert set(touched) == {("roof", "solitude"), ("ankle", "solitude")}


@pytest.mark.parametrize("case", [
    "done", "search", "prior", "queued", "active", "device", "future", "unrelated", "other_owner", "malformed",
])
async def test_gap_reopens_only_after_an_unfinished_activity_loses_its_current_step(
    logged_in, route, monkeypatch, case,
):
    from ling.infra.models import IntentRow, ProactiveOpportunity

    settings = replace(logged_in.settings, autonomous_life_enabled=True)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    route.now = DAY
    before = DAY - timedelta(days=9)
    cp = {"goal": "读几页旧书", "step": 2, "not_before": before.isoformat()}
    if case == "search":
        cp["observation"] = {"tool": "search", "query": "旧书", "items": []}
    if case == "future":
        cp["not_before"] = (DAY + timedelta(hours=2)).isoformat()
    if case == "malformed":
        cp["not_before"] = "not a time"
    if case == "device":
        cp["desktop_task_id"] = "work"
    step = 1 if case == "prior" else 2
    phase = {"queued": "pending", "active": "in_flight"}.get(case, "done")
    async with session_scope() as db:
        db.add(IntentRow(
            id="read", actor_id=settings.actor_id, kind="act", goal="读几页旧书",
            source_kind="event" if case == "unrelated" else "self",
            state="handed_off", visibility="actor_private", dedupe_key="read-book",
            handoff_ref="activity:other" if case == "other_owner" else "activity:reading",
            explicit_deadline=False, expires_at=before + timedelta(days=1),
        ))
        db.add(ActivityRow(
            id="reading", actor_id=settings.actor_id, kind="independent", state="running",
            origin="model_inference", visibility="actor_private", intent_id="read",
            started_at=before, updated_at=before, checkpoint=cp,
        ))
        db.add(OutboxEvent(
            id=f"step_reading_{step}", topic="activity.intent.step", state=phase,
            available_at=before, processed_at=before if phase == "done" else None,
            payload={"activity_id": "reading", "step": step},
        ))
    await worker.handle_intent_tick({})
    await worker.handle_intent_tick({})
    await worker.handle_life_tick({})
    paused = case in {"done", "search"}
    async with session_scope() as db:
        row = await db.get(ActivityRow, "reading")
        assert row.state == ("paused" if paused else "running")
        assert all(row.checkpoint[k] == v for k, v in cp.items())
        assert not row.ended_at and not row.completion_evidence
        assert not await db.scalar(select(ProactiveOpportunity.id))
        assert await db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.topic == "activity.intent.step",
        )) == 1
    assert len(await _offers()) == int(paused)
