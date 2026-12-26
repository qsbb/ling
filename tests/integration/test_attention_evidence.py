"""Wakefulness and a valid chosen activity precede the daily plan in every path."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.activity.service import ActivityService
from ling.domains.agenda.service import AgendaService
from ling.domains.agenda.timeline import local_minute_instant
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, AgendaPlanRow
from ling.kernel.attention_state import current_attention
from tests.integration.test_life_tick import _routine
from tests.integration.test_schedule_calendars import ACTOR, MON, NOW, appointment
from tests.integration.test_schedule_execution import START, outline
from tests.integration.test_schedule_outline import TZ

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("sleeping", [False, True])
async def test_without_day_plan_only_current_body_can_start_rest(logged_in, monkeypatch, sleeping):
    # Same local time. Put the routine on the opposite side of the real observation.
    now = local_minute_instant(MON, 600, TZ)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    await _routine(logged_in, wake=0 if sleeping else 720, rest=1380)
    async with session_scope() as db:
        presence = PresenceService(db, actor_id=ACTOR)
        if sleeping:
            body = await presence._row()
            body.body = {
                "mode": "sleep", "since": (now-timedelta(minutes=5)).isoformat(),
                "until": (now+timedelta(minutes=45)).isoformat(),
            }
        await AgendaService(db, actor_id=ACTOR).propose_plan(
            kind="reading", title="翻开旧稿", start_at=now - timedelta(minutes=1),
            end_at=now + timedelta(minutes=25),
        )
    await worker.handle_life_tick({})
    async with session_scope() as db:
        scene = await PresenceService(db, actor_id=ACTOR).scene(now=now)
        attention = await current_attention(db, ACTOR, now)
        rows = await ActivityService(db, actor_id=ACTOR).scheduled()
        if sleeping:
            assert scene.state == "rest" and attention.resting and not rows
        else:
            assert scene.state != "rest" and not attention.resting
            assert len(rows) == 1 and rows[0].state == "running"


async def test_owner_calendar_does_not_start_an_activity_when_a_day_plan_is_missing(logged_in, monkeypatch):
    now = local_minute_instant(MON, 625, TZ)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    await _routine(logged_in, wake=0, rest=1380)
    key = await appointment(logged_in.client, day=MON, start=600, end=645)
    assert now > NOW
    await worker.handle_life_tick({})
    async with session_scope() as db:
        assert not await db.scalar(select(ActivityRow.id))
        row = await db.get_one(AgendaPlanRow, key)
        assert row.state == "planned"
        assert (await PresenceService(db, actor_id=ACTOR).scene(now=now)).state == "unknown"


@pytest.mark.parametrize("choice", [False, True])
async def test_only_a_real_simulation_choice_can_occupy_a_live_scene(logged_in, choice):
    key = await outline()
    async with session_scope() as db:
        activity = await ActivityService(db, actor_id=ACTOR).start_for_segment(
            segment_id=key, kind="work", visibility="actor_private", now=START,
        )
        row = await db.get_one(ActivityRow, activity.activity.activity_id)
        if choice:
            row.source_event_ids = [*(row.source_event_ids or []), "schedule_choice:simulate"]
        await PresenceService(db, actor_id=ACTOR).commit_scene(
            state="focus", activity_id=row.id, origin="simulated", now=START, ttl=timedelta(minutes=20),
        )
    async with session_scope() as db:
        live = await current_attention(db, ACTOR, START + timedelta(minutes=1))
        expired = await current_attention(db, ACTOR, START + timedelta(minutes=21))
        assert live.availability.busy is choice and not expired.availability.busy


async def test_missing_activity_is_no_longer_a_live_restriction(logged_in):
    async with session_scope() as db:
        await PresenceService(db, actor_id=ACTOR).commit_scene(
            state="focus", activity_id="removed", origin="tool_receipt", now=START,
        )
        assert not (await current_attention(db, ACTOR, START)).availability.busy


@pytest.mark.parametrize("cancelled", [True, False])
async def test_legacy_window_closes_without_overwriting_a_cancellation(logged_in, monkeypatch, cancelled):
    now = local_minute_instant(MON, 600, TZ)
    monkeypatch.setattr(worker, "utcnow", lambda: now)
    await _routine(logged_in, wake=0, rest=1380)
    async with session_scope() as db:
        plan = await AgendaService(db, actor_id=ACTOR).propose_plan(
            kind="reading", title="拿出一本书", start_at=now - timedelta(minutes=1),
            end_at=now + timedelta(minutes=15),
        )
    await worker.handle_life_tick({})
    async with session_scope() as db:
        activity, = await ActivityService(db, actor_id=ACTOR).scheduled()
        if cancelled:
            await AgendaService(db, actor_id=ACTOR).cancel(plan.plan_id)
    if cancelled:
        await worker.handle_life_tick({})
        async with session_scope() as db:
            assert not await ActivityService(db, actor_id=ACTOR).scheduled()
    now += timedelta(minutes=15)
    await worker.handle_life_tick({})
    async with session_scope() as db:
        assert (await db.get_one(ActivityRow, activity.activity_id)).state == "cancelled"
        final = await db.get_one(AgendaPlanRow, plan.plan_id)
        assert final.state == ("cancelled" if cancelled else "skipped")
        assert not (await current_attention(db, ACTOR, now)).availability.busy
