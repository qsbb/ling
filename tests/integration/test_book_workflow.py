"""One real registration, two independent material and execution decisions."""

import json

import pytest

from ling.kernel.work import calls
from tests.integration.book_catalogue import HOST, LOOKUP, SERVERS, chat_menu, chat_query
from tests.integration.book_catalogue import catalogue as catalogue
from tests.integration.test_tool_activity import _window
from tests.integration.test_tools_turn_wiring import _bind_model
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.integration.test_work import Model, advance, command, configure, get, post
from tests.integration.test_work_branches import decide
from tests.integration.test_work_tools import invoke

pytestmark = pytest.mark.w0_web
CHAT, JOB = "湖边的风筝", "海上的邮局"


@pytest.mark.parametrize("mode", ["own", "borrow", "chat_only", "missing", "replaced"])
async def test_query_from_one_grant_has_separate_authority(logged_in, endpoint, catalogue, mode):
    env = logged_in
    await _bind_model(env, enabled=True)
    await configure(env, background_tools=[] if mode == "chat_only" else ["mcp"])
    window = await _window(env)
    registered = await catalogue.register(env)
    host = HOST
    if mode == "replaced":
        old, = await chat_menu(env, endpoint)
        off = await env.client.patch(f"{SERVERS}/{registered['id']}", json={"enabled": False})
        assert off.is_success and not await chat_menu(env, endpoint)
        host = "library.example.test"
        registered = await catalogue.register(env, host)
    tool, = await chat_menu(env, endpoint)
    name = tool["name"]
    if mode == "replaced":
        assert old["name"] != name
    work = await post(env, dict(objective="核对书名", material=f"只查《{JOB}》", window_id=window))
    view = await decide(env, "write", text="书目待查")
    offers = [item for item in view["可用工具"] if item.get("kind") == "mcp"]
    assert len(offers) == int(mode != "chat_only")
    if offers:
        offer, = offers
        assert offer["id"] == name and offer["approval"] is True
        assert offer["schema"] == tool["parameters"] == registered["tools"][0]["input_schema"]
    if mode == "missing":
        catalogue.tools.clear()
    reply = await chat_query(env, endpoint, window, name, CHAT, requested=JOB if mode == "borrow" else CHAT)
    allowed = mode not in {"borrow", "missing"}
    assert reply["outcome"] == ("succeeded" if allowed else "denied")
    expected = [(host, LOOKUP, {"title": CHAT})] if allowed else []
    assert catalogue.calls == expected
    if allowed:
        assert json.loads(reply["data"]) == catalogue.find(host, CHAT)
    model = Model(invoke(name, title=CHAT if mode == "borrow" else JOB))
    assert await advance(env.settings, model)
    attempts = [a for a in (await get(env, work["id"]))["attempts"] if a["runner"] == "tool"]
    assert not await calls.dispatch(env.settings)
    assert catalogue.calls == expected
    if mode in {"borrow", "chat_only"}:
        assert not attempts
        return
    attempt, = attempts
    assert attempt["state"] == "approval"
    await command(env, work["id"], "approve_tool", target=attempt["id"])
    assert await calls.dispatch(env.settings)
    receipt = (await decide(env, "write", text="记录查询结果"))["上一步观察"]
    assert receipt["call"] == attempt["id"] and receipt["outcome"] == reply["outcome"]
    if allowed:
        assert receipt["untrusted"] is True
        assert json.loads(receipt["data"]) == catalogue.find(host, JOB)
        expected.append((host, LOOKUP, {"title": JOB}))
    assert catalogue.calls == expected


async def test_missing_tool_is_rejected_at_registration(logged_in, catalogue):
    catalogue.tools.clear()
    response = await catalogue.register(logged_in, status=422)
    assert "工具目录已变化" in str(response)
    assert (await logged_in.client.get(SERVERS)).json()["servers"] == []
    assert catalogue.probes == [HOST] and not catalogue.calls
