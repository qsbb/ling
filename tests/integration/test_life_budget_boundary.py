from datetime import UTC, datetime, timedelta

import pytest

from ling.infra.db import session_scope
from ling.infra.models import PresenceState
from tests.integration.test_activity_boundaries import ACTOR, _at, _seed_day, _seed_routine, _tick
from tests.integration.test_life_policy import _publish
from tests.integration.test_tools_turn_wiring import _bind_model, _web_turn
from tests.integration.test_tools_turn_wiring import endpoint as endpoint


async def test_recovery_after_a_quiet_day_does_not_require_a_chat(web_env, monkeypatch):
    """A projected low must become the starting point for actual recovery at the next boundary."""
    await _seed_routine()
    await _seed_day()
    async with session_scope() as session:
        session.add(PresenceState(actor_id=ACTOR, energy=30, social_load=20, satiety=70,
                                  settled_at=_at(540) - timedelta(hours=4), revision=0))

    async def state():
        async with session_scope() as session:
            row = await session.get(PresenceState, ACTOR)
            return row.energy, row.settled_at, row.revision

    await _tick(monkeypatch, 540)
    tired = await state()
    assert tired[0] <= 25 and tired[1] == _at(540)
    await _tick(monkeypatch, 545)
    assert await state() == tired
    await _tick(monkeypatch, 840)
    recovered = await state()
    assert recovered[0] > 25 and recovered[1] == _at(840) and recovered[2] > tired[2]


async def test_published_zero_decay_is_respected_at_the_boundary(logged_in, monkeypatch):
    await _seed_routine()
    await _seed_day()
    config = await _publish(logged_in, {"life": {"energy_decay_per_hour": 0}})
    assert config["life"]["energy_decay_per_hour"] == 0
    async with session_scope() as session:
        session.add(PresenceState(actor_id=ACTOR, energy=30, social_load=20, satiety=70,
                                  settled_at=_at(540) - timedelta(hours=4), revision=0))
    await _tick(monkeypatch, 540)
    async with session_scope() as session:
        row = await session.get(PresenceState, ACTOR)
        assert row.energy == 30 and row.settled_at == _at(540) and row.social_load < 20


@pytest.mark.parametrize(("rate", "projected"), [(0, 54), (2, 46)])
async def test_prompt_and_dashboard_read_the_same_policy_without_settling(logged_in, endpoint, rate, projected):
    await _bind_model(logged_in, enabled=False)
    await _publish(logged_in, {
        "life": {"energy_decay_per_hour": rate},
        "dialogue": {"private_may_stay_silent": False},
    })
    # A draft with the opposite effect must stay invisible until published.
    draft = await logged_in.client.put("/v1/settings/draft", json={"life": {"energy_decay_per_hour": 2 - rate}})
    assert draft.status_code == 200
    actor = logged_in.settings.actor_id
    last = datetime.now(UTC) - timedelta(hours=4)
    async with session_scope() as session:
        session.add(PresenceState(actor_id=actor, energy=54, social_load=20, satiety=70,
                                  settled_at=last, revision=0))
    events = await _web_turn(logged_in, text="想和你聊聊。")
    assert events[-1][0] == "turn.completed"
    prompt = "\n".join(m["content"] for m in endpoint.requests[-1]["messages"])
    assert ("你精神一般" in prompt) == (projected <= 50)
    result = await logged_in.client.get("/v1/dashboard")
    presence = result.json()["sections"]["presence"]["data"]
    assert presence["energy"] == projected
    async with session_scope() as session:
        row = await session.get(PresenceState, actor)
        assert (row.energy, row.settled_at, row.revision) == (54, last, 0)


async def test_rest_recovers_even_without_another_day_plan(web_env, monkeypatch):
    from ling.domains.presence.service import PresenceService

    await _seed_routine()
    async with session_scope() as session:
        session.add(PresenceState(actor_id=ACTOR, energy=30, social_load=20, satiety=70,
                                  settled_at=_at(540) - timedelta(hours=4), revision=0))
    for minute in (540, 540, 545, 840):
        await _tick(monkeypatch, minute)
    async with session_scope() as session:
        presence = PresenceService(session, actor_id=ACTOR)
        assert (await presence.snapshot(now=_at(840))).availability != "resting"
        row = await session.get(PresenceState, ACTOR)
        assert row.revision == 1 and row.settled_at == _at(540)
