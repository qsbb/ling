"""Replanning must change what can actually be read, delegated and delivered."""

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import Message
from ling.kernel.work import delivery
from tests.integration.test_work import Model, advance, configure, get, post


async def decide(e, action, **kwargs):
    m = Model(dict(action=action, **kwargs))
    assert await advance(e.settings, m)
    return m.inputs[0]


@pytest.mark.parametrize("remove", [False, True])
async def test_replan_selects_only_valid_drafts(logged_in, remove):
    e = logged_in
    win = (await e.client.post("/v1/sessions", json={"title": "交稿"})).json()["session_id"]
    wid = (await post(e, dict(objective="交当前计划中的终稿", window_id=win, delivery="deliver")))[
        "id"
    ]
    nodes = [dict(name="text", task="文字"), dict(name="web", task="排版")]
    await decide(e, "plan", steps=nodes)
    await decide(e, "write", step="text", text="保留的文字")
    first = (await get(e, wid))["latest"]
    await decide(e, "write", step="web", text="网页旧版", note="网页旧版")
    last = (await get(e, wid))["latest"]
    if remove:
        await decide(e, "plan", steps=nodes[:1])
        await get(e, wid, f"/artifacts/{last}", 404)
        view = await decide(e, "submit", ref=last, note="尝试提交旧版")
        assert "网页旧版" not in str(view)
        assert set(view["已核验步骤"]) == {"text"}
        assert not await delivery.dispatch(e.settings)
        assert (await get(e, wid))["latest"] == first
    expected = "保留的文字" if remove else "网页旧版"
    view = await decide(e, "submit", ref=first if remove else last, note="已读终稿")
    assert view["已读回的最新稿"]["body"] == expected
    assert await delivery.dispatch(e.settings)
    assert not await delivery.dispatch(e.settings)
    async with session_scope() as db:
        assert list(
            await db.scalars(
                select(Message.text).where(Message.window_id == win, Message.role == "actor")
            )
        ) == [expected]


async def test_removed_dependency_cannot_reappear_in_report_or_assignment(logged_in):
    e = logged_in
    await configure(e, internal=True)
    wid = (await post(e, dict(objective="旅行册")))["id"]
    nodes = [dict(name="a", task="取材"), dict(name="b", task="编排", requires=["a"])]
    await decide(e, "plan", steps=nodes)
    await decide(e, "write", step="a", text="过期资料")
    await decide(e, "write", step="b", text="过期小册子")
    ref = (await get(e, wid))["latest"]
    await decide(e, "plan", steps=[dict(name="a", task="换素材"), nodes[1]])
    assert not (await get(e, wid))["latest"]
    await decide(e, "write", step="a", text="新资料")
    view = await decide(e, "delegate", step="b", runner="internal", text="请核对", ref=ref)
    assert set(view["已核验步骤"]) == {"a"}
    assert "过期" not in str(view)
    assert not any(x["runner"] == "internal" for x in (await get(e, wid))["attempts"])
    await decide(e, "write", step="b", text="新排版")
    await get(e, wid, f"/artifacts/{ref}", 404)
    assert (await get(e, wid))["latest"] > ref


@pytest.mark.parametrize("replace", [False, True])
async def test_an_accepted_report_is_owned_by_one_branch_instance(logged_in, replace):
    from ling.kernel.work import children
    from tests.integration.test_work import command

    e = logged_in
    await configure(e, internal=True)
    wid = (await post(e, dict(objective="旅行册")))["id"]
    keep = dict(name="text", task="主稿")
    insert = dict(name="page", task="附页", required=False)
    await decide(e, "plan", steps=[keep, insert])
    await decide(e, "write", text="正文", step="text")
    await decide(e, "delegate", runner="internal", step="page", text="写附页")
    job = next(a["id"] for a in (await get(e, wid))["attempts"] if a["runner"] == "internal")
    assert await children.advance(e.settings, Model(dict(action="return", text="最初的附页")))
    await decide(e, "review", target=job, accept=True, note="内容正确")
    view = await decide(
        e, "plan", steps=[keep] if replace else [keep, insert, dict(name="other", task="封面")]
    )
    assert "最初的附页" in str(view["委派"])
    if replace:
        await decide(e, "plan", steps=[keep, insert])
    item = await get(e, wid)
    if item["state"] == "review":
        await command(e, wid, "resume")
    next_view = await decide(e, "read", ref=item["latest"])
    assert ("最初的附页" in str(next_view)) is not replace
    assert ("最初的附页" in str(item["attempts"])) is not replace
    assert ("page" in next_view["已核验步骤"]) is not replace


