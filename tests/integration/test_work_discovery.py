"""A distant MCP grant can be selected without losing Work's approval and evidence checks."""

import asyncio
import json

import pytest

from ling.infra.db import session_scope
from ling.infra.models import WorkAttempt, WorkRow
from ling.kernel.tool_discovery import DISCOVER
from ling.kernel.work import calls
from tests.integration.test_tool_activity import _window
from tests.integration.test_tool_discovery import station_catalog
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_http import peer as peer  # noqa: F401
from tests.integration.test_work_tools import invoke


async def remote(e, peer):
    window = await _window(e)
    await configure(e, background_tools=["mcp"])
    store, server, name = station_catalog(e, peer, confirm=False)
    wid = (await post(e, dict(objective="核对结果", material="海棠路站", window_id=window)))["id"]
    model = Model(invoke(DISCOVER, query="站牌资料"))
    assert await advance(e.settings, model)
    original = model.inputs[0]["可用工具"]
    assert DISCOVER in {item["id"] for item in original}
    assert name not in str(original)
    work = await get(e, wid)
    assert work["state"] == "ready" and not [a for a in work["attempts"] if a["runner"] == "tool"]
    assert not peer.methods
    return wid, name, store, server


async def test_browse_example_is_a_real_local_invocation_and_retires_after_lookup(logged_in, peer):
    e = logged_in
    window = await _window(e)
    await configure(e, background_tools=["mcp"])
    _, _, name = station_catalog(e, peer)
    wid = (await post(e, dict(objective="先看看能用什么", material="海棠路站", window_id=window)))[
        "id"
    ]
    model = Model()
    example = ""

    async def browse():
        nonlocal example
        assert name not in str(model.inputs[-1]["可用工具"])
        prompt = model.rules[-1]
        start = prompt.index('{"action":"invoke"')
        choice, length = json.JSONDecoder().raw_decode(prompt[start:])
        example = prompt[start : start + length]
        assert choice == invoke(DISCOVER)
        return choice

    model.script.extend([browse, invoke(name, keyword="海棠路站")])
    assert await advance(e.settings, model)
    assert not peer.methods and not any(
        a["runner"] == "tool" for a in (await get(e, wid))["attempts"]
    )
    assert await advance(e.settings, model)
    tools = {t["id"]: t for t in model.inputs[-1]["可用工具"]}
    assert name in tools and name in tools[DISCOVER]["last"]["matches"]
    assert tools[DISCOVER]["last"]["executed"] is False
    assert example not in model.rules[-1]
    pending = [a for a in (await get(e, wid))["attempts"] if a["runner"] == "tool"]
    assert len(pending) == 1 and pending[0]["state"] == "approval"
    assert not peer.methods


async def test_cold_mcp_discovery_uses_only_local_catalog_until_approved(logged_in, peer):
    e = logged_in
    wid, name, store, _ = await remote(e, peer)
    model = Model(invoke(name, keyword="海棠路站"))
    assert await advance(e.settings, model)
    menu = model.inputs[0]["可用工具"]
    assert next(t for t in menu if t["id"] == name)["approval"]
    assert "invoke 提交审批" in model.rules[0] and "ask" in model.rules[0]
    assert next(t for t in menu if t["id"] == DISCOVER)["last"]["matches"] == [name]
    assert len(json.dumps(menu, ensure_ascii=False)) < 16_000 and not peer.methods
    attempts = (await get(e, wid))["attempts"]
    call = next(a for a in attempts if a["runner"] == "tool")
    assert call["state"] == "approval" and call["tool_proposal"]["args"] == {"keyword": "海棠路站"}
    # Another install invalidates the remembered page but not the reviewed call itself.
    store.register_server(
        name="另一用途",
        endpoint=peer.url + "/second",
        tools=[dict(name="trains", description="查询班次", enabled=True, input_schema=peer.schema)],
    )
    await command(e, wid, "approve_tool", target=call["id"])
    await asyncio.gather(calls.dispatch(e.settings), calls.dispatch(e.settings))
    assert peer.accepted == [{"name": "station", "arguments": {"keyword": "海棠路站"}}]
    view = await decide(e, "write", text="根据核对结果起草")
    assert not any(t.get("last") for t in view["可用工具"] if t["id"] == DISCOVER)
    receipt = view["上一步观察"]
    assert receipt["outcome"] == "succeeded" and receipt["data"].startswith("资料回执")
    assert receipt["tool"] == name and receipt["untrusted"]
    assert name not in {item["id"] for item in view["可用工具"]}


async def test_a_new_search_can_reopen_a_reader_with_a_different_argument(logged_in, peer):
    e = logged_in
    wid, name, _, _ = await remote(e, peer)
    await decide(e, "invoke", tool=name, args={"keyword": "海棠路站"})
    first = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "tool")
    await command(e, wid, "approve_tool", target=first["id"])
    assert await calls.dispatch(e.settings)
    old = await decide(e, "invoke", tool=DISCOVER, args={"query": name})
    assert name not in {item["id"] for item in old["可用工具"]}
    current = await decide(e, "invoke", tool=name, args={"keyword": "海棠路"})
    assert name in {item["id"] for item in current["可用工具"]}
    assert current["上一步观察"] == old["上一步观察"]
    pending = next(a for a in (await get(e, wid))["attempts"] if a["state"] == "approval")
    assert pending["tool_proposal"]["args"] == {"keyword": "海棠路"}
    assert len(peer.accepted) == 1


