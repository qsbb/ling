"""Use the same inbox entry point for a silent admission or a retry."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ling import worker
from ling.domains.persona.living_state import LIVING_STATE_FILENAME, LivingStateStore
from ling.domains.relationship import strata
from ling.domains.world.open_loops import OPEN_LOOPS_FILENAME, OpenLoopStore
from ling.infra import db
from ling.infra.models import Message, OutboxEvent, Subject
from ling.kernel.living_effects import flush_effects, queue_incoming
from tests.integration.test_audience_snapshot import _window

pytestmark = pytest.mark.w0_web


async def _input(env):
    wid = await _window(env)
    async with db.session_scope() as session:
        session.add(Message(
            id="user-id", window_id=wid, sender_subject_id=env.subject_id, role="user",
            text="明天我要参加面试。谢谢小雨伞。", state="completed", sequence=1,
        ))
        await session.flush()
        kwargs = dict(window_id=wid, subject_id=env.subject_id, message_id="user-id")
        key = await queue_incoming(session, **kwargs)
        assert key
        async with db.independent_session_scope() as check:
            assert await check.get(OutboxEvent, key) is None
    return key, kwargs


@pytest.mark.parametrize("invalid", ["no", "withdrawn", "forgotten", "deleted"])
async def test_only_durable_current_sources_are_projected(logged_in, invalid):
    env = logged_in
    key, kwargs = await _input(env)
    data_dir = env.settings.data_dir
    state = LivingStateStore(data_dir / LIVING_STATE_FILENAME)
    loops = OpenLoopStore(data_dir / OPEN_LOOPS_FILENAME)
    async with db.session_scope() as session:
        assert await queue_incoming(session, **kwargs) == key
        assert not await queue_incoming(session, **(kwargs | {"subject_id": "another"}))
        original = await session.get(Message, "user-id")
        if invalid == "withdrawn":
            original.retracted_at = datetime.now(UTC)
        elif invalid == "forgotten":
            (await session.get(Subject, env.subject_id)).forget_generation += 1
        elif invalid == "deleted":
            await session.delete(original)
        row = await session.get(OutboxEvent, key)
        assert row.state == "pending" and "面试" not in json.dumps(row.payload, ensure_ascii=False)
    assert not state.path.exists()
    await asyncio.gather(*(flush_effects(key, data_dir=data_dir) for _ in range(2)))
    if invalid != "no":
        assert not state.path.exists() and not loops.path.exists()
        return
    saved = state.get(env.settings.actor_id)
    assert saved and saved.mood_source == "estimated" and saved.social_battery == pytest.approx(0.85)
    assert len(saved.effect_keys) == 1
    assert "effect_keys" not in (await env.client.get("/v1/living/state")).json()
    observed = loops.list_loops()
    assert observed and all(loop.source_event_ids == ["message:user-id"] for loop in observed)
    assert any("面试" in loop.title for loop in observed)
    before = state.path.read_bytes()
    await flush_effects(key, data_dir=data_dir)
    assert before == state.path.read_bytes()


async def test_file_ack_lost_and_worker_ack_lost_do_not_replay_increments(logged_in, monkeypatch):
    env = logged_in
    key, _ = await _input(env)
    data_dir = env.settings.data_dir
    store = strata.StrataStore(data_dir / strata.STRATA_FILENAME)
    store.upsert_symbol(strata.SharedSymbol("rain", env.subject_id, "subject_private", "小雨伞", "问候", 0, None, []))
    save = strata.atomic_write_json
    calls = []

    def lost(path, payload):
        save(path, payload)
        calls.append(path)
        raise OSError("ack unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(strata, "atomic_write_json", lost)
        await flush_effects(key, data_dir=data_dir)
    assert calls == [store.path] and store.list_symbols(env.subject_id)[0].hit_count == 1
    before = {path: path.read_bytes() for path in (
        store.path, data_dir / LIVING_STATE_FILENAME, data_dir / OPEN_LOOPS_FILENAME,
    )}
    claim = await worker.claim_next_outbox_event(only_topic="living.project")
    assert claim and claim.event_id == key
    monkeypatch.setattr(worker, "get_settings", lambda: env.settings)
    # Retries after the file replacement and after the worker's DB write.
    await worker.HANDLERS[claim.topic](claim.payload)
    assert await worker._run_claim(claim)
    async with db.independent_session_scope() as check:
        job = await check.get(OutboxEvent, key)
        assert job.state == "done" and job.payload["applied"]
    assert before == {path: path.read_bytes() for path in before}


@pytest.mark.parametrize("zone,hour", [("Asia/Shanghai", 2), ("Asia/Kathmandu", 10), ("UTC", 23)])
async def test_relative_followup_uses_local_message_time_across_delayed_projection(logged_in, zone, hour):
    env = logged_in
    wid = await _window(env)
    local = ZoneInfo(zone)
    spoken = datetime.now(local).replace(hour=hour, minute=0, second=0, microsecond=0) - timedelta(days=1)
    response = await env.client.put("/v1/settings/preferences", json={"timezone": zone})
    assert response.is_success
    async with db.session_scope() as session:
        session.add(Message(
            id="before", window_id=wid, sender_subject_id=env.subject_id, role="user",
            text="我明天下午3点要面试。", sequence=1, created_at=spoken,
        ))
        await session.flush()
        key = await queue_incoming(session, window_id=wid, subject_id=env.subject_id, message_id="before")
    # The owner can change time zone before a queued event runs.
    assert (await env.client.put("/v1/settings/preferences", json={"timezone": "Europe/Paris"})).is_success
    await flush_effects(key, data_dir=env.settings.data_dir)
    loop, = OpenLoopStore(env.settings.data_dir / OPEN_LOOPS_FILENAME).list_loops()
    assert loop.expected_at.astimezone(local) == (spoken + timedelta(days=1)).replace(hour=15)
