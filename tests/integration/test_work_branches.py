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
