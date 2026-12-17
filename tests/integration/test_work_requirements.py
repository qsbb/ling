"""Operational proof is attached to the exact submitted bytes, never to a prior draft."""

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import WorkEvent, WorkRow
from ling.kernel.work import delivery
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import command, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_terms import messages


async def new(e, **fields):
    win = (await e.client.post("/v1/sessions", json={"title": "委托"})).json()["session_id"]
    item = await post(
        e,
        dict(
            objective="写站台的故事",
            requirements=fields.pop("requirements", "题材自选"),
            window_id=win,
            delivery="deliver",
            **fields,
        ),
    )
    return item["id"], win


@pytest.mark.parametrize("purpose", ["quote", "inspect", "absent", "nonbinding", "search"])
async def test_negative_observations_and_unaddressed_checks(logged_in, purpose):
    e = logged_in
    wid, win = await new(e, requirements="必须出现石桥站" if purpose == "quote" else "题材自选")
    await decide(e, "write", text="空山")
    ref = (await get(e, wid))["latest"]
    if purpose == "search":
        await decide(e, "search", text="没有资料的查询")
    else:
        kwargs = {} if purpose in {"quote", "nonbinding"} else {"check_for": purpose}
        await decide(
            e, "check", text="石桥站" if purpose == "quote" else "调试词", ref=ref, **kwargs
        )
    extra = (
        {"explanation": "调试词只用于查看旧注释，正文无需保留"} if purpose == "nonbinding" else {}
    )
    view = await decide(e, "submit", ref=ref, note="已核对", **extra)
    if purpose != "search":
        assert view["上一步观察"]["match"] is False
    if purpose == "quote":
        assert not await delivery.dispatch(e.settings)
        assert not await messages(win)
        next_view = await decide(e, "write", text="石桥站的风")
        assert "石桥站" in str(next_view["待说明的核对差异"])
        newref = (await get(e, wid))["latest"]
        assert newref != ref
        await decide(e, "submit", ref=newref, note="已经改正")
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == (["石桥站的风"] if purpose == "quote" else ["空山"])


@pytest.mark.parametrize("wrong", ["删掉引文", "石桥站的内部注释"])
async def test_explicit_constraints_are_rechecked_and_cannot_be_waived_by_model(logged_in, wrong):
    e = logged_in
    checks = [dict(text="石桥站", present=True), dict(text="内部注释", present=False)]
    wid, win = await new(e, checks=checks)
    await decide(e, "write", text="石桥站的风")
    old = (await get(e, wid))["latest"]
    await decide(e, "check", ref=old, text="石桥站")
    await decide(e, "write", text=wrong)
    latest = (await get(e, wid))["latest"]
    view = await decide(e, "submit", ref=latest, note="旧版已检查", explanation="试图免除")
    assert [i["passed"] for i in view["逐字验收"]] == (["石桥站" in wrong, "内部注释" not in wrong])
    assert not await delivery.dispatch(e.settings)
    assert not await messages(win)
    changed = await command(e, wid, "revise", text="只保留标题")
    assert (await get(e, wid))["checks"] == checks
    await command(e, wid, "revise", text="新标题", checks=[dict(text="东山站")])
    assert changed["revision"] < (await get(e, wid))["revision"]
    await decide(e, "write", text="东山站")
    final = (await get(e, wid))["latest"]
    await decide(e, "submit", ref=final, note="检查标题")
    assert (await get(e, wid))["delivery"]["state"] == "permission"
    assert not await delivery.dispatch(e.settings)
    assert not await messages(win)
    await command(e, wid, "allow_delivery", text="deliver")
    assert await delivery.dispatch(e.settings)
    assert await messages(win) == ["东山站"]
    async with session_scope() as db:
        ev = (
            await db.scalars(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "verified")
            )
        ).one()
        assert ev.data["ref"] == final
        assert ev.data["checks"] == [{"text": "东山站", "present": True, "passed": True}]


async def test_contradictory_conditions_are_rejected_before_registration(logged_in):
    await post(
        logged_in,
        dict(objective="文稿", checks=[dict(text="甲乙"), dict(text="甲", present=False)]),
        code=422,
    )


@pytest.mark.parametrize("invented", [False, True])
async def test_private_tool_uses_only_requested_quotes(logged_in, endpoint, invented):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    endpoint.tool_name = "work_manage"
    endpoint.arguments = {
        "action": "start",
        "checks": [{"text": "虚构内容" if invented else "青石巷", "present": True}],
    }
    await wiring._web_turn(e, text="请写篇短文，必须逐字包含青石巷。")
    async with session_scope() as db:
        rows = list(await db.scalars(select(WorkRow)))
    if invented:
        assert not rows
        return
    assert len(rows) == 1
    assert (await get(e, rows[0].id))["checks"] == endpoint.arguments["checks"]
    view = await decide(e, "write", text="青石巷")
    assert view["逐字验收"] == endpoint.arguments["checks"]
