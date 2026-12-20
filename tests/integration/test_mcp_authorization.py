"""One loopback MCP endpoint, one private window, different sources and approvals."""

import json

import pytest

from ling.kernel.work import calls
from tests.integration.test_tool_activity import _turn, _window
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_http import install
from tests.integration.test_work_http import peer as peer
from tests.integration.test_work_tools import invoke

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("mode", ["own", "borrow", "chat_only"])
async def test_mcp_chat_and_work_cannot_borrow_material_or_confirmation(logged_in, endpoint, peer, mode):
    env = logged_in
    await _bind_model(env, enabled=True)
    window_id = await _window(env)
    await install(env, peer, "mcp")
    path = "/v1/mcp/servers"
    server, = (await env.client.get(path)).json()["servers"]
    response = await env.client.patch(path + "/" + server["id"], json={
        "tools": [{"name": "station", "requires_confirmation": False}],
    })
    assert response.is_success and not response.json()["tools"][0]["requires_confirmation"]
    assert not peer.accepted
    peer.methods.clear()
    await configure(env, background_tools=[] if mode == "chat_only" else ["mcp"])
    work = await post(env, dict(objective="查车站", material="海棠路站", window_id=window_id))
    view = await decide(env, "write", text="草稿")
    offers = [item for item in view["可用工具"] if item.get("kind") == "mcp"]
    assert len(offers) == int(mode != "chat_only")
    if offers:
        assert offers[0]["approval"]

    # Observe the real chat menu, then make the same server receive one or both requests.
    endpoint.script = [({"content": "好的。"}, "stop")]
    await _turn(env, await _window(env), text="下午好")
    tool, = [t["function"] for t in endpoint.requests[0]["tools"] if t["function"]["name"].startswith("mcp_")]
    endpoint.requests.clear()
    endpoint.script.clear()
    name = endpoint.tool_name = tool["name"]
    endpoint.arguments = {"keyword": "海棠路站" if mode == "borrow" else "青云街站"}
    await _turn(env, window_id, text="查青云街站")
    assert name in {t["function"]["name"] for t in endpoint.requests[0]["tools"]}
    reply, = [json.loads(m["content"]) for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"]
    assert reply["outcome"] == ("denied" if mode == "borrow" else "succeeded")
    chat_calls = [] if mode == "borrow" else [{"name": "station", "arguments": {"keyword": "青云街站"}}]
    assert peer.accepted == chat_calls
    if offers:
        assert name == offers[0]["id"]
    model = Model(invoke(name, keyword="青云街站" if mode == "borrow" else "海棠路站"))
    assert await advance(env.settings, model)
    attempts = [a for a in (await get(env, work["id"]))["attempts"] if a["runner"] == "tool"]
    assert not await calls.dispatch(env.settings)
    assert peer.accepted == chat_calls
    if mode != "own":
        assert not attempts
        return
    attempt, = attempts
    assert attempt["state"] == "approval"
    await command(env, work["id"], "approve_tool", target=attempt["id"])
    assert await calls.dispatch(env.settings)
    assert peer.accepted == chat_calls + [{"name": "station", "arguments": {"keyword": "海棠路站"}}]
