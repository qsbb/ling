"""A private direction can change without silently changing a commission."""

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.domains.goals.service import GoalsService
from ling.infra.db import session_scope
from ling.infra.models import CommitmentRow, IntentRow, User, WorkRow, utcnow
from ling.kernel.independent_activity import consider
from tests.integration.test_solitude import _start
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_conditions import tick
from tests.integration.test_work_focus import activate

HEADERS = {"Origin": "http://testserver"}
TITLE = "夜行电车的水彩"
NOTE = "雨停后再看淡下来的倒影"
NEW = "我更想保留水面的蓝"


async def goals(e):
    response = await e.client.get("/v1/goals")
    assert response.status_code == 200
    return response.json()["goals"]


async def add(e, *, key="same", title=TITLE, code=200):
    response = await e.client.post(
        "/v1/goals",
        headers={**HEADERS, "Idempotency-Key": key},
        json=dict(title=title, note=NOTE, horizon="long"),
    )
    assert response.status_code == code, response.text
    return response.json()


async def change(e, item, code=200, **fields):
    response = await e.client.patch(
        "/v1/goals/" + item["goal_id"],
        headers=HEADERS,
        json={"expected": item["revision"], **fields},
    )
    assert response.status_code == code, response.text
    return response.json()


async def test_owner_controls_do_not_overwrite_another_decision(logged_in):
    e = logged_in
    a, b = await asyncio.gather(add(e), add(e))
    assert a["goal_id"] == b["goal_id"]
    await add(e, title="换一份原文", code=409)
    (original,) = await goals(e)
    assert original["title"] == TITLE and original["note"] == NOTE
    assert original["revision"] and original["horizon"] == "long"
    unchanged = await change(e, original, note=NOTE)
    assert unchanged == original
    first, second = await asyncio.gather(
        *(
            e.client.patch(
                "/v1/goals/" + original["goal_id"],
                headers=HEADERS,
                json=dict(expected=original["revision"], note=note),
            )
            for note in (NEW, "翻看旧图")
        )
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    (updated,) = await goals(e)
    assert updated["note"] in {NEW, "翻看旧图"} and updated["revision"] != original["revision"]
    await change(e, original, 409, title="过期页面")
    assert (await goals(e)) == [updated]
    retired = await change(e, updated, state="dropped")
    assert retired["state"] == "dropped"
    await post(e, {"objective": "另一个项目", "goal_id": retired["goal_id"]}, code=409)
    resumed = await change(e, retired, state="active", title="水面", note="")
    assert resumed["state"] == "active" and resumed["title"] == "水面" and not resumed["note"]
    assert (
        await get(
            e, (await post(e, {"objective": "另一个项目", "goal_id": retired["goal_id"]}))["id"]
        )
    )["state"] == "ready"


@pytest.mark.parametrize("role", ["member", "admin"])
async def test_private_directions_only_reach_the_owner(logged_in, role):
    e = logged_in
    current = await add(e)
    path = "/v1/goals/" + current["goal_id"]
    before = await e.client.get("/v1/dashboard")
    assert TITLE in before.text
    async with session_scope() as db:
        owner = await db.scalar(select(User).where(User.subject_id == e.subject_id))
        owner.role = role
    denied = await e.client.get("/v1/goals")
    assert denied.status_code == 403 and TITLE not in denied.text and NOTE not in denied.text
    assert TITLE not in (await e.client.get("/v1/dashboard")).text
    await add(e, key="other", code=403)
    response = await e.client.patch(
        path, headers=HEADERS, json={"expected": "invalid", "state": "dropped"}
    )
    assert response.status_code == 403
    async with session_scope() as db:
        (only,) = await GoalsService(db, actor_id=e.settings.actor_id).list_goals()
        assert only.state == "active" and only.note == NOTE


async def test_owner_must_name_a_current_goal_and_write_intentionally(logged_in):
    e = logged_in
    await add(e)
    (g,) = await goals(e)
    foreign_headers = {"Origin": "https://other.example"}
    for method, path, data in [
        ("POST", "/v1/goals", {"title": "另一份"}),
        ("PATCH", "/v1/goals/" + g["goal_id"], {"expected": g["revision"], "note": "更改"}),
    ]:
        response = await e.client.request(method, path, json=data, headers=foreign_headers)
        assert response.status_code == 403
    await change(e, g, 422, title="  ")
    await change(e, g, 422, window_id="ignored", state="done")
    await change(e, g, 422, state="sent")
    async with session_scope() as db:
        other = await GoalsService(db, actor_id="other").create_goal(
            title="不要混入", horizon="long"
        )
    await change(e, {**g, "goal_id": other.goal_id}, 404, title="换掉")
    assert await goals(e) == [g]


@pytest.mark.parametrize("source", ["owner", "self", "held", "unchanged", "other"])
async def test_real_direction_change_wakes_only_linked_work(logged_in, source):
    e = logged_in
    await add(e)
    (item,) = await goals(e)
    wid = (await post(e, dict(objective="画一幅素描", goal_id=item["goal_id"])))["id"]
    now = utcnow()
    initial = await tick(e, now, dict(action="wait", condition="goal_changed"))
    assert NOTE in str(initial["方向"])
    if source == "held":
        await command(e, wid, "pause")
    if source == "self":
        slot = now + timedelta(minutes=2)
        m = Model(dict(action="direction", goal_id=item["goal_id"], note=NEW))
        await consider(e.settings, m, now=slot, **await _start(e, slot))
        assert NOTE in str(m.inputs[0]["长期方向"])
    elif source == "other":
        await add(e, key="another", title="另一件事")
    else:
        await change(e, item, note=NOTE if source == "unchanged" else NEW)
    later = now + timedelta(minutes=3)
    if source in ("unchanged", "other", "held"):
        await tick(e, later)
        before = await get(e, wid)
        assert before["spent"] == 1
        if source != "held":
            assert before["state"] == "goal_changed"
            return
        assert before["state"] == "paused"
        await command(e, wid, "resume")
    result = await tick(e, later, dict(action="write", text="蓝色的水面"))
    assert result["上一步观察"] == {"goal_changed": True}
    assert result["方向"]["note"] == NEW and NOTE not in str(result)
    assert (await get(e, wid))["spent"] == 2


@pytest.mark.parametrize(
    "action",
    [
        "new",
        "drop",
        "revise",
        "rest",
        "stale",
        "persona",
        "missing",
        "off",
        "invalid",
        "both",
        "structure",
        "blank",
        "extra",
        "long",
    ],
)
async def test_a_direction_can_stand_alone_without_starting_or_sending_anything(logged_in, action):
    e = logged_in
    if action == "off":
        await configure(e, enabled=False)
    now = utcnow()
    if action != "new":
        await add(e)
        (item,) = await goals(e)
    else:
        item = None
    signal = await _start(e, now)

    async def choose():
        if action == "stale":
            await change(e, item, note="我改主意了")
        if action == "persona":
            await activate(e, "换一个人设")
        if action == "rest":
            return dict(action="rest")
        if action == "new":
            return dict(action="direction", title=TITLE, note=NOTE)
        if action == "drop":
            return dict(action="direction", goal_id=item["goal_id"], state="dropped")
        bad_work = {
            "both": {"direction": "新方向", "goal_id": item["goal_id"]},
            "structure": {"direction": [TITLE]},
            "blank": {"direction": "   "},
            "extra": {"goal_id": item["goal_id"], "delivery": "deliver"},
            "long": {"direction": "路" * 201},
        }
        if action in bad_work:
            return dict(action="work", goal="路过车站", **bad_work[action])
        if action == "invalid":
            return dict(
                action="direction", goal_id=item["goal_id"], state="done", delivery="deliver"
            )
        return dict(
            action="direction",
            goal_id="missing" if action == "missing" else item["goal_id"],
            note=NEW,
        )

    route = Model(choose)
    await consider(e.settings, route, now=now, **signal)
    (current,) = await goals(e)
    if action == "off":
        assert "长期方向" not in route.inputs[0]
    elif item:
        assert NOTE in str(route.inputs[0]["长期方向"])
    assert current["title"] == TITLE and current["horizon"] == "long"
    assert current["state"] == ("dropped" if action == "drop" else "active")
    assert current["note"] == {"revise": NEW, "stale": "我改主意了"}.get(action, NOTE)
    if action in ("new", "drop", "revise", "rest"):
        replay = Model(dict(action="work", goal="重放不应建项"))
        await consider(e.settings, replay, now=now, **signal)
        assert not replay.inputs
    async with session_scope() as db:
        for kind in (IntentRow, WorkRow, CommitmentRow):
            assert await db.scalar(select(kind)) is None
    if action == "new":
        later = now + timedelta(days=1)
        model = Model(dict(action="work", goal="雨中电车", goal_id=current["goal_id"]))
        await consider(e.settings, model, now=later, **await _start(e, later))
        assert current["goal_id"] in str(model.inputs)
        action_view = await tick(e, later, dict(action="write", text="淋湿的车站"))
        assert action_view["方向"]["note"] == NOTE and not action_view["可用助手"]


async def test_changing_a_direction_while_deciding_cannot_rescind_the_obligation(logged_in):
    e = logged_in
    await add(e)
    (item,) = await goals(e)
    win = (await e.client.post("/v1/sessions", json={"title": "本人私聊"})).json()["session_id"]
    wid = (
        await post(
            e,
            dict(
                objective="答应写的诗", delivery="deliver", window_id=win, goal_id=item["goal_id"]
            ),
        )
    )["id"]

    async def late():
        await change(e, item, state="dropped", note="暂时不画了")
        return dict(action="write", text="不合时宜的旧结论")

    m = Model(late)
    assert await advance(e.settings, m)
    assert NOTE in str(m.inputs[0]["方向"])
    status = await get(e, wid)
    assert not status["latest"] and status["state"] == "ready"
    assert status["delivery"]["mode"] == "deliver"
    turn = await tick(e, utcnow(), dict(action="stop", note="另约完成时间"))
    assert turn["方向"]["state"] == "dropped" and turn["方向"]["note"] == "暂时不画了"
    assert (await get(e, wid))["state"] == "negotiation"


async def test_only_an_explicitly_selected_current_direction_can_be_attached(logged_in):
    e = logged_in
    old = await add(e)
    updated = await change(e, old, note=NEW)
    objective = {"objective": "写一篇游记"}
    selected = dict(**objective, goal_id=old["goal_id"], goal_revision=old["revision"])
    await post(e, {**objective, "goal_revision": updated["revision"]}, code=422)
    await post(e, selected, code=409)
    request = {**selected, "goal_revision": updated["revision"]}
    wid = (await post(e, request))["id"]
    first = (await get(e, wid))["direction"]
    assert first["note"] == NEW and first["revision"] == updated["revision"]
    final = await change(e, updated, state="done", note="我已经去过那里")
    # A lost response to a successful command is still recoverable.
    assert (await post(e, request))["id"] == wid
    visible = (await get(e, wid))["direction"]
    assert visible["note"] == final["note"] and visible["state"] == "done"
    await post(e, selected, code=409)
    await post(e, request, key="later", code=409)
    assert len((await e.client.get("/v1/work")).json()) == 1


@pytest.mark.parametrize("wait", ["legacy", "old_pause", "current"])
async def test_direction_watch_survives_upgrade_or_reverting_a_change(logged_in, wait):
    from ling.domains.work.service import digest

    e = logged_in
    item = await add(e)
    wid = (await post(e, dict(objective="写随笔", goal_id=item["goal_id"])))["id"]
    start = utcnow()
    before = await tick(e, start, dict(action="wait", condition="goal_changed"))
    if wait != "current":
        # Reproduce stored metadata from versions without goal.updated_at in the hash.
        stamp = digest({k: v for k, v in before["方向"].items() if k != "revision"})
        async with session_scope() as db:
            row = await db.get_one(WorkRow, wid)
            prior = {"condition": "goal_changed", "stamp": stamp} if wait == "legacy" else None
            row.progress = {**row.progress, "watch": prior, "goal_stamp": stamp}
        if wait == "old_pause":
            await command(e, wid, "pause")
            await command(e, wid, "resume")
    await tick(e, start + timedelta(minutes=3))
    assert (await get(e, wid))["state"] == "goal_changed"
    updated = await change(e, item, note=NEW)
    if wait == "current":
        updated = await change(e, updated, note=NOTE)
    after = await tick(e, start + timedelta(minutes=6), dict(action="write", text="车窗外的雨"))
    assert after["方向"]["revision"] == updated["revision"]
    assert after["方向"]["note"] == updated["note"]
    assert after["上一步观察"] == {"goal_changed": True}


@pytest.mark.parametrize("source", ["empty", "direction", "work"])
async def test_personal_direction_is_not_copied_to_a_fallback_provider(
    logged_in, monkeypatch, source
):
    from ling.kernel.independent_activity import _decision
    from tests.integration.test_chain_fallback_boundaries import _router, _routes
    from tests.integration.test_work_life_choice import create_self

    e = logged_in
    start = utcnow()
    if source == "work":
        await create_self(e, start - timedelta(days=1), TITLE)
    if source == "direction":
        await add(e)
    signal = await _start(e, start)
    _routes(monkeypatch, "life.action")
    requests = []
    await consider(e.settings, _router(requests, {"action": "rest"}), now=start, **signal)
    assert [r.model_id for r in requests] == ["first"]
    assert (TITLE in requests[0].messages[-1].content) == (source != "empty")

    # Isolate the direction and work guards from the private body in every live decision.
    context = json.loads(requests[0].messages[-1].content)
    assert context.pop("自己的模拟身体")["mode"] == "awake"
    requests = []
    await _decision(
        e.settings, _router(requests, {"action": "rest"}), "选择下一步", context,
        profile="life.action",
    )
    assert [r.model_id for r in requests] == (
        ["first", "second"] if source == "empty" else ["first"]
    )
    assert (TITLE in requests[0].messages[-1].content) == (source != "empty")


async def test_one_slot_only_leaves_one_thought_with_two_workers(logged_in):
    e = logged_in
    start = utcnow()
    offer = await _start(e, start)
    together = asyncio.Barrier(2)

    async def choose():
        async with asyncio.timeout(10):
            await together.wait()
        return dict(action="direction", title=TITLE, note=NOTE)

    models = [Model(choose), Model(choose)]
    await asyncio.gather(*(consider(e.settings, m, now=start, **offer) for m in models))
    assert all(m.inputs for m in models)
    (only,) = await goals(e)
    assert only["title"] == TITLE
    assert (await e.client.get("/v1/work")).json() == []
