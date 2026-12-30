"""Price the actual life decision and retain exactly the authorized sources it could use."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.goals.service import GoalsService
from ling.infra.db import session_scope
from ling.infra.models import AgendaObservationItemRow, GoalRow, IntentRow
from ling.infra.motives import LifeMotive
from ling.kernel import solitude_sources
from ling.models.request_limits import estimate_input_tokens
from ling.ports.config import ProfileBinding, ProviderModel
from ling.ports.model import ChatMessageIn
from ling.settings.service import ConfigService
from tests.integration.test_life_association_worker import lifecycle as lifecycle  # noqa: F401
from tests.integration.test_life_creation import _choose, _step
from tests.integration.test_life_motives import BIRD, _visible
from tests.integration.test_life_motives import motive_gap as motive_gap  # noqa: F401
from tests.integration.test_solitude import route as route  # noqa: F401

pytestmark = pytest.mark.w0_web


async def _offers(env, now, count):
    actor = env.settings.actor_id
    labels = {f"offer-{i}": f"第{i}号观察。" + "窗边的架子上还留着墨迹。" * 20 for i in range(count)}
    async with session_scope() as db:
        for ident, text in labels.items():
            db.add(AgendaObservationItemRow(
                actor_id=actor, key=ident, content={"text": text}, updated_at=now - timedelta(seconds=1),
            ))
        db.add(AgendaObservationItemRow(
            actor_id=actor, key="disabled", content={"text": "从未获准给她读的手记"}, enabled=False,
        ))
    return labels


async def _disable(env, ident):
    async with session_scope() as db:
        row = await db.get_one(AgendaObservationItemRow, (env.settings.actor_id, ident))
        row.enabled = False


def _window(monkeypatch, tokens, *, action=False):
    original = ConfigService.effective

    async def config(self):
        cfg = await original(self)
        route = cfg.resolve_profile("reflection")
        provider = cfg.providers[route.provider_id]
        model = ProviderModel(route.model_id, context_window_tokens=tokens)
        profiles = dict(cfg.profiles)
        if action:
            profiles["life.action"] = ProfileBinding("life.action", route.provider_id, route.model_id)
        return replace(cfg, providers={**cfg.providers, provider.provider_id: replace(provider, models=(model,))},
                       profiles=profiles)

    monkeypatch.setattr(ConfigService, "effective", config)


def _cost(route):
    content = route.last_observation
    prompt = route.entries[-1].removesuffix(content)
    return estimate_input_tokens((ChatMessageIn("system", prompt), ChatMessageIn("user", content)))


@pytest.mark.parametrize("window,count", [(None, 9), (32768, 9), (4096, 16), (65536, 64)])
async def test_gap_binds_only_shown_sources_and_can_revisit_a_wish_next_day(
    logged_in, motive_gap, route, monkeypatch, window, count,
):
    _window(monkeypatch, window)
    labels = await _offers(logged_in, route.now, count)
    wire = await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    shown = {key for key, text in labels.items() if text in wire}
    assert "从未获准给她读的手记" not in wire
    assert not any(key in wire for key in labels)
    if window:
        assert _cost(route) <= window * 3 // 4
    if count == 9:
        assert shown == labels.keys()
    elif count == 64:
        assert len(shown) >= 48 and len(shown) < count
    else:
        assert 2 < len(shown) < count
    async with session_scope() as db:
        [saved] = (await db.scalars(select(LifeMotive))).all()
        assert len(saved.sources) < solitude_sources.MAX_SOURCES
        assert sum(key.startswith("observation:") for key in saved.sources) == len(shown)
    if skipped := labels.keys() - shown:
        await _disable(logged_in, next(iter(skipped)))
    assert BIRD in await _visible(logged_in)
    again = await motive_gap({"decision": "pass", "basis": []})
    assert BIRD in again
    if window:
        assert _cost(route) <= window * 3 // 4
    await _disable(logged_in, next(iter(shown)))
    assert BIRD not in await _visible(logged_in)
    assert route.calls == ["reflection", "reflection"]


async def test_gap_keeps_a_complete_long_motive_and_its_reservation(logged_in, motive_gap, route):
    wish = "我想等到灰喜鹊自己飞过来。" * 20
    caution = "不要为了看清就靠近。" * 16
    await motive_gap({"decision": "remember_motive", "note": wish, "tension": caution, "basis": []})
    assert wish in await _visible(logged_in)
    again = await motive_gap({"decision": "pass", "basis": []})
    assert wish in again and caution in again
    assert len(json.loads(route.last_observation)["motives"]) == 1


async def test_expanding_a_note_keeps_the_selected_detail_and_the_first_pages_proof(
    logged_in, motive_gap, route, monkeypatch,
):
    _window(monkeypatch, 4096)
    labels = await _offers(logged_in, route.now - timedelta(days=3), 12)
    title = "留意巢材的变化"
    note = "只站在窗后，不要靠近。" * 94
    async with session_scope() as db:
        goal = await GoalsService(db, actor_id=logged_in.settings.actor_id).create_goal(title=title, note=note)
        (await db.get_one(GoalRow, goal.goal_id)).updated_at = route.now
    route.answers.append({"decision": "read", "ref": "g1", "basis": []})
    wire = await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    assert len(route.entries) == 2
    assert title in route.entries[0] and note not in route.entries[0]
    assert note in wire and _cost(route) <= 3072
    earlier = {key for key, text in labels.items() if text in route.entries[0] and text not in wire}
    assert earlier and BIRD in await _visible(logged_in)
    await _disable(logged_in, next(iter(earlier)))
    assert BIRD not in await _visible(logged_in)


async def test_a_too_large_optional_motive_does_not_hide_a_fitting_one(logged_in, motive_gap, route, monkeypatch):
    from ling.domains.understanding import motives

    await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    long_note = "还有件需要过几天再慢慢核实的事。" * 18
    async with session_scope() as db:
        [original] = (await db.scalars(select(LifeMotive))).all()
        motives.remember(
            db, actor=original.actor_id, persona=original.persona_id, opportunity="large-example",
            now=original.created_at + timedelta(minutes=2),
            change=motives.MotiveChange("remember_motive", None, long_note, "有点担心会打扰到它。" * 15),
            sources=original.sources,
        )
    _window(monkeypatch, 1800)
    again = await motive_gap({"decision": "pass", "basis": []})
    assert BIRD in again and long_note not in again and _cost(route) <= 1350
    assert json.loads(route.last_observation)["motives"][0]["id"] == "m1"


@pytest.mark.parametrize("window", [None, 32768, 4096])
async def test_activity_prices_whole_items_and_retains_only_the_actual_readings(
    logged_in, lifecycle, route, monkeypatch, window,
):
    _window(monkeypatch, window, action=True)
    labels = await _offers(logged_in, route.now, 13)
    await lifecycle({"action": "rest"})
    assert route.calls == ["life.action"]
    wire = route.entries[-1]
    assert "从未获准给她读的手记" not in wire
    shown = {key for key, text in labels.items() if text in wire}
    if window == 4096:
        assert 2 < len(shown) < len(labels)
        assert _cost(route) <= 3072
    else:
        assert shown == labels.keys()
    assert json.loads(route.last_observation)["自己的模拟身体"]


@pytest.mark.parametrize("withdrawn", ["read", "not_read"])
async def test_activity_rechecks_the_sources_that_its_provider_was_about_to_read(
    logged_in, lifecycle, route, monkeypatch, withdrawn,
):
    _window(monkeypatch, 4096, action=True)
    labels = await _offers(logged_in, route.now, 12)
    original = route.stream
    sent = []

    async def queued(cfg, **kwargs):
        wire = kwargs["messages"][-1].content
        key = next(k for k, text in labels.items() if (text in wire) == (withdrawn == "read"))
        await _disable(logged_in, key)
        await kwargs["recheck_authorization"]()
        sent.append(wire)
        async for item in original(cfg, **kwargs):
            yield item

    route.stream = queued
    await lifecycle({"action": "rest"})
    assert len(sent) == int(withdrawn == "not_read")


async def test_a_private_observation_cannot_become_an_unbound_search_or_project(
    logged_in, lifecycle, route, monkeypatch,
):
    _window(monkeypatch, 32768, action=True)
    labels = await _offers(logged_in, route.now, 1)
    await lifecycle({"action": "act", "goal": "找一下第0号观察里的书架"})
    assert labels["offer-0"] in route.entries[0]
    assert "independent" in route.entries[0]
    async with session_scope() as db:
        assert await db.scalar(select(IntentRow.id)) is None


async def test_authorized_observations_do_not_prevent_an_independent_new_action(logged_in, lifecycle, route):
    original = route.stream
    labels = await _offers(logged_in, route.now, 2)
    goal = "找找木风铃的制作方法"

    async def choose(cfg, **kwargs):
        if route.calls:
            route.decision = {"action": "act", "goal": goal}
        async for item in original(cfg, **kwargs):
            yield item

    route.stream = choose
    await lifecycle({"action": "independent"})
    assert route.calls == ["life.action", "life.action"]
    assert all(text in route.entries[0] and text not in route.entries[1] for text in labels.values())
    assert "这一刻的观察" not in route.entries[1]
    async with session_scope() as db:
        assert (await db.scalars(select(IntentRow.goal))).one() == goal


@pytest.mark.parametrize("window", [4096, 65536])
async def test_private_draft_uses_a_selected_motive_even_with_many_current_observations(
    logged_in, motive_gap, route, monkeypatch, window,
):
    _window(monkeypatch, window, action=True)
    await motive_gap({"decision": "remember_motive", "note": BIRD, "basis": []})
    settings = logged_in.settings
    folder = settings.data_dir / "actor-workspaces" / settings.actor_id
    folder.mkdir(parents=True, exist_ok=True)
    labels = await _offers(logged_in, route.now, 64)
    await _choose(logged_in, route, {"action": "act", "ref": "m1"})
    assert BIRD in route.entries[-1] and "试写私稿" in route.entries[-1]
    assert _cost(route) <= window * 3 // 4
    shown = {key for key, text in labels.items() if text in route.entries[-1]}
    assert shown and labels.keys() - shown
    await _disable(logged_in, next(iter(labels.keys() - shown)))
    packet = await _step(route, {"action": "save_work", "format": "md", "text": "伸着长长的脖子。"})
    assert BIRD in str(packet) and "第0号观察" not in str(packet)
    assert [p.read_text() for p in folder.iterdir()] == ["伸着长长的脖子。"]
