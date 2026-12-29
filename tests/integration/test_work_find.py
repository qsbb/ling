"""Resolve old requests by their visible text, within this turn and this private window."""

import json

import pytest

from ling.infra.db import session_scope
from ling.infra.models import WorkRow
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_chat_terms import call, open_window, spec, turn


@pytest.mark.parametrize("query", ["渡口", "旧车", "%", "_", "另一个窗口"])
async def test_recover_an_old_request_by_query_without_leaking_titles_or_collapsing_matches(
    logged_in, endpoint, query
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    other = await open_window(e)

    async def create(title, window=win):
        return (await post(e, dict(objective=title, window_id=window), key=title.encode().hex()))[
            "id"
        ]

    first = await create("渡口故事：旧车")
    second = await create("渡口故事：新船")
    private = await create("另一个窗口的渡口秘密", other)
    for i in range(10):
        await create("要整理的笔记" + str(i))
    actions = [call(1, "find", query=query), call(2, "pause", id=first)]
    result, paused = await turn(
        e, endpoint, win, f"请找一下之前的{query}，先暂停旧车那篇", *actions
    )
    interface = spec(endpoint)
    assert "find" in interface["parameters"]["properties"]["action"]["enum"]
    assert "query" in interface["parameters"]["properties"]
    assert first not in interface["description"] and second not in interface["description"]
    response = json.loads(result["data"])
    found = {x["id"] for x in response["matches"]}
    assert found == ({"渡口": {first, second}, "旧车": {first}}.get(query, set()))
    assert "渡口秘密" not in json.dumps(endpoint.requests, ensure_ascii=False)
    assert all((x["state"] == "ready" and not x["latest"]) for x in response["matches"])
    if first in found:
        assert json.loads(paused["data"])["state"] == "paused"
    assert (await get(e, first))["state"] == ("paused" if first in found else "ready")
    assert (await get(e, second))["state"] == "ready"
    assert (await get(e, private))["state"] == "ready"


@pytest.mark.parametrize("stale", ["changed", "same", "retired"])
async def test_only_current_matches_count_towards_the_visible_page(logged_in, endpoint, stale):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    old = (await post(e, dict(objective="资料未变的车站", window_id=win)))["id"]
    for i in range(9):
        wid = (await post(e, dict(objective="其他车站" + str(i), window_id=win), key=str(i)))["id"]
        if stale != "same":
            async with session_scope() as db:
                w = await db.get(WorkRow, wid)
                if stale == "retired":
                    w.state = "completed"
                else:
                    w.progress = {"knowledge": {"no-longer-readable": "old"}}
    (result,) = await turn(e, endpoint, win, "找一找车站", call(1, "find", query="车站"))
    matches = json.loads(result["data"])
    assert bool(matches["more"]) == (stale != "changed")
    assert len(matches["matches"]) == (1 if stale == "changed" else 8)
    assert (old in spec(endpoint)["description"]) == (stale != "same")
    if stale == "changed":
        assert "其他车站" not in json.dumps(endpoint.requests, ensure_ascii=False)
        assert matches["matches"][0]["id"] == old


@pytest.mark.parametrize("cross", [True, False])
async def test_cross_device_allows_limited_status_but_not_search_or_commands(
    logged_in, endpoint, cross
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    here, there = await open_window(e), await open_window(e)
    if cross:
        consent = await e.client.put(
            "/v1/consents", json={"scope": "memory.cross_device", "granted": True}
        )
        assert consent.is_success
    assert (await e.client.put("/v1/isolation", json={"mode": "continuous"})).is_success
    key = (await post(e, dict(objective="灯塔下的空舟", window_id=there)))["id"]
    response, detail = await turn(
        e,
        endpoint,
        here,
        "查看灯塔相关事项",
        call(1, "find", query="灯塔"),
        call(2, "status", id=key),
    )
    assert (key in spec(endpoint)["description"]) == cross
    assert json.loads(response["data"]) == {"matches": [], "more": False}
    assert "空舟" not in json.dumps(endpoint.requests, ensure_ascii=False)
    if cross:
        assert set(json.loads(detail["data"])) == {"id", "version", "latest", "state", "delivery"}
    else:
        assert key not in detail["data"]
    endpoint.requests.clear()
    endpoint.script = [call(1, "pause", id=key), ({"content": "结束。"}, "stop")]
    result = await e.client.post(
        f"/v1/sessions/{here}/turns",
        json={"client_turn_id": "blocked-command", "text": "暂停旧委托"},
    )
    assert wiring._reply_text(await wiring.read_sse(result)) == "结束。"
    assert (await get(e, key))["state"] == "ready"


@pytest.mark.parametrize(
    "action, expected",
    [
        ("pause", "paused"),
        ("cancel", "cancelled"),
        ("withdraw", "ready"),
        ("status", "ready"),
        ("revise", "ready"),
    ],
)
async def test_before_reply_source_changes_allow_a_stop_without_stale_disclosure(
    logged_in, endpoint, action, expected
):
    import asyncio

    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    key = (await post(e, dict(objective="钟楼下的候车室", window_id=win)))["id"]
    started, release = asyncio.Event(), asyncio.Event()
    endpoint.tool_name = "work_manage"
    endpoint.arguments = {"action": action, "id": key}
    endpoint.pause_proposal = started, release
    task = asyncio.create_task(
        e.client.post(
            f"/v1/sessions/{win}/turns", json={"client_turn_id": "old-request", "text": "处理委托"}
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=8)
        assert key in spec(endpoint)["description"]
        async with session_scope() as db:
            w = await db.get(WorkRow, key)
            w.progress = {**w.progress, "knowledge": {"no-longer-readable": "old"}}
    finally:
        release.set()
        response = await asyncio.wait_for(task, timeout=12)
    await wiring.read_sse(response)
    results = [
        json.loads(m["content"]) for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"
    ]
    assert len(results) == 1
    data = results[0]["data"]
    assert "钟楼" not in data
    if action in {"pause", "cancel", "withdraw"}:
        assert json.loads(data) == dict(id=key, state=expected, sources_changed=True)
    else:
        assert "不可用" in data
    async with session_scope() as db:
        w = await db.get(WorkRow, key)
        assert w.state == expected and w.objective == "钟楼下的候车室"
        assert bool(w.progress.get("external_blocked")) == (action == "withdraw")


@pytest.mark.parametrize(
    "question",
    ["问清楚回来哪一班车", "问清楚" + "回程车票？" * 3000, "问清楚" + '"\n' * 3000],
    ids=["short", "long", "escaped"],
)
async def test_status_returns_an_intact_receipt_when_answer_needed(logged_in, endpoint, question):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    key = (await post(e, dict(objective="复查" + "渡" * 798, window_id=win)))["id"]
    await decide(e, "ask", text=question, note="班次" + "记录" * 399)
    assert (await get(e, key))["question"] == question.strip()
    (result,) = await turn(e, endpoint, win, "上次问我的是什么", call(1, "status", id=key))
    assert not result.get("truncated")
    data = json.loads(result["data"])
    assert data["id"] == key
    assert data["question"].startswith("问清楚")
    assert data["objective"].startswith("复查")
    assert len(data["question"]) <= len(question)
    if len(question) > 2000:
        assert "question" in data["shortened"]
    else:
        assert data["question"] == question


@pytest.mark.parametrize("position", [20, 798, 801, 3798, 3801, 799])
async def test_search_and_parameter_evidence_span_one_verified_chat_message(logged_in, endpoint, position):
    from sqlalchemy import select

    from ling.domains.work.service import Conflict
    from ling.infra.models import Message, utcnow
    from ling.kernel.work import chat, remote_tools

    await wiring._bind_model(logged_in, enabled=True, kind="local")
    win = await open_window(logged_in)
    query = "樱 花车站" if position == 799 else "樱花车站"
    body = ("按原始素材写一份游记。" + "沿着河走" * 1000)[:position - 1] + query + "是终点。"
    await turn(logged_in, endpoint, win, body, call(1, "start"))
    async with session_scope() as db:
        w = (await db.scalars(select(WorkRow).where(WorkRow.window_id == win))).one()
        item = {"id": "fixture", "kind": "mcp", "schema": {"properties": {"name": {}, "note": {}}}}
        args = {"name": query, "note": "原始素材"}
        assert await remote_tools.propose(db, w, item, args)
        entries = {}
        result = json.loads(await chat.find(db, w.actor_id, w.subject_id, win, query, entries))
        match, = result["matches"]
        assert match["id"] == w.id and query in str(match)
        w.progress = {**w.progress, "answer": "后来补充"}
        assert not remote_tools.from_request(w, {**args, "note": "后来补充"}, item["schema"])
        source = await db.get_one(Message, next(iter(w.source["messages"])))
        source.retracted_at = utcnow()
        await db.flush()
        assert not json.loads(await chat.find(db, w.actor_id, w.subject_id, win, query, {}))["matches"]
        with pytest.raises(Conflict):
            await remote_tools.propose(db, w, item, args)


async def test_qq_task_status_follows_the_selected_direction_without_commands(logged_in, endpoint):
    from ling.kernel.work.chat import WorkView, menu
    from tests.integration.test_private_continuity import ROUTES, _preview, _scope

    env = logged_in
    await wiring._bind_model(env, enabled=True, kind="local")
    _, _, here = await _scope(env)
    there = await open_window(env)
    key = (await post(env, dict(objective="灯塔下的空舟", window_id=there)))["id"]
    args = env.settings.actor_id, env.subject_id, here

    async def inspect():
        async with session_scope() as db:
            return await menu(db, *args)

    assert await inspect() == []
    assert (await env.client.put(ROUTES, json=await _preview(env, there, here))).is_success
    entries = await inspect()
    assert [row["id"] for row in entries] == [key]
    assert set(entries[0]) == {"id", "version", "latest", "state", "delivery"}
    current = WorkView(*args, entries)
    assert (await current.permitted())[:2] == ({key}, set())
    choice = await _preview(env, there, here)
    assert (await env.client.put(ROUTES, json={**choice, "enabled": False})).is_success
    assert (await current.permitted())[:2] == (set(), set())
    assert await inspect() == []
