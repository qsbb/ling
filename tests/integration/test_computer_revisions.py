"""Late corrections on a real offline editor. Keep the first export independently inspectable."""

import asyncio
import json

import pytest

from tests.fixtures.computer_use.verify import verify
from tests.integration.test_computer_changes import change, post
from tests.integration.test_computer_companion import FIXTURES, Browser, done, linked
from tests.integration.test_computer_use import Scripted

pytestmark = pytest.mark.w0_web
EAST = "只给东岸渡口加一个标记，保留其他地点，另存一份 JSON 副本"
WEST = "只给西岸渡口加一个标记，保留其他地点，另存一份 JSON 副本"
BOTH = "保留现在已有的东岸标记，只给西岸渡口新增一个标记，保留其他地点，另存一份 JSON 副本"
EAST_BUTTON = "东岸 · 渡口"
WEST_BUTTON = "西岸 · 渡口"
SAVE = ["另存副本", "保存副本"]


class Press(Scripted):
    """Script proposals by visible label. A separate checker reads the downloaded bytes."""

    def __init__(self, *steps):
        super().__init__()
        self.steps = list(steps)

    async def stream(self, cfg, **kwargs):
        controls = json.loads(kwargs["messages"][-1].content)["控件"]
        title = self.steps.pop(0)
        [key] = [x["target_ref"] for x in controls if x["name"].startswith(title)]
        self.choices = [dict(kind="invoke", target_ref=key)]
        async for item in super().stream(cfg, **kwargs):
            yield item


async def allow(wire, run, *labels):
    for name in labels:
        pending = await done(wire, run)
        decision = pending["decision"]
        assert decision and decision["kind"] == "input" and name in decision["target"], pending
        assert (await wire.command(pending, "approve", decision_id=decision["id"])).is_success
    return await done(wire, run)


async def correct(wire, previous, goal):
    paused = (await wire.command(previous, "pause")).json()
    response = await post(wire, paused, change(paused, goal=goal))
    revised = response.json()
    assert response.is_success and revised["state"] == "paused"
    assert revised["previous_action"]["goal_rev"] == 1
    assert revised["goal_rev"] == 2 and not revised["decision"]
    assert (
        await wire.command(previous, "approve", decision_id=previous["decision"]["id"])
    ).status_code == 409
    assert (await wire.command(revised, "resume")).is_success
    return revised


async def accept(wire, review, directory, mark):
    assert review["decision"]["kind"] == "review" and review["artifact"]["review"] == "waiting"
    assert "导出可能属于原目标" not in review["decision"]["detail"]
    verify(directory, mark=mark)
    with pytest.raises(ValueError):
        verify(directory, mark="east")
    assert (await wire.command(review, "approve", decision_id=review["decision"]["id"])).is_success
    result = await done(wire, review)
    assert result["outcome"] == "achieved" and result["artifact"]["review"] == "accepted"
    return result


async def keep_first_mark(env, directory, router):
    surface = Browser(directory, "reverse", original=(FIXTURES / "ferry.html").resolve())
    try:
        async with linked(env, surface, directory, router, frames=True) as (wire, _):
            await wire.grant(mode="operate", confirm_input=True)
            run = await wire.start(goal=EAST, check="artifact", value=None)
            previous = await allow(wire, run, EAST_BUTTON)
            assert previous["decision"]["target"].endswith("另存副本")
            revised = await correct(wire, previous, BOTH)
            assert revised["previous_action"]["effect"] == "observed" and len(surface.actions) == 1
            review = await allow(wire, revised, WEST_BUTTON, *SAVE)
            result = await accept(wire, review, directory, "both")
            assert result["seq"] == 4 and result["goal_rev"] == 2 and len(surface.actions) == 4
    finally:
        await asyncio.to_thread(surface.close)
    verify(directory, mark="both")


async def separate_export(env, root, first_router, second_router):
    old, fresh = root / "prior", root / "fresh"
    old.mkdir()
    fresh.mkdir()
    project = root / "archive"
    source = (FIXTURES / "ferry.html").resolve()
    before = source.read_bytes()
    surface = Browser(old, "reverse", original=source)
    try:
        surface.scope.project = surface.output.track(project)
        async with linked(env, surface, root, first_router, frames=True) as (wire, _):
            pairing = wire.token
            await wire.grant(mode="operate", confirm_input=True)
            run = await wire.start(goal=EAST, check="artifact", value=None)
            original = await allow(wire, run, EAST_BUTTON, *SAVE)
            verify(old)
            existing = (old / "ferry-copy.json").read_bytes()
            revised = await correct(wire, original, WEST)
            review = await done(wire, revised)
            assert review["decision"]["kind"] == "review" and review["goal_rev"] == 2
            assert review["decision"]["id"] != original["decision"]["id"]
            assert "导出可能属于原目标" in review["decision"]["detail"]
            assert review["previous_action"]["seq"] == 3 and not review["outcome"]
            assert (
                await wire.command(review, "reject", decision_id=review["decision"]["id"])
            ).is_success
            assert len(surface.actions) == 3 and (await done(wire, run))["outcome"] == "incomplete"
    finally:
        await asyncio.to_thread(surface.close)
    surface = Browser(fresh, "seed=5", original=source)
    try:
        surface.scope.scope_ref = "independent"
        surface.scope.project = surface.output.track(project, 1)
        async with linked(
            env, surface, root, second_router, frames=True, existing_token=pairing
        ) as (wire, _):
            assert (await wire.status())["grants"][0]["available"] is False
            await wire.grant(key="new", mode="operate", confirm_input=True)
            new = await wire.start(goal=WEST, grant_id="new", check="artifact", value=None)
            review = await allow(wire, new, WEST_BUTTON, *SAVE)
            result = await accept(wire, review, fresh, "west")
            assert result["artifact"]["saved"]["base"] == 1
            assert result["artifact"]["saved"]["number"] == 2
            assert result["id"] != run["id"] and result["seq"] == 3 and len(surface.actions) == 3
            assert (await wire.detail(run))["outcome"] == "incomplete"
    finally:
        await asyncio.to_thread(surface.close)
    verify(old)
    verify(fresh, mark="west")
    assert (old / "ferry-copy.json").read_bytes() == existing and source.read_bytes() == before


async def test_keep_east_and_mark_west_once_after_correction(logged_in, tmp_path):
    router = Press(EAST_BUTTON, "另存副本", WEST_BUTTON, *SAVE)
    await keep_first_mark(logged_in, tmp_path, router)
    first = json.loads(router.requests[0]["messages"][-1].content)
    revised = router.requests[2]["messages"]
    latest = json.loads(revised[-1].content)
    assert len(revised) == 2 and EAST not in str(revised)
    assert latest["目标"] == BOTH and latest["本步核对"] != first["本步核对"]
    assert any(name.startswith("西岸 · 渡口") for name in latest["可操作对象"].values())
    assert "可操作对象" not in json.loads(router.requests[3]["messages"][-1].content)


async def test_fresh_west_export_does_not_credit_or_replace_old_east_file(logged_in, tmp_path):
    await separate_export(logged_in, tmp_path, Press(EAST_BUTTON, *SAVE), Press(WEST_BUTTON, *SAVE))
