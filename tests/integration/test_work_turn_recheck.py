"""Observe the actual menu and returned tool data, including later model requests."""

import json

import pytest

from ling.infra.db import session_scope
from ling.infra.models import WorkRow
from ling.kernel.work import chat
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import command, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_chat_terms import call, open_window, spec

CANARY = "黄昏四时停靠旧码头"


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("changed", ["no", "forgotten", "revised", "material"])
async def test_next_model_request_only_receives_still_available_work_facts(
    logged_in, endpoint, monkeypatch, receipt, changed
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    wid = (await post(e, dict(objective=CANARY, window_id=win)))["id"]
    incoming = chat.witnessed
    stage = 0

    # The new control request is made after the previous model call has returned,
    # while the original conversation is processing another real tool call.
    async def interrupt(db, window, turn):
        nonlocal stage
        message = await incoming(db, window, turn)
        stage += 1
        if stage == 1 + int(receipt):
            if changed == "forgotten":
                await command(e, wid, "forget")
            elif changed == "revised":
                await command(e, wid, "revise", text="按新时刻表出发")
            elif changed == "material":
                async with session_scope() as other:
                    row = await other.get(WorkRow, wid)
                    row.progress = {**row.progress, "knowledge": {"retired": "old"}}
        return message

    monkeypatch.setattr(chat, "witnessed", interrupt)
    actions = [call(1, "status", id=wid)] if receipt else []
    endpoint.script = [
        *actions,
        call(2, "find", query="查询不相关的班次"),
        ({"content": "核对完毕。"}, "stop"),
    ]
    response = await e.client.post(
        f"/v1/sessions/{win}/turns",
        json={"client_turn_id": "query", "text": "看一下原约定"},
    )
    assert response.status_code == 200
    events = await wiring.read_sse(response)
    assert CANARY in spec(endpoint)["description"]
    assert stage == 1 + int(receipt)
    if receipt:
        seen = [m for m in endpoint.requests[1]["messages"] if m["role"] == "tool"]
        assert CANARY in json.dumps(seen, ensure_ascii=False)
    remaining = endpoint.requests[1 + int(receipt) :]
    if changed == "no":
        assert wiring._reply_text(events) == "核对完毕。"
        assert len(remaining) == 1 and CANARY in json.dumps(remaining, ensure_ascii=False)
    else:
        if not receipt:
            assert wiring._reply_text(events) == "核对完毕。" and len(remaining) == 1
        for request in remaining:
            assert CANARY not in json.dumps(request["tools"], ensure_ascii=False)
            assert CANARY not in json.dumps(request["messages"], ensure_ascii=False)
        if changed == "revised":
            assert (await get(e, wid))["requirements"] == "按新时刻表出发"


@pytest.mark.parametrize(
    "change", ["same", "revise", "forget", "sealed", "disabled", "unavailable"]
)
async def test_check_work_scope_again_before_endpoint_option_retry(
    logged_in, endpoint, monkeypatch, change
):
    from functools import partial

    import httpx

    from tests.integration.test_work import configure

    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    wid = (await post(e, dict(objective=CANARY, window_id=win)))["id"]
    captured = []

    async def intervene(request):
        body = json.loads(request.content)
        captured.append(body)
        if len(captured) == 1:
            if change == "revise":
                await command(e, wid, "revise", text="换个时刻")
            elif change == "forget":
                await command(e, wid, "forget")
            elif change == "disabled":
                await configure(e, enabled=False)
            elif change == "sealed":
                assert (await e.client.put("/v1/isolation", json={"mode": "sealed"})).is_success
            elif change == "unavailable":
                async with session_scope() as db:
                    row = await db.get(WorkRow, wid)
                    row.progress = {**row.progress, "knowledge": {"retired": "old"}}
            return httpx.Response(
                400,
                json={
                    "error": {
                        "param": "tool_choice",
                        "code": "unsupported_parameter",
                        "message": "unsupported parameter",
                    }
                },
            )
        return endpoint.handle(request)

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(intervene))
    monkeypatch.setattr(wiring.openai_compatible.httpx, "AsyncClient", client)
    endpoint.script = [({"content": "知道了。"}, "stop")]
    response = await e.client.post(
        f"/v1/sessions/{win}/turns", json={"client_turn_id": "retry-once", "text": "看一下时刻"}
    )
    assert response.is_success
    events = await wiring.read_sse(response)
    assert CANARY in json.dumps(captured[0]["tools"], ensure_ascii=False)
    assert captured[0]["tool_choice"] == "auto"
    if change == "same":
        assert len(captured) == 2 and "tool_choice" not in captured[1]
        assert CANARY in json.dumps(captured[1]["tools"], ensure_ascii=False)
        assert wiring._reply_text(events) == "知道了。"
    else:
        assert len(captured) == 1


@pytest.mark.parametrize("change", ["same", "revised", "forgotten"])
async def test_do_not_replay_a_search_phrase_copied_from_the_retired_menu(
    logged_in, endpoint, monkeypatch, change
):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    key = (await post(e, dict(objective="渡轮", window_id=win)))["id"]
    await decide(e, "write", text="草稿", note=CANARY)
    original = chat.witnessed

    async def edit(db, window, turn):
        message = await original(db, window, turn)
        if change == "revised":
            await command(e, key, "revise", text="新计划")
        elif change == "forgotten":
            await command(e, key, "forget")
        return message

    monkeypatch.setattr(chat, "witnessed", edit)
    endpoint.script = [call(1, "find", query=CANARY), ({"content": "知道了。"}, "stop")]
    res = await e.client.post(
        f"/v1/sessions/{win}/turns",
        json={"client_turn_id": "private-keyword", "text": "能找一下以前那篇吗"},
    )
    assert res.is_success
    await wiring.read_sse(res)
    assert CANARY in spec(endpoint)["description"]
    if change == "same":
        assert len(endpoint.requests) == 2 and CANARY in str(endpoint.requests[1]["messages"])
    else:
        assert CANARY not in str(endpoint.requests[1:])
        if endpoint.requests[1:]:
            msgs = endpoint.requests[1]["messages"]
            assert not any(m["role"] == "tool" for m in msgs)


async def test_retire_only_the_private_call_in_a_mixed_batch(logged_in, endpoint, monkeypatch):
    e = logged_in
    await wiring._bind_model(e, enabled=True, kind="local")
    win = await open_window(e)
    key = (await post(e, dict(objective=CANARY, window_id=win)))["id"]
    original = chat.witnessed

    async def remove(db, window, turn):
        message = await original(db, window, turn)
        await command(e, key, "forget")
        return message

    monkeypatch.setattr(chat, "witnessed", remove)
    first = call(1, "find", query=CANARY)
    first[0]["tool_calls"].append(
        {
            "index": 1,
            "id": "clock",
            "type": "function",
            "function": {"name": "clock_now", "arguments": "{}"},
        }
    )
    endpoint.script = [first, ({"content": "只核对了时间。"}, "stop")]
    res = await e.client.post(
        f"/v1/sessions/{win}/turns",
        json={"client_turn_id": "clock-extra", "text": "核对一下时间和要求"},
    )
    assert res.is_success
    assert wiring._reply_text(await wiring.read_sse(res)) == "只核对了时间。"
    assert CANARY in spec(endpoint)["description"]
    messages = endpoint.requests[1]["messages"]
    assert CANARY not in str(messages)
    assert [c["id"] for m in messages for c in m.get("tool_calls", [])] == ["clock"]
    replies = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in replies] == ["clock"]
    assert json.loads(replies[0]["content"])["data"]
