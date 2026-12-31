from datetime import UTC, datetime, timedelta

import pytest

from ling.infra.db import session_scope
from ling.infra.models import PresenceState
from tests.integration.test_activity_boundaries import ACTOR, _at, _seed_day, _seed_routine, _tick
from tests.integration.test_life_policy import _publish
from tests.integration.test_tools_turn_wiring import _bind_model, _web_turn
from tests.integration.test_tools_turn_wiring import endpoint as endpoint


@pytest.mark.parametrize("initial", [10, 80])
async def test_quiet_day_only_updates_observed_balances(web_env, monkeypatch, initial):
    """With or without a legacy low score, only social load and satiety change."""
    await _seed_routine()
    await _seed_day()
    async with session_scope() as session:
        session.add(PresenceState(actor_id=ACTOR, energy=initial, social_load=90, satiety=70,
                                  settled_at=_at(540) - timedelta(hours=4), revision=0))

    async def state():
        async with session_scope() as session:
            row = await session.get(PresenceState, ACTOR)
            assert row.energy == initial
            return row.social_load, row.satiety, row.settled_at, row.revision

    await _tick(monkeypatch, 540)
    morning = await state()
    assert morning[:3] == (66, 50, _at(540))
    await _tick(monkeypatch, 545)
    assert await state() == morning
    await _tick(monkeypatch, 840)
    afternoon = await state()
    assert afternoon[:3] == (36, 25, _at(840)) and afternoon[3] > morning[3]


async def test_published_zero_decay_is_respected_at_the_boundary(logged_in, monkeypatch):
    await _seed_routine()
    await _seed_day()
    config = await _publish(logged_in, {"life": {"social_load_decay_per_hour": 0}})
    assert config["life"]["social_load_decay_per_hour"] == 0
    async with session_scope() as session:
        session.add(PresenceState(actor_id=ACTOR, energy=30, social_load=20, satiety=70,
                                  settled_at=_at(540) - timedelta(hours=4), revision=0))
    await _tick(monkeypatch, 540)
    async with session_scope() as session:
        row = await session.get(PresenceState, ACTOR)
        assert row.social_load == 20 and row.settled_at == _at(540) and row.satiety == 50


@pytest.mark.parametrize(("rate", "projected"), [(0, 80), (2, 72)])
async def test_prompt_and_dashboard_read_the_same_policy_without_settling(logged_in, endpoint, rate, projected):
    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, {
        "life": {"social_load_decay_per_hour": rate},
        "dialogue": {"private_may_stay_silent": False},
    })
    # A draft with the opposite effect must stay invisible until published.
    draft = await logged_in.client.put("/v1/settings/draft", json={"life": {"social_load_decay_per_hour": 2 - rate}})
    assert draft.status_code == 200
    actor = logged_in.settings.actor_id
    last = datetime.now(UTC) - timedelta(hours=4)
    async with session_scope() as session:
        session.add(PresenceState(actor_id=actor, energy=10, social_load=80, satiety=70,
                                  settled_at=last, revision=0))
    events = await _web_turn(logged_in, text="想和你聊聊。")
    assert events[-1][0] == "turn.completed"
    prompt = "\n".join(m["content"] for m in endpoint.requests[-1]["messages"])
    assert ("最近的交流负担较重" in prompt) == (projected >= 75)
    result = await logged_in.client.get("/v1/dashboard")
    presence = result.json()["sections"]["presence"]["data"]
    assert presence["social_load"] == projected and "energy" not in presence
    async with session_scope() as session:
        row = await session.get(PresenceState, actor)
        assert (row.energy, row.social_load, row.settled_at, row.revision) == (10, 80, last, 0)


async def test_idle_ticks_do_not_invent_rest_without_a_day_plan(web_env, monkeypatch):
    from ling.domains.presence.service import PresenceService

    await _seed_routine()
    async with session_scope() as session:
        session.add(PresenceState(actor_id=ACTOR, energy=31, social_load=20, satiety=70,
                                  settled_at=_at(540) - timedelta(hours=4), revision=0))
    for minute in (540, 540, 545, 840):
        await _tick(monkeypatch, minute)
    async with session_scope() as session:
        presence = PresenceService(session, actor_id=ACTOR)
        snapshot = await presence.snapshot(now=_at(840))
        assert snapshot.social_load == 0 and snapshot.satiety == 25 and snapshot.availability == "available"
        row = await session.get(PresenceState, ACTOR)
        assert (row.energy, row.revision, row.settled_at) == (31, 0, _at(540) - timedelta(hours=4))
