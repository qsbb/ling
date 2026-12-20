"""A work decision stays tied to the specific commission and its selected direction."""

from dataclasses import replace
from datetime import timedelta

import pytest

from ling.domains.agenda.observation_sources import (
    observation_dependencies,
    observation_dependencies_current,
    read_observation,
)
from ling.domains.work import plan
from ling.infra.db import session_scope
from ling.infra.models import GoalRow, Window, WorkRow, utcnow
from ling.kernel.materials import MaterialReader, WorkScope
from tests.integration.test_audience_snapshot import _window
from tests.integration.test_material_evidence import _request
from tests.integration.test_work import Model, advance, get, post
from tests.integration.test_work_direction import NOTE, TITLE, add

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(
    "change", ["none", "material", "window", "subject", "direction", "revision", "archived"]
)
async def test_only_the_bound_work_input_can_be_committed(logged_in, change):
    env = logged_in
    first = await _window(env)
    other = await _window(env)
    key = (await add(env))["goal_id"]
    alternative = (await add(env, key="other", title="另一件私事"))["goal_id"]
    wid = (
        await post(
            env,
            {
                "objective": "约好的一首小诗",
                "window_id": first,
                "material": "获准引用的茶笺",
                "goal_id": key,
            },
        )
    )["id"]
    async with session_scope() as db:
        original = await plan.goal(db, await db.get_one(WorkRow, wid))
        assert original and original["title"] == TITLE

    async def model_return():
        async with session_scope() as db:
            work = await db.get_one(WorkRow, wid)
            if change == "material":
                work.progress = {**work.progress, "material": "收回原稿后换的茶笺"}
            elif change == "window":
                work.window_id = other
            elif change == "subject":
                work.subject_id = "other-person"
            elif change == "direction":
                # Two distinct sources may display identical prose AND timestamp.
                old = await db.get_one(GoalRow, key)
                new = await db.get_one(GoalRow, alternative)
                new.title, new.updated_at = old.title, old.updated_at
                work.source = {**work.source, "goal": alternative}
                await db.flush()
                assert await plan.goal(db, work) == original
            elif change == "revision":
                work.revision += 1
            elif change == "archived":
                (await db.get_one(Window, first)).archived = True
        return {"action": "write", "text": "沿用初稿的诗"}

    model = Model(model_return)
    assert await advance(env.settings, model)
    (request,) = model.inputs
    assert request["方向"] == original and request["授权材料"] == "获准引用的茶笺"
    for forbidden in (key, alternative, first, other, env.subject_id, "另一件私事"):
        assert forbidden not in str(request)
    if change in {"archived", "subject"}:
        await get(env, wid, code=404)
        async with session_scope() as db:
            row = await db.get_one(WorkRow, wid)
            assert row.state == "blocked" and not row.progress.get("latest")
    else:
        status = await get(env, wid)
        assert bool(status["latest"]) == (change == "none")
        if change != "none":
            assert status["state"] == "ready"


async def test_only_agenda_lists_active_directions_and_rechecks_the_exact_key(logged_in):
    env = logged_in
    key = (await add(env))["goal_id"]
    await post(env, {"objective": "不带背景的练笔", "material": "只许参考这一段"})
    q = _request(env)
    async with session_scope() as db:
        observation = await read_observation(db, q, env.settings)
        selected = tuple(item for item in observation.facts if item.source == "goals")
        assert [i.fact.key for i in selected] == [key]
        assert selected[0].fact.text == TITLE and selected[0].fact.explanation == NOTE
        refs = observation_dependencies(replace(observation, facts=selected), q)
        for index in range(8):
            db.add(
                GoalRow(
                    id=f"newer-{index}",
                    actor_id=q.actor_id,
                    title=f"新方向{index}",
                    updated_at=utcnow() + timedelta(seconds=index),
                )
            )
        await db.flush()
        refreshed = await read_observation(
            db, replace(q, now=utcnow() + timedelta(minutes=1)), env.settings
        )
        assert TITLE not in str(refreshed.model_facts())
        assert len([item for item in refreshed.facts if item.source == "goals"]) == 8
        assert refs and await observation_dependencies_current(db, env.settings, refs, now=utcnow())
        (await db.get_one(GoalRow, key)).state = "dropped"
        await db.flush()
        assert await observation_dependencies_current(db, env.settings, refs, now=utcnow()) is False
    model = Model({"action": "write", "text": "自行练习"})
    assert await advance(env.settings, model)
    (work,) = model.inputs
    assert work["授权材料"] == "只许参考这一段" and work["方向"] is None
    assert TITLE not in str(work) and NOTE not in str(work) and "新方向" not in str(work)


async def test_a_work_label_is_not_a_grant_and_revocation_prevents_the_request(logged_in):
    env = logged_in
    win = await _window(env)
    goal = (await add(env))["goal_id"]
    wid = (
        await post(
            env,
            {
                "objective": "写一则短讯",
                "material": "仅供短讯使用",
                "window_id": win,
                "goal_id": goal,
            },
        )
    )["id"]
    async with session_scope() as db:
        work = await db.get_one(WorkRow, wid)
        scope = WorkScope.capture(work, utcnow())
        reader = MaterialReader(db, scope)
        original = await reader.commission(work)
        assert original and original.material == "仅供短讯使用"
        assert original.direction == await plan.goal(db, work)
        for other in (replace(scope, subject_id="another"), replace(_request(env), mode="work")):
            wrong = MaterialReader(db, other)
            assert await wrong.commission(work) is None
            assert not await wrong.goals()
        assert not await reader.goals()  # Work reads only its own selected direction.
        (await db.get_one(Window, win)).archived = True
        await db.flush()
        assert await reader.commission(work) is None
    model = Model({"action": "write", "text": "过期答复"})
    await advance(env.settings, model)
    assert not model.inputs
    async with session_scope() as db:
        assert (await db.get_one(WorkRow, wid)).state == "blocked"