async def test_upgrade_can_use_an_independent_result_after_legacy_replan(logged_in):
    from ling.domains.work.service import update_progress
    from ling.infra.models import WorkEvent, WorkRow

    e = logged_in
    wid = (await post(e, dict(objective="只保留文字")))["id"]
    keep = dict(name="a", task="文字")
    await decide(e, "plan", steps=[keep, dict(name="b", task="网页")])
    await decide(e, "write", step="a", text="可用主稿")
    good = (await get(e, wid))["latest"]
    await decide(e, "write", step="b", text="旧网页")
    bad = (await get(e, wid))["latest"]
    await decide(e, "plan", steps=[keep])
    # Legacy events did not carry a step marker. The control cursor and previous
    # activity survive, but the old summary still points into a removed branch.
    async with session_scope() as db:
        for seq in (good, bad):
            ev = await db.get(WorkEvent, (wid, seq))
            ev.data = {k: v for k, v in ev.data.items() if k != "step"}
        w = await db.get(WorkRow, wid)
        update_progress(w, latest=bad, observation={"saved": bad}, note="旧网页")
    item = await get(e, wid)
    assert item["latest"] == good and not item["note"]
    await get(e, wid, f"/artifacts/{bad}", 404)
    view = await decide(e, "submit", ref=good, note="核对主稿")
    assert view["已读回的最新稿"]["body"] == "可用主稿"
    assert "旧网页" not in str(view)
    assert (await get(e, wid))["state"] == "completed"


@pytest.mark.parametrize("accepted", [False, True])
async def test_removed_input_invalidates_even_a_legacy_assignment(logged_in, accepted):
    from ling.infra.models import WorkAttempt
    from ling.kernel.work import children

    e = logged_in
    await configure(e, internal=True)
    wid = (await post(e, dict(objective="旅行册")))["id"]
    nodes = [
        dict(name="text", task="正文"),
        dict(name="page", task="附页"),
        dict(name="audit", task="审读"),
        dict(name="index", task="索引", requires=["audit"]),
    ]
    await decide(e, "plan", steps=nodes)
    await decide(e, "write", step="text", text="正文")
    await decide(e, "write", step="page", text="旧材料")
    ref = (await get(e, wid))["latest"]
    await decide(e, "delegate", runner="internal", step="audit", text="请检查", ref=ref)
    job = next(a["id"] for a in (await get(e, wid))["attempts"] if a["runner"] == "internal")
    async with session_scope() as db:
        a = await db.get(WorkAttempt, job)
        a.package = {k: v for k, v in a.package.items() if k != "input_step"}
    if accepted:
        assert await children.advance(e.settings, Model(dict(action="return", text="旧材料齐全")))
        await decide(e, "review", target=job, accept=True, note="核对附页")
        await decide(e, "write", step="index", text="旧索引")
    await decide(e, "plan", steps=[nodes[0], *nodes[2:]])
    robot = Model(dict(action="read"))
    await children.advance(e.settings, robot)
    assert not robot.inputs
    view = await decide(e, "write", step="audit", text="重新审读")
    assert set(view["已核验步骤"]) == {"text"}
    assert "旧材料" not in str(view) and "旧索引" not in str(view)
    assert view["已读回的最新稿"]["body"] == "正文"
