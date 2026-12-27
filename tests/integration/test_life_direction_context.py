"""The role can identify its own projects without guessing by title or recency."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling.domains.goals.service import GoalsService
from ling.domains.work.plan import LIFE_WORK_LIMIT, life_view
from ling.infra.db import session_scope
from ling.infra.models import GoalRow, WorkRow
from ling.kernel.independent_activity import consider
from tests.integration.test_solitude import _start
from tests.integration.test_work import Model, command, get, post
from tests.integration.test_work_direction import NOTE, TITLE, add, change
from tests.integration.test_work_direction_forget import forget

pytestmark = pytest.mark.w0_web
NOW = datetime(2030, 3, 7, 4, tzinfo=UTC)


async def _other_goals(e, horizon):
    async with session_scope() as db:
        service = GoalsService(db, actor_id=e.settings.actor_id)
        for i in range(9):
            await service.create_goal(title=f"另一份计划 {i}", horizon=horizon)
        return await service.create_goal(title=TITLE, note="另一件同名的事", horizon=horizon)


async def _choose(e, model, offset=0):
    now = NOW + timedelta(days=offset)
    await consider(e.settings, model, now=now, **await _start(e, now))
    return model.inputs[0]


async def test_older_direction_is_selectable_and_exact_link_survives_newer_plans(logged_in):
    e = logged_in
    original = await add(e)
    gid = original["goal_id"]
    same = await _other_goals(e, "short")
    async with session_scope() as db:
        await GoalsService(db, actor_id="other").create_goal(title="另一个角色的打算", horizon="long")
    model = Model(dict(action="work", goal="试画夜雨", goal_id=gid))
    before = await _choose(e, model)
    available = {item["id"]: item for item in before["长期方向"]}
    assert gid in available and available[gid]["note"] == NOTE
    assert available[gid]["horizon"] == "long" and available[same.goal_id]["horizon"] == "short"
    assert "另一个角色的打算" not in str(before)
    [created] = (await e.client.get("/v1/work")).json()
    wid = created["id"]
    await _other_goals(e, "long")
    tomorrow = await _choose(e, Model(dict(action="resume_work", target=wid)), 1)
    [summary] = tomorrow["自己在做或做过的事"]
    assert summary["id"] == wid and summary["可继续"] and summary["goal_id"] == gid
    assert NOTE in str(tomorrow["长期方向"])
    assert (await get(e, wid, "/events"))[-1]["kind"] == "priority"
    original = await change(e, original, note="下次画雨后的候车亭")
    await command(e, wid, "pause")
    paused = await _choose(e, Model(dict(action="resume_work", target=wid)), 2)
    [summary] = paused["自己在做或做过的事"]
    assert not summary["可继续"] and summary["goal_id"] == gid
    assert (await get(e, wid))["state"] == "paused"
    assert NOTE not in str(paused) and original["note"] in str(paused)
    await forget(e, original)
    after = await _choose(e, Model(dict(action="rest")), 3)
    assert gid not in str(after) and original["note"] not in str(after)
    assert after["自己在做或做过的事"][0]["id"] == wid


async def test_unattached_directions_return_without_changing_progress(logged_in):
    e = logged_in
    newest = [await _other_goals(e, horizon) for horizon in ("short", "long")]
    async with session_scope() as db:
        actor = e.settings.actor_id
        service = GoalsService(db, actor_id=actor)
        before = await service.list_goals()
        seen = set()
        for offset in range(len(before)):
            menu = await life_view(db, actor, NOW + timedelta(days=offset))
            choices = {g["id"] for g in menu["长期方向"]}
            assert len(choices) <= LIFE_WORK_LIMIT
            assert {g.goal_id for g in newest} <= choices
            seen.update(choices)
        assert seen == {g.goal_id for g in before}
        assert await service.list_goals() == before


async def test_private_commission_does_not_surface_as_associated_work(logged_in):
    e = logged_in
    item = await add(e)
    win = (await e.client.post("/v1/sessions", json={"title": "私人请求"})).json()["session_id"]
    private = await post(e, dict(objective="不要透露我约的稿", window_id=win, goal_id=item["goal_id"]))
    view = await _choose(e, Model(dict(action="rest")))
    assert NOTE in str(view["长期方向"])
    assert private["id"] not in str(view) and "不要透露我约的稿" not in str(view)


@pytest.mark.parametrize("operation", ["forget", "change"])
async def test_queued_direction_is_rechecked_before_the_model_receives_it(logged_in, operation):
    e = logged_in
    item = await add(e)
    attempts = []

    class Queued(Model):
        async def stream(self, config, **kwargs):
            attempts.append("queued")
            if operation == "forget":
                await forget(e, item)
            else:
                await change(e, item, note="方向已经变了")
            await kwargs["recheck_authorization"]()
            attempts.append("sent")
            async for part in super().stream(config, **kwargs):
                yield part

    model = Queued(dict(action="work", goal="继续旧方向", goal_id=item["goal_id"]))
    await consider(e.settings, model, now=NOW, **await _start(e, NOW))
    assert attempts == ["queued"]
    async with session_scope() as db:
        assert await db.scalar(select(WorkRow.id)) is None


async def test_handoff_reloads_direction_and_work_after_concurrent_edits(logged_in):
    e = logged_in
    initial = await add(e)
    gid = initial["goal_id"]
    await _choose(e, Model(dict(action="work", goal="试画夜雨", goal_id=gid)))
    async with session_scope() as db:
        previous = await db.get_one(GoalRow, gid)
        work = (await db.scalars(select(WorkRow))).one()
        await change(e, initial, note="换成日出")
        await command(e, work.id, "pause")
        menu = await life_view(db, e.settings.actor_id, NOW, lock=True)
        [goal] = menu["长期方向"]
        [item] = menu["自己在做或做过的事"]
        assert goal["id"] == previous.id and goal["note"] == "换成日出"
        assert item["id"] == work.id and not item["可继续"] and item["state"] == "paused"


async def test_deleting_a_linked_direction_while_choosing_does_not_prioritize_the_work(logged_in):
    e = logged_in
    item = await add(e)
    gid = item["goal_id"]
    await _choose(e, Model(dict(action="work", goal="试画夜雨", goal_id=gid)))
    [work] = (await e.client.get("/v1/work")).json()
    wid = work["id"]

    async def stale():
        await forget(e, item)
        return dict(action="resume_work", target=wid)

    during = await _choose(e, Model(stale), 1)
    assert during["自己在做或做过的事"][0]["goal_id"] == gid
    assert not any(event["kind"] == "priority" for event in await get(e, wid, "/events"))
    after = await _choose(e, Model(dict(action="resume_work", target=wid)), 2)
    assert gid not in str(after) and NOTE not in str(after)
    assert (await get(e, wid, "/events"))[-1]["kind"] == "priority"
