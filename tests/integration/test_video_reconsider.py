"""A voluntary pause is a choice, never an automatic timer or another person's permission."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from ling import worker
from ling.domains.evidence_kinds import schedule_outcome
from ling.domains.schedule_sources import segment_visibility
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, AgendaObservationControlRow, IntentRow, OutboxEvent
from ling.kernel import independent_activity, video_sessions
from tests.integration.test_gap_solitude_life import gap as gap  # noqa: F401
from tests.integration.test_independent_public_search import activity, snapshot
from tests.integration.test_life_timeline import _insert_plan, _insert_segment
from tests.integration.test_schedule_execution import tick
from tests.integration.test_solitude import _start
from tests.integration.test_solitude import route as route  # noqa: F401
from tests.integration.test_video_library import BV, OTHER
from tests.integration.test_video_sessions import Playback
from tests.integration.test_work import Model

pytestmark = pytest.mark.w0_web
LATER = datetime(2030, 1, 4, 6, tzinfo=UTC)
BACK = {"action": "resume_video"}
GAP_BACK = {"decision": "resume_video", "basis": []}


async def _paused(env, monkeypatch):
    player = Playback(env, monkeypatch)
    player.settings = replace(player.settings, autonomous_life_enabled=True)
    player.clock = LATER - timedelta(hours=2)
    one, _ = await player.enqueue([BV + "?p=2", OTHER])
    await player.start("take-a-break", one)
    await player.advance(0, "frames", 1)
    paused = await player.advance(1, "pause")
    assert paused.state == "paused" and not paused.checkpoint.get("resume_scheduled")
    assert player.seen == [{"本批画面位置（毫秒）": [0, 2000, 4000, 6000]}]
    player.clock = LATER
    monkeypatch.setattr(worker, "get_settings", lambda: player.settings)
    return player


def _private(packet, player):
    for key in ("私下附言", BV, OTHER, "画室", "调色", "街角", player.aid):
        assert key not in str(packet)


async def _queued(player):
    async with session_scope() as db:
        return await db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.id == f"step_{player.aid}_3",
        ))


async def _opening(now):
    plan = await _insert_plan(now.date())
    await _insert_segment(plan, start_at=now, end_at=now + timedelta(minutes=10), title="休息一会")
    await tick(now)
    async with session_scope() as db:
        event = (await db.scalars(select(OutboxEvent).where(
            OutboxEvent.topic == independent_activity.CONSIDER,
        ))).one()
        assert schedule_outcome(await db.get_one(ActivityRow, event.payload["source_activity_id"])) == "pending"
        return dict(event.payload)


async def _later(player, proposal, model):
    return await independent_activity.consider(player.settings, model, now=player.clock, **proposal)


async def test_choice_preserves_progress_and_still_requires_a_private_selection(logged_in, monkeypatch):
    player = await _paused(logged_in, monkeypatch)
    proposal = await _opening(LATER)
    model = Model(BACK)
    assert await _later(player, proposal, model) is None
    assert "resume_video" in model.rules[0]
    _private([model.rules, model.inputs], player)
    row = await snapshot(player.aid)
    assert row.state == "running" and row.checkpoint["step"] == 3
    delegated = await snapshot(proposal["source_activity_id"])
    assert schedule_outcome(delegated) == "delegated" and not delegated.started_at
    async with session_scope() as db:
        assert not await segment_visibility(
            db, actor=delegated.actor_id, key=delegated.schedule_segment_id, kind="act",
        )
    assert await _queued(player) == 1
    await _later(player, proposal, model)
    assert len(player.seen) == len(model.inputs) == 1
    await player.advance(3, "frames", 1)
    assert player.seen[-1] == {"本批画面位置（毫秒）": [8000, 10000]}
    assert (await player.advance(4, "finish")).state == "completed"
    await player.start("another-round")


@pytest.mark.parametrize("case", ["pass", "extra", "off", "manual", "unavailable", "legacy", "same_time"])
async def test_only_visible_voluntary_choice_can_request_a_return(logged_in, monkeypatch, case):
    player = await _paused(logged_in, monkeypatch)
    if case == "manual":
        assert (await player.control("pause", 1)).status_code == 200
    if case == "off":
        player.settings = replace(player.settings, autonomous_life_enabled=False)
    if case == "unavailable":
        player.settings = replace(player.settings, bili_watch_enabled=False)
    if case == "same_time":
        player.clock -= timedelta(hours=2)
    if case == "legacy":
        async with session_scope() as db:
            row = await db.get_one(ActivityRow, player.aid)
            state = dict(row.checkpoint[video_sessions.KEY])
            state.pop("reconsider_after", None)
            video_sessions.replace_state(row, state)
    proposal = await _opening(player.clock)
    choice = {"action": "rest"} if case == "pass" else {**BACK, "number": 1} if case == "extra" else BACK
    model = Model(choice)
    await _later(player, proposal, model)
    _private([model.rules, model.inputs], player)
    assert ("resume_video" in model.rules[0]) == (case in {"pass", "extra"})
    assert (await snapshot(player.aid)).state == "paused" and not await _queued(player)
    assert len(player.seen) == 1
    assert (await player.control("resume", 2 if case == "manual" else 1)).status_code == 200


@pytest.mark.parametrize("case", ["owner", "ended", "changed", "outage"])
async def test_other_pauses_are_not_role_requests_even_if_the_model_replies_late(logged_in, monkeypatch, case):
    player = await _paused(logged_in, monkeypatch)
    if case == "outage":
        assert (await player.control("resume", 1)).status_code == 200
        assert (await player.advance(3, {})).state == "paused"
        player.clock += timedelta(minutes=1)

    async def interrupt():
        if case == "owner":
            assert (await player.control("pause", 1)).status_code == 200
        elif case == "ended":
            assert (await player.control("end", 1)).status_code == 200
        elif case == "changed":
            assert (await player.control("resume", 1)).status_code == 200
            assert (await player.advance(3, "pause")).state == "paused"
        return BACK

    model = Model(interrupt)
    proposal = await _opening(player.clock)
    assert await _later(player, proposal, model) is None
    assert ("resume_video" in model.rules[0]) == (case != "outage")
    assert (await snapshot(player.aid)).state == ("cancelled" if case == "ended" else "paused")
    assert schedule_outcome(await snapshot(proposal["source_activity_id"])) == "pending"
    assert len(player.seen) == 1


@pytest.mark.parametrize("case", ["resume", "pass", "manual", "basis", "race"])
async def test_new_gap_allows_only_a_fresh_private_decision(logged_in, gap, route, monkeypatch, case):
    player = await _paused(logged_in, monkeypatch)
    answer = GAP_BACK
    if case == "pass":
        answer = {"decision": "pass", "basis": []}
    if case == "basis":
        answer = {**GAP_BACK, "basis": ["r1"]}
    if case == "manual":
        assert (await player.control("pause", 1)).status_code == 200
    if case == "race":
        async def interrupt(_):
            assert (await player.control("pause", 1)).status_code == 200

        route.before_reply = interrupt
    await gap(answer)
    assert route.calls == ["reflection"]
    assert ("resume_video" in json.loads(route.last_observation)["allowed"]) == (case != "manual")
    _private(route.entries, player)
    assert (await snapshot(player.aid)).state == ("running" if case == "resume" else "paused")
    assert len(player.seen) == 1 and await _queued(player) == (case == "resume")


async def test_an_already_running_activity_is_not_an_idle_opening(logged_in, monkeypatch):
    player = await _paused(logged_in, monkeypatch)
    proposal = await _start(logged_in, LATER)
    model = Model(BACK)
    await _later(player, proposal, model)
    assert "resume_video" not in model.rules[0]
    assert (await snapshot(player.aid)).state == "paused" and not await _queued(player)


@pytest.mark.parametrize("case", ["off", "new_epoch", "paused", "during"])
async def test_rotating_or_pausing_autonomy_fences_the_queued_selection_not_owner_controls(
    logged_in, monkeypatch, case,
):
    player = await _paused(logged_in, monkeypatch)
    proposal = await _opening(LATER)
    await _later(player, proposal, Model(BACK))
    assert await _queued(player) == 1
    prompts = len(player.prompts)

    async def revoke():
        async with session_scope() as db:
            db.add(AgendaObservationControlRow(
                actor_id=player.settings.actor_id, autonomous_paused=case == "paused", autonomous_epoch=1,
            ))

    if case == "off":
        player.settings = replace(player.settings, autonomous_life_enabled=False)
    elif case == "during":
        player.during = revoke
    else:
        await revoke()
    row = await player.advance(3, "frames", 1)
    assert row.state == "paused" and row.checkpoint["video_session"]["count"] == 1
    assert len(player.prompts) == prompts + (case == "during")
    assert (await player.control("resume", row.checkpoint["video_session"]["control"])).status_code == 200
    fresh = await player.advance(row.checkpoint["step"] + 1, "frames", 1)
    assert fresh.checkpoint["video_session"]["count"] == 2


@pytest.mark.parametrize("revoke", [True, False])
async def test_revisit_from_an_independent_intent_requires_its_actual_source(logged_in, monkeypatch, revoke):
    player = Playback(logged_in, monkeypatch)
    player.settings = replace(player.settings, autonomous_life_enabled=True)
    await player.enqueue([BV])
    player.aid = await activity(logged_in)
    await player.advance(0, {"action": "video_library", "platform": "bilibili"})
    assert (await player.advance(1, "pause")).state == "paused"
    player.clock = LATER
    proposal = await _opening(LATER)
    async with session_scope() as db:
        row = await db.get_one(ActivityRow, player.aid)
        intent = await db.get_one(IntentRow, row.intent_id)
        if revoke:
            intent.explicit_deadline = True
            intent.expires_at = LATER
    model = Model(BACK)
    await _later(player, proposal, model)
    assert ("resume_video" in model.rules[0]) != revoke
    assert (await snapshot(player.aid)).state == ("paused" if revoke else "running")
    assert not player.seen
    if not revoke:
        assert (await player.advance(3, "finish")).state == "cancelled"


async def test_two_decisions_cannot_resume_the_same_session_twice(logged_in, monkeypatch):
    player = await _paused(logged_in, monkeypatch)
    proposal = await _opening(LATER)
    barrier = asyncio.Barrier(2)

    async def answer():
        await asyncio.wait_for(barrier.wait(), 10)
        return BACK

    models = [Model(answer), Model(answer)]
    await asyncio.gather(*[_later(player, proposal, model) for model in models])
    assert all("resume_video" in model.rules[0] for model in models)
    assert await _queued(player) == 1 and len(player.seen) == 1
