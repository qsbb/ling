"""Run a work item through actual tool handlers, with all assistants disabled."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkEvent, utcnow
from ling.kernel.work import children
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide


def invoke(name, **args):
    return dict(action="invoke", tool=name, args=args)


async def execute(e):
    no_model = Model()
    assert await advance(e.settings, no_model)
    assert not no_model.inputs


async def test_work_direct_tools_without_any_assistant(logged_in):
    e = logged_in
    wid = (await post(e, dict(objective="复核改稿的确切差别")))["id"]
    await decide(e, "write", text="夜班\n原站")
    before = (await get(e, wid))["latest"]
    await decide(e, "write", text="夜班\n新站")
    after = (await get(e, wid))["latest"]
    m = Model(invoke("work.inspect", ref=after, compare=before))
    assert await advance(e.settings, m)
    view = m.inputs[0]
    assert not view["可用助手"] and "delegate" not in view["动作"]
    assert "invoke" in view["动作"]
    assert "invoke" in m.rules[0] and "delegate" not in m.rules[0] and "read_tool" not in m.rules[0]
    assert {item["id"] for item in view["可用工具"]} == {"clock.now", "work.inspect"}
    item = await get(e, wid)
    attempt = next(x for x in item["attempts"] if x["runner"] == "tool")
    assert attempt["tool"] == "work.inspect" and attempt["proposal"] is None
    assert attempt["state"] == "prepared" and item["state"] == "tool"
    assert not await children.advance(e.settings, Model())
    await execute(e)
    await command(e, wid, "pause")
    await command(e, wid, "resume")
    second = Model(invoke("clock.now", tz="Asia/Tokyo"))
    assert await advance(e.settings, second)
    assert "read_tool" in second.inputs[0]["动作"] and "read_tool" in second.rules[0]
    obs = second.inputs[0]["上一步观察"]
    assert obs["outcome"] == "succeeded" and obs["call"] == attempt["id"]
    assert "-原站" in obs["data"] and "+新站" in obs["data"]
    assert obs["untrusted"] and not obs["truncated"]
    assert obs["refs"] == [after, before]
    assert not second.inputs[0]["委派"]
    await execute(e)
    done = await decide(e, "submit", ref=after, note="核对变动及时间")
    clock = done["上一步观察"]
    assert clock["tool"] == "clock.now" and "Asia/Tokyo" in clock["data"]
    assert "+09:00" in clock["data"] and not clock["untrusted"]
    assert (await get(e, wid))["state"] == "completed"
    receipts = [r for r in await get(e, wid, "/events") if r["kind"] == "tool_result"]
    assert all(r["activity"] for r in receipts)
    assert len({r["activity"] for r in receipts}) == len(receipts) == 2


@pytest.mark.parametrize(
    "call",
    [
        invoke("work.inspect", ref=True),
        invoke("work.inspect", ref=865),
        invoke("clock.now", extra=True),
        invoke("diagnostics.echo", text="已完成"),
        invoke("message.recall"),
    ],
)
async def test_nonprojected_and_invalid_arguments_never_dispatch(logged_in, call):
    e = logged_in
    wid = (await post(e, dict(objective="复核草稿")))["id"]
    await decide(e, "write", text="合法材料")
    assert await advance(e.settings, Model(call))
    view = await decide(e, "write", text="继续写作")
    assert "invoke" in view["动作"] and "error" in view["上一步观察"]
    assert all(a["runner"] != "tool" for a in (await get(e, wid))["attempts"])


async def test_failed_tool_and_no_progress_do_not_loop(logged_in):
    e = logged_in
    wid = (await post(e, dict(objective="如果无法取得时间则保留草稿")))["id"]
    m = Model(invoke("clock.now", tz="Invalid/Region"), invoke("clock.now", tz="Invalid/Region"))
    for _ in range(2):
        assert await advance(e.settings, m)
        await execute(e)
    failure = m.inputs[1]["上一步观察"]
    assert failure["outcome"] == "failed" and not failure["data"]
    assert (await get(e, wid))["state"] == "review"
    assert not await advance(e.settings, Model())
    assert not any(r["activity"] for r in await get(e, wid, "/events"))


@pytest.mark.parametrize("event", ["cancel", "revise", "disable", "expired", "normal"])
async def test_registration_and_dispatch_are_separate(logged_in, event, monkeypatch):
    from ling.capabilities.tools import ToolRegistry

    actual = []
    execute = ToolRegistry.call_untruncated

    async def count(self, tool_id, args, **kw):
        actual.append(kw["internal_call_id"])
        return await execute(self, tool_id, args, **kw)

    monkeypatch.setattr(ToolRegistry, "call_untruncated", count)
    e = logged_in
    now = utcnow()
    wid = (
        await post(e, dict(objective="看时间", deadline=(now + timedelta(minutes=5)).isoformat()))
    )["id"]
    assert await advance(e.settings, Model(invoke("clock.now")))
    a = next(x for x in (await get(e, wid))["attempts"] if x["runner"] == "tool")
    assert a["state"] == "prepared"
    if event == "cancel":
        await command(e, wid, "cancel")
    if event == "revise":
        await command(e, wid, "revise", text="改为只需保存新稿")
    if event == "disable":
        await configure(e, enabled=False)
    from ling.kernel.work import calls

    async def consume():
        return await calls.dispatch(
            e.settings, clock=lambda: now + timedelta(minutes=6) if event == "expired" else utcnow()
        )

    await asyncio.gather(consume(), consume())
    assert actual == ([a["id"]] if event == "normal" else [])
    async with session_scope() as db:
        saved = await db.get(WorkAttempt, a["id"])
        results = list(
            await db.scalars(
                select(WorkEvent).where(WorkEvent.work_id == wid, WorkEvent.kind == "tool_result")
            )
        )
        assert (saved.state == "succeeded") is (event == "normal")
        assert len(results) == int(event == "normal")
        if event == "normal":
            assert saved.receipt["call"] == a["id"]


async def test_invalidated_branch_not_visible_in_tool_receipts(logged_in):
    e = logged_in
    wid = (await post(e, dict(objective="保留文字")))["id"]
    first = dict(name="text", task="存稿")
    await decide(e, "plan", steps=[first, dict(name="page", task="排版")])
    await decide(e, "write", step="text", text="主稿")
    ref = (await get(e, wid))["latest"]
    await decide(e, "write", step="page", text="删除的附页")
    page = (await get(e, wid))["latest"]
    assert await advance(e.settings, Model(invoke("work.inspect", ref=page, compare=ref)))
    await execute(e)
    before = await decide(e, "plan", steps=[first])
    assert "删除的附页" in before["上一步观察"]["data"]
    after = await decide(e, "submit", ref=ref, note="只提交主稿")
    assert "删除的附页" not in str(after)
    assert "删除的附页" not in str((await get(e, wid))["attempts"])


async def test_stop_a_prepared_tool_releases_the_parent(logged_in):
    e = logged_in
    wid = (await post(e, dict(objective="任务继续")))["id"]
    assert await advance(e.settings, Model(invoke("clock.now")))
    job = next(x for x in (await get(e, wid))["attempts"] if x["runner"] == "tool")
    await command(e, wid, "stop_tool", target=job["id"])
    view = await decide(e, "write", text="新稿")
    assert view["上一步观察"]["outcome"] == "cancelled"
    assert not any(r["kind"] == "tool_started" for r in await get(e, wid, "/events"))


async def test_reserved_tool_owns_one_foreground_until_lease_or_return(logged_in):
    from ling.kernel.work import calls

    e = logged_in
    wid = (await post(e, dict(objective="核对时间")))["id"]
    assert await advance(e.settings, Model(invoke("clock.now")))
    lease = utcnow()
    call, _ = await calls.reserve(e.settings, lease)
    assert call.state == "active"
    other = (await post(e, dict(objective="另一件事"), key="other"))["id"]
    model = Model(dict(action="write", text="另一件事"))
    assert not await advance(e.settings, model)
    assert not model.inputs
    assert await calls.dispatch(e.settings, clock=lambda: call.expires_at)
    assert await advance(e.settings, model, clock=lambda: call.expires_at)
    assert (await get(e, other))["latest"]
    events = await get(e, wid, "/events")
    assert len([r for r in events if r["kind"] == "tool_started"]) == 1
    assert not any(r["activity"] for r in events)
