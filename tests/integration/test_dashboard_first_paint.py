"""Dashboard hot path over the real HTTP router and an isolated PostgreSQL schema."""

from __future__ import annotations

import asyncio
from unittest.mock import ANY, AsyncMock

from ling.api.routes import dashboard
from ling.capabilities import channels
from tests.integration.test_life_timeline import _core

CORE = {
    "activity", "affect", "presence", "agenda", "today_outline", "intent_teaser", "phone", "media",
}
DETAILS = {"proactive", "memories", "relationship", "connectivity", "timeline"}


async def test_dashboard_core_returns_while_diagnostics_are_still_waiting(logged_in, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    old = channels.channel_connectivity

    async def blocked(*args, **kwargs):
        started.set()
        await release.wait()
        return await old(*args, **kwargs)

    monkeypatch.setattr(channels, "channel_connectivity", blocked)
    monkeypatch.setattr(dashboard, "CONNECTIVITY_PROBE_TIMEOUT_SECONDS", 5.0)
    # Kick off a real request that reaches the slow path, not a promise stub
    # outside FastAPI: the core must not wait for it or call it again.
    waiting = asyncio.create_task(logged_in.client.get("/v1/dashboard?scope=details"))
    try:
        await asyncio.wait_for(started.wait(), timeout=3.0)
        core = await asyncio.wait_for(
            logged_in.client.get("/v1/dashboard?scope=core"), timeout=2.0,
        )
        assert core.status_code == 200, core.text
        body = core.json()
        assert body["scope"] == "core" and set(body["sections"]) == CORE
        assert body["sections"]["presence"]["status"] == "ok"
        assert not waiting.done()
    finally:
        release.set()
        details = await waiting
    assert details.status_code == 200, details.text
    assert details.json()["scope"] == "details"
    assert set(details.json()["sections"]) == DETAILS
    full = (await logged_in.client.get("/v1/dashboard")).json()
    assert set(full["sections"]) == CORE | DETAILS
    assert "scope" not in full


async def test_one_timed_out_day_read_does_not_hold_the_phone_or_other_cards(logged_in, monkeypatch):
    was_cancelled = asyncio.Event()
    never = asyncio.Event()
    calls = []

    async def blocked(*args, **kwargs):
        calls.append(kwargs["actor_id"])
        try:
            await never.wait()
        finally:
            was_cancelled.set()

    monkeypatch.setattr(dashboard, "load_actor_day", blocked)
    read = AsyncMock(wraps=dashboard.read_within_budget)
    monkeypatch.setattr(dashboard, "read_within_budget", read)
    sections = await asyncio.wait_for(_core(logged_in.client), timeout=2.0)
    read.assert_awaited_once_with(ANY, upstream="schedule", budget=0.3)
    assert was_cancelled.is_set()
    assert calls == [logged_in.settings.actor_id]
    assert sections["today_outline"]["status"] == "unavailable"
    assert sections["presence"]["status"] == "ok"
    assert sections["presence"]["data"]["scene"]["state"] == "unknown"
    assert sections["phone"]["status"] in ("empty", "ok")
    assert sections["phone"]["data"]["fallback"]["state"] == "unavailable"
    assert sections["phone"]["data"]["fallback"]["used"] is True
    assert sections["media"]["status"] == "empty"


async def test_timeline_limits_after_evidence_review_and_keeps_stable_order(logged_in):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import insert

    from ling.domains.memory.self_timeline import SelfTimelineService
    from ling.infra.db import session_scope
    from ling.infra.models import ActivityRow, SelfExperienceRow

    actor_id = logged_in.settings.actor_id
    now = datetime.now(UTC)
    activities, experiences = [], []
    for i in range(37):
        aid = f"dash-activity-{i:02}"
        eid = f"dash-experience-{i:02}"
        # More than a whole SQL page of newer, real activity rows with no fact evidence.
        valid = i < 6
        ended = now - timedelta(hours=2 if valid else 1)
        when = ended
        evidence = "user_confirmed" if valid else "clock_only"
        activities.append({
            "id": aid, "actor_id": actor_id, "kind": "reading", "state": "completed",
            "visibility": "public", "origin": "user_stated", "ended_at": when,
            "completion_evidence": f"kind={evidence};合成证据{i}",
        })
        experiences.append({
            "id": eid, "actor_id": actor_id, "kind": "activity", "visibility": "public",
            "origin": "user_stated", "occurred_at": when,
            "summary": f"读书：合成证据{i}",
            "source_event_ids": [f"activity:{aid}", f"evidence:{evidence}"],
            "dedupe_key": f"activity:{aid}",
        })
    # The same suffix without the canonical prefix must not join to that activity.
    experiences.append({
        **experiences[5], "id": "dash-impostor", "occurred_at": now,
        "dedupe_key": "invalid-:dash-activity-05",
    })
    async with session_scope() as s:
        await s.execute(insert(ActivityRow), activities)
        await s.execute(insert(SelfExperienceRow), experiences)

    res = await logged_in.client.get("/v1/dashboard?scope=details")
    assert res.status_code == 200, res.text
    recent = res.json()["sections"]["timeline"]
    assert recent["status"] == "ok"
    assert [item["experience_id"] for item in recent["data"]["items"]] == [
        f"dash-experience-{i:02}" for i in range(5, 0, -1)
    ]
    async with session_scope() as s:
        unbounded = await SelfTimelineService(s, actor_id=actor_id).library_records(
            allow_actor_private=False, since=now - timedelta(days=3),
        )
    assert [experience.id for experience, _ in unbounded] == [
        f"dash-experience-{i:02}" for i in range(5, -1, -1)
    ]



async def test_dashboard_scopes_recent_memories_and_times_only_requested_sections(logged_in, monkeypatch):
    from ling.domains.memory import service
    from ling.infra.db import session_scope
    from ling.infra.models import MemoryRow

    async with session_scope() as session:
        for owner in (logged_in.subject_id, "unrelated"):
            session.add(MemoryRow(
                id=owner, subject_id=owner, kind="assertion", text="orchard",
                origin="user_statement", visibility="subject_private",
            ))
    scopes, events = [], []
    original = service.active_source

    def observe(model, **kwargs):
        if model is MemoryRow:
            scopes.append(kwargs.get("scoped_subject_id"))
        return original(model, **kwargs)

    monkeypatch.setattr(service, "active_source", observe)
    monkeypatch.setattr(dashboard, "emit_event", lambda *a, **kw: events.append(kw["attributes"]))
    for scope, sections in (("core", CORE), ("details", DETAILS)):
        response = await logged_in.client.get("/v1/dashboard", params={"scope": scope})
        assert response.status_code == 200
        metrics = events[-1]
        assert metrics["scope"] == scope
        assert set(metrics["section_ms"]) == sections
        assert all(value >= 0 for value in metrics["section_ms"].values())
        assert "orchard" not in repr(metrics) and logged_in.subject_id not in repr(metrics)
        if scope == "core":
            assert not scopes
        else:
            assert scopes == [logged_in.subject_id]
            items = response.json()["sections"]["memories"]["data"]["items"]
            assert [item["memory_id"] for item in items] == [logged_in.subject_id]