async def test_reopening_one_receipt_keeps_the_other_receipts_and_does_not_resubmit(
    logged_in, peer
):
    e = logged_in
    wid, name, _, _ = await remote(e, peer)
    await decide(e, "invoke", tool=name, args={"keyword": "海棠路站"})
    call = next(a for a in (await get(e, wid))["attempts"] if a["runner"] == "tool")
    remote_id = call["id"]
    await command(e, wid, "approve_tool", target=remote_id)
    assert await calls.dispatch(e.settings)
    first = await decide(e, "read_tool", target=remote_id)
    assert not {"check", "read", "submit"}.intersection(first["动作"])
    assert first["可重读回执"] == [remote_id]
    shown = await decide(e, "write", text="据回执起草")
    assert shown["刚重读的回执"] == remote_id
    assert "read_tool" not in shown["动作"] and shown["上一步观察"] == first["上一步观察"]
    written = await decide(e, "invoke", tool="clock.now", args={})
    assert {"check", "read", "submit"}.issubset(written["动作"])
    assert written["可重读回执"] == [remote_id]
    assert await advance(e.settings, Model())
    both = await decide(e, "read_tool", target=remote_id)
    clock_id = both["上一步观察"]["call"]
    assert set(both["可重读回执"]) == {clock_id, remote_id}
    other = await decide(e, "read_tool", target=clock_id)
    assert other["可重读回执"] == [clock_id] and other["刚重读的回执"] == remote_id
    assert len(peer.accepted) == 1


async def test_reopened_receipt_binds_the_query_and_keeps_only_local_result_counts(logged_in, peer):
    e = logged_in
    wid, name, store, server = await remote(e, peer)
    args = {"keyword": "海棠路站"}
    await decide(e, "invoke", tool=name, args=args)
    call = next(a["id"] for a in (await get(e, wid))["attempts"] if a["runner"] == "tool")
    await command(e, wid, "approve_tool", target=call)
    assert await calls.dispatch(e.settings)
    first = await decide(e, "search", text="未收录的关键词")
    empty = await decide(e, "read_tool", target=call)
    assert empty["上一步观察"]["items"] == []
    async with session_scope() as db:
        work = await db.get_one(WorkRow, wid)
        receipt = await calls.observation(db, work, e.settings)
        assert receipt == first["上一步观察"] and receipt["args"] == args
        attempt = await db.get_one(WorkAttempt, call)
        assert "args" not in attempt.receipt

    async def revoke_then_write():
        store.update_server(server.id, enabled=False)
        return {"action": "write", "text": "仅据已撤销的资料起草"}

    model = Model(revoke_then_write)
    assert await advance(e.settings, model)
    shown = model.inputs[0]
    assert shown["上一步观察"] == receipt
    assert "未收录的关键词" not in str(shown["最近活动"])
    assert [row["匹配数"] for row in shown["最近活动"] if "匹配数" in row] == [0]
    assert len(peer.accepted) == 1
    assert not (await get(e, wid))["latest"]
    async with session_scope() as db:
        work = await db.get_one(WorkRow, wid)
        assert await calls.observation(db, work, e.settings) == {"outcome": "unavailable"}
        assert not any(r["readable"] for r in await calls.history(db, work, e.settings))


async def test_work_repeated_search_is_not_new_progress(logged_in, peer):
    e = logged_in
    wid, name, _, _ = await remote(e, peer)
    for query in ("站牌资料", name):
        view = await decide(e, "invoke", tool=DISCOVER, args={"query": query})
        assert name in [item["id"] for item in view["可用工具"]]
    work = await get(e, wid)
    assert work["state"] == "review" and not peer.methods
    assert not any(a["runner"] == "tool" for a in work["attempts"])


async def test_work_navigation_keeps_the_last_receipt_and_can_continue_after_a_cold_step(
    logged_in, peer
):
    e = logged_in
    wid, _, _, _ = await remote(e, peer)
    await decide(e, "invoke", tool="clock.now", args={})
    assert await advance(e.settings, Model())
    first = await decide(e, "invoke", tool=DISCOVER, args={"query": "展览门票"})
    previous = first["上一步观察"]
    assert previous["outcome"] == "succeeded" and previous["tool"] == "clock.now"
    model = Model()

    async def more():
        tools = model.inputs[-1]["可用工具"]
        last = next(t["last"] for t in tools if t["id"] == DISCOVER)
        assert last["matches"] and not last["executed"]
        return invoke(DISCOVER, cursor=last["next_cursor"])

    model.script.append(more)
    assert await advance(e.settings, model)
    second = await decide(e, "write", text="记录时间")
    assert second["上一步观察"] == previous == model.inputs[0]["上一步观察"]
    pages = [
        set(next(t["last"]["matches"] for t in v["可用工具"] if t["id"] == DISCOVER))
        for v in (model.inputs[0], second)
    ]
    assert all(pages) and pages[0].isdisjoint(pages[1])
    assert not peer.methods
    assert len([a for a in (await get(e, wid))["attempts"] if a["runner"] == "tool"]) == 1


@pytest.mark.parametrize("change", ["revoke", "unprovided", "while_selecting"])
async def test_search_is_not_approval_or_a_new_argument_source(logged_in, peer, change):
    e = logged_in
    wid, name, store, server = await remote(e, peer)
    if change == "revoke":
        store.update_server(server.id, enabled=False)

    async def choose():
        if change == "while_selecting":
            store.update_server(server.id, enabled=False)
        return invoke(name, keyword="站牌资料" if change == "unprovided" else "海棠路站")

    model = Model(choose)
    assert await advance(e.settings, model)
    if change == "revoke":
        assert name not in str(model.inputs[0]["可用工具"])
    work = await get(e, wid)
    assert not any(a["runner"] == "tool" for a in work["attempts"])
    assert not peer.methods
