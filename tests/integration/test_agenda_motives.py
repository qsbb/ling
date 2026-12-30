"""A private wish may inform a day without becoming a command or a contact permission."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling import config, worker
from ling.domains.agenda.contacts import PlanningContext, contact_need_ref
from ling.domains.agenda.observation_sources import observe_agenda
from ling.domains.understanding import motives
from ling.infra.agenda_source_refs import current_authored_references, stale_schedule_observations
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import ScheduleSegmentRow
from ling.infra.motives import LifeMotive
from tests.integration.test_agenda_progress import FOCUS, _focus, _outline
from tests.integration.test_life_model_routing import publish
from tests.integration.test_life_motives import BIRD, MOTIVES, _visible
from tests.integration.test_life_motives import motive_gap as motive_gap  # noqa: F401
from tests.integration.test_life_timeline import TZ
from tests.integration.test_solitude import _desk
from tests.integration.test_solitude import route as route  # noqa: F401

pytestmark = pytest.mark.w0_web
DOUBT = "但怕靠得太近打扰它"
PAUSE = "/v1/life/observations/autonomous-pause"


async def _remember(env, gap):
    await gap({"decision": "remember_motive", "note": BIRD, "tension": DOUBT, "basis": []})
    return (await _visible(env))[BIRD]


async def _observe(route, *, mode="outline", settings=None, **kwargs):
    settings = settings or worker.get_settings()
    async with session_scope() as db:
        result = await observe_agenda(
            db, actor_id=settings.actor_id, mode=mode, now=route.now, settings=settings,
            budget=None, timezone=TZ, **kwargs,
        )
    assert not result.source_failure
    return result


async def _proof(route):
    observation = await _observe(route)
    [item] = [item for item in observation.facts if item.source == "life_motive"]
    assert item.plan_reference
    return item.plan_reference


async def _current(route, proof):
    async with session_scope() as db:
        return proof in await current_authored_references(db, worker.get_settings().actor_id, route.now, (proof,))


async def test_only_own_day_can_consider_both_the_wish_and_its_reservation(logged_in, motive_gap, route):
    saved = await _remember(logged_in, motive_gap)
    for mode in ("outline", "refine", "replan"):
        observed = await _observe(route, mode=mode)
        [item] = [v for v in observed.facts if v.source == "life_motive"]
        assert item.fact.is_private and item.plan_reference
        facts = str(observed.model_facts())
        assert BIRD in facts and DOUBT in facts and "牵挂" in facts
        assert saved["id"] not in facts and BIRD not in item.plan_reference
        plan = PlanningContext(observation=observed)
        assert plan.private_output and contact_need_ref(plan, item.alias) is None
    settings = worker.get_settings()
    for options in (
        {"subject_id": logged_in.subject_id}, {"audience": "recipient", "subject_id": logged_in.subject_id},
        *({"mode": mode} for mode in ("contact", "activity", "solitude", "phone", "work")),
        *({"settings": replace(settings, **{flag: False})} for flag in (
            "autonomous_life_enabled", "life_motives_enabled", "agenda_observation_enabled",
        )),
    ):
        obs = await _observe(route, **options)
        assert all(v.source != "life_motive" for v in obs.facts)
        assert BIRD not in str(obs.model_facts()) and DOUBT not in str(obs.model_facts())
    assert (await logged_in.client.put(PAUSE, json={"paused": True})).status_code == 200
    assert BIRD not in str((await _observe(route)).model_facts())


async def test_motive_corrected_while_planning_rejects_a_late_result(
    logged_in, motive_gap, route, monkeypatch,
):
    saved = await _remember(logged_in, motive_gap)

    async def correct():
        response = await logged_in.client.put(
            f"{MOTIVES}/{saved['id']}", json={"expected_revision": saved["revision"], "text": "想去听风"},
        )
        assert response.status_code == 200

    day, result, prompts = await _outline(route, monkeypatch, correct)
    assert BIRD in prompts[0] and DOUBT in prompts[0] and saved["id"] not in prompts[0]
    assert result.state != "ready" and not await _focus(route, day)


@pytest.mark.parametrize("choice", ["satisfy_motive", "drop_motive", "shelve_motive", "revise_motive"])
async def test_changing_ones_mind_does_not_withdraw_the_day_but_erasure_does(
    logged_in, motive_gap, route, monkeypatch, choice,
):
    saved = await _remember(logged_in, motive_gap)
    day, result, prompts = await _outline(route, monkeypatch)
    assert result.state == "ready" and BIRD in prompts[0]
    assert await _focus(route, day) == FOCUS
    async with session_scope() as db:
        [segment] = (await db.scalars(select(ScheduleSegmentRow).where(
            ScheduleSegmentRow.title == "旧稿今晚接着看",
        ))).all()
        assert segment.visibility == "actor_private"
        assert BIRD not in str(segment.source_event_ids)
        segment_id = segment.id
    extra = {"note": "这次只听鸟鸣"} if choice == "revise_motive" else {}
    await motive_gap({"decision": choice, "basis": ["m1"], "ref": "m1", **extra}, advance=False)
    route.now += timedelta(minutes=2)
    wire = str((await _observe(route)).model_facts())
    assert BIRD not in wire and (("这次只听鸟鸣" in wire) == bool(extra))
    assert await _focus(route, day) == FOCUS
    response = await logged_in.client.delete(
        f"{MOTIVES}/{saved['id']}", params={"expected_revision": saved["revision"] + 1},
    )
    assert response.status_code == 204
    route.now += timedelta(minutes=1)
    assert not await _focus(route, day)
    async with session_scope() as db:
        assert await stale_schedule_observations(
            db, actor_id=logged_in.settings.actor_id, now=route.now, segment_ids=[segment_id],
        ) == {segment_id}
        row = await db.get_one(LifeMotive, saved["id"])
        assert not row.sources and not row.prior_sources


async def test_saved_plan_keeps_its_actual_sources_when_offered_set_rotates_and_motive_closes(
    logged_in, motive_gap, route, monkeypatch,
):
    paths = _desk(logged_in)
    # With one entry the newest change always occupies the only place. Other
    # capacities rotate by day and random row ids, so five dates prove nothing.
    await publish(logged_in.client, {"memory": {"max_injected_memories": 1}})
    saved = await _remember(logged_in, motive_gap)
    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    proof = await _proof(route)
    assert await _current(route, proof)
    async with independent_session_scope() as db:
        original = await db.get_one(LifeMotive, saved["id"])
        key = next(key for key in original.sources if key.startswith("work:"))
        motives.remember(
            db, actor=original.actor_id, persona=original.persona_id,
            opportunity="other", now=route.now + timedelta(minutes=1),
            change=motives.MotiveChange("remember_motive", None, "另一件小事"),
            sources=original.sources,
        )
    route.now += timedelta(days=1)
    visible = str((await _observe(route)).model_facts())
    assert "另一件小事" in visible and BIRD not in visible
    assert await _current(route, proof)
    async with session_scope() as db:
        original = await db.get_one(LifeMotive, saved["id"])
        assert motives.set_state(
            original, change=motives.MotiveChange("drop_motive", None), now=route.now, sources={},
        )
    assert await _current(route, proof)
    next(p for p in paths if "work:" + p.name == key).unlink()
    assert not await _current(route, proof)

async def test_a_chat_change_request_never_carries_an_unrelated_private_wish(
    logged_in, motive_gap, route, monkeypatch,
):
    from tests.integration.test_schedule_replan import (
        _at,
        _replan,
        _reply,
        _seed_day,
        _seed_routine,
    )

    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    await _remember(logged_in, motive_gap)
    day = route.now.date()
    route.now = _at(18 * 60 + 30, day=day)
    await _seed_routine()
    assert BIRD in str((await _observe(route, mode="replan")).model_facts())
    ids = await _seed_day(plan_day=day)
    proof = await _proof(route)
    private_title = "去池边观察那只独脚小鸟"
    async with session_scope() as db:
        block = await db.get_one(ScheduleSegmentRow, ids["work"])
        block.title = private_title
        block.visibility = "actor_private"
        block.source_event_ids = [*block.source_event_ids, proof]
    result, router = await _replan(
        route.now, "我们七点去看电影吧", turn_id="invite-with-wish",
        responses=[_reply(day_spans=[(day, 19 * 60, 20 * 60)])],
    )
    assert router.calls and result.state == "accepted"
    assert all(BIRD not in prompt and DOUBT not in prompt for prompt in router.prompts)
    assert all(private_title not in prompt for prompt in router.prompts)
    assert any("私人安排" in prompt for prompt in router.prompts)


async def test_turning_off_automatic_memory_closes_both_new_and_retained_readers(
    logged_in, motive_gap, route, monkeypatch,
):
    from tests.integration.test_life_model_routing import publish

    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    await _remember(logged_in, motive_gap)
    proof = await _proof(route)
    assert await _current(route, proof)
    await publish(logged_in.client, {"memory": {"max_injected_memories": 0}})
    assert BIRD not in str((await _observe(route)).model_facts())
    assert not await _current(route, proof)


@pytest.mark.parametrize("withdraw", ["correct", "expire"])
async def test_old_plan_permissions_disappear_on_correction_or_expiry(
    logged_in, motive_gap, route, monkeypatch, withdraw,
):
    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    saved = await _remember(logged_in, motive_gap)
    proof = await _proof(route)
    await motive_gap({"decision": "revise_motive", "ref": "m1", "basis": [], "note": "改听雨声"})
    assert await _current(route, proof)
    async with session_scope() as db:
        row = await db.get_one(LifeMotive, saved["id"])
        assert row.prior_sources and BIRD not in str(row.prior_sources) and DOUBT not in str(row.prior_sources)
    if withdraw == "correct":
        response = await logged_in.client.put(
            f"{MOTIVES}/{saved['id']}", json={"expected_revision": saved["revision"] + 1, "text": "只听芦苇"},
        )
        assert response.status_code == 200
        route.now += timedelta(minutes=1)
        facts = str((await _observe(route)).model_facts())
        assert "只听芦苇" in facts and BIRD not in facts
    else:
        route.now += timedelta(days=3651)
        await worker.handle_memory_archive({})
    assert not await _current(route, proof)
    async with session_scope() as db:
        assert not (await db.get_one(LifeMotive, saved["id"])).prior_sources

@pytest.mark.parametrize("still_active", [True, False])
async def test_a_private_plan_cannot_reintroduce_motive_text_into_an_independent_request(
    logged_in, motive_gap, route, monkeypatch, still_active,
):
    from ling.kernel import independent_activity
    from tests.integration.test_solitude import _start

    monkeypatch.setattr(config, "get_settings", worker.get_settings)
    saved = await _remember(logged_in, motive_gap)
    proof = await _proof(route)
    if not still_active:
        async with session_scope() as db:
            row = await db.get_one(LifeMotive, saved["id"])
            assert motives.set_state(
                row, change=motives.MotiveChange("drop_motive", None), now=route.now, sources={},
            )
    title = "去看看那只鱼塘边的白鹭"
    original = route.stream

    async def choose(*args, **kwargs):
        route.decision = {"action": "rest" if route.calls[-1] == "life.action" else "independent"}
        async for chunk in original(*args, **kwargs):
            yield chunk

    route.stream = choose
    await _start(logged_in, route.now, refs=(proof,), title=title)
    claim = await worker.claim_next_outbox_event(only_topic=independent_activity.CONSIDER)
    assert claim and await worker._run_claim(claim)
    assert route.calls == ["reflection", "life.action", "life.action"]
    assert title in route.entries[-2] and (BIRD in route.entries[-2]) == still_active
    assert all(t not in route.entries[-1] for t in (BIRD, DOUBT, title, saved["id"]))
    assert "时段结束" in route.entries[-1] and "可用能力" in route.entries[-1]
