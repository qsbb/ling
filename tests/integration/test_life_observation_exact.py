"""An aged-out preview is different from an archived or unreadable original."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ling.domains.activity.service import ActivityService
from ling.domains.agenda.observation import ObserveRequest
from ling.domains.agenda.observation_sources import (
    observation_dependencies,
    observation_dependencies_current,
    read_observation,
)
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.db import session_scope
from ling.infra.models import AffectState, SelfExperienceRow

pytestmark = pytest.mark.w0_web


async def test_verified_result_remains_a_bounded_source_past_preview_cutoff(logged_in):
    settings = replace(logged_in.settings, autonomous_life_enabled=True, agenda_observation_enabled=True)
    actor = settings.actor_id
    done = datetime(2030, 5, 5, 6, tzinfo=UTC)
    cutoff = done + timedelta(days=3)
    later = cutoff + timedelta(milliseconds=1)
    request = ObserveRequest(actor, "solitude", cutoff, "UTC", cutoff, cutoff + timedelta(minutes=10),
                             budget=1500, strict_time=True)
    async with session_scope() as db:
        activities = ActivityService(db, actor_id=actor)
        action = await activities.propose(kind="writing", origin="tool_receipt", visibility="actor_private")
        await activities.transition(action.activity_id, "running", now=done)
        await activities.observe(action.activity_id, receipt_ref="actor:sealed-exact-result", at=done)
        await activities.transition(action.activity_id, "completed", now=done, completion_evidence="已实读原稿")
        proof = await SelfTimelineService(db, actor_id=actor).record_completed_activity(action.activity_id)
        assert proof is not None
        experience_id = proof.experience_id
    async with session_scope() as db:
        before = await read_observation(db, request, settings)
        candidates = tuple(item for item in before.facts if item.source == "actual" and item.fact.key == experience_id)
        assert len(candidates) == 1
        bound = observation_dependencies(replace(before, facts=candidates), request)
        assert len(bound) == 1
        fresh = await read_observation(db, replace(request, now=later), settings)
        assert all(item.fact.key != experience_id for item in fresh.facts)
        assert await observation_dependencies_current(db, settings, bound, now=later) is True
        recipient = await read_observation(
            db, replace(request, audience="recipient", subject_id=logged_in.subject_id), settings,
        )
        assert all(item.fact.key != experience_id for item in recipient.facts)
        stranger = replace(settings, actor_id="unrelated-role")
        assert await observation_dependencies_current(db, stranger, bound, now=later) is False
        (await db.get_one(SelfExperienceRow, experience_id)).archived_at = later
    async with session_scope() as db:
        assert await observation_dependencies_current(db, settings, bound, now=later) is False


async def test_phone_verifies_a_moving_reading_at_its_original_sample_but_checks_access_now(logged_in):
    from ling.kernel.phone_attention import PhoneObservation, _fact_versions

    settings = replace(logged_in.settings, autonomous_life_enabled=True, agenda_observation_enabled=True)
    actor = settings.actor_id
    start = datetime(2030, 5, 5, 6, tzinfo=UTC)
    req = ObserveRequest(actor, "phone", start, "UTC", start, start + timedelta(minutes=10),
                         budget=None, strict_time=True)
    async with session_scope() as db:
        db.add(AffectState(
            id="feel-phone", actor_id=actor, emotion="好奇", scope="global", window_id="",
            intensity=0.8, decay_per_hour=0.9, updated_at=start,
        ))
    async with session_scope() as db:
        observed = await read_observation(db, req, settings)
        assert any(item.source == "affect" for item in observed.facts)
        choice = PhoneObservation(settings, req, _fact_versions(observed))
        later = start + timedelta(seconds=40)
        assert await choice.current(db, later)
        row = await db.get_one(AffectState, "feel-phone")
        row.scope, row.window_id = "window", "another-room"
    async with session_scope() as db:
        assert not await choice.current(db, later)


async def test_fading_feeling_does_not_withdraw_the_same_readable_snapshot(logged_in):
    settings = replace(logged_in.settings, autonomous_life_enabled=True, agenda_observation_enabled=True)
    actor = settings.actor_id
    start = datetime(2030, 5, 5, 6, tzinfo=UTC)
    sample = start + timedelta(minutes=20)
    later = sample + timedelta(hours=8)
    req = ObserveRequest(actor, "activity", sample, "UTC", sample, sample + timedelta(minutes=10),
                         budget=1500, strict_time=True)
    async with session_scope() as db:
        db.add(AffectState(
            id="feel-allowed", actor_id=actor, emotion="curious", scope="global", window_id="",
            intensity=0.8, decay_per_hour=0.3, updated_at=start,
        ))
        db.add(AffectState(
            id="feel-private-window", actor_id=actor, emotion="uneasy", scope="window", window_id="other-room",
            cause="不可跨窗的私因", intensity=0.99, decay_per_hour=0.01, updated_at=start,
        ))
    async with session_scope() as db:
        observed = await read_observation(db, req, settings)
        [item] = [fact for fact in observed.facts if fact.source == "affect"]
        assert item.fact.key == "feel-allowed" and "0.70" in item.fact.text
        assert "不可跨窗的私因" not in str(observed.model_facts())
        bound = observation_dependencies(replace(observed, facts=(item,)), req)
        assert len(bound) == 1
        no_longer_current = await read_observation(db, replace(req, now=later), settings)
        assert all(item.source != "affect" for item in no_longer_current.facts)
        assert await observation_dependencies_current(db, settings, bound, now=later) is True
        row = await db.get_one(AffectState, "feel-allowed")
        row.scope, row.window_id = "window", "this-now-private-room"
    async with session_scope() as db:
        assert await observation_dependencies_current(db, settings, bound, now=later) is False
