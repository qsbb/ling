"""Real web requests and tool proposals with offline providers in isolated PostgreSQL."""

import asyncio
from datetime import timedelta

import pytest

from ling.capabilities import web_search
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, PromptSnapshot, Window, utcnow
from tests.integration.conftest import read_sse
from tests.integration.test_tools_turn_wiring import _bind_model, _reply_text
from tests.integration.test_tools_turn_wiring import accept_command as accept_command
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.asyncio
BASE = "/v1/settings/tool-activity"


async def _window(env):
    r = await env.client.post("/v1/sessions", json={"title": "private-title"})
    assert r.status_code == 201
    return r.json()["session_id"]


async def _turn(env, wid, nonce="a", text="查一下显示器刷新率"):
    r = await env.client.post(f"/v1/sessions/{wid}/turns", json={"client_turn_id": nonce, "text": text})
    assert r.status_code == 200, r.text
    return _reply_text(await read_sse(r))


async def _change(env, wid, revision, paused):
    return await env.client.put(f"{BASE}/windows/{wid}", json={"revision": revision, "paused": paused})


async def test_paused_window_keeps_local_tools_and_never_replays(
    logged_in, endpoint, accept_command, monkeypatch
):
    import json
    from unittest.mock import AsyncMock

    from ling.capabilities import tool_plugins

    env = logged_in
    browser = AsyncMock(return_value=[])
    plugin = AsyncMock(return_value="已查阅目录")
    monkeypatch.setattr(web_search, "search_browser", browser)
    monkeypatch.setattr(tool_plugins, "_invoke", plugin)
    manifest = env.settings.data_dir / tool_plugins.MANIFEST_NAME
    manifest.write_text(json.dumps({
        "schema_version": "v1",
        "plugins": [{"id": "catalog", "name": "目录", "enabled": True, "model_callable": True,
                     "endpoint": "https://plugin.example.test/call"}],
    }))
    await _bind_model(env, search_sources=None)
    wid = await _window(env)
    await _turn(env, wid)
    path = f"{BASE}/windows/{wid}"
    feed = await env.client.get(BASE)
    assert feed.status_code == 200
    assert feed.json()["legacy"] == [] and feed.json()["limits"] == []
    assert feed.json()["events"][0]["steps"] == [{"tool": "clock.now", "status": "succeeded"}]
    assert "刷新率" not in feed.text and "private-title" not in feed.text
    denied = await env.client.put(path, headers={"Origin": "https://example.org"},
                                  json={"revision": 0, "paused": True})
    assert denied.status_code == 403
    assert (await _change(env, wid, 0, True)).json()["revision"] == 1
    assert (await _change(env, wid, 0, False)).status_code == 409
    assert (await env.client.get(BASE)).json()["limits"][0]["window_id"] == wid
    endpoint.requests.clear()
    commands = (
        ("b", "/search 显示器", "web_search", {"source": "browser"}),
        ("p", "/plugin catalog 书目", "plugin_catalog", {}),
    )
    for nonce, text, name, args in commands:
        accept_command(text)
        endpoint.tool_name, endpoint.arguments = name, args
        assert "暂停联网" in await _turn(env, wid, nonce, text)
        assert endpoint.requests == []
    browser.assert_not_awaited()
    plugin.assert_not_awaited()
    endpoint.tool_name, endpoint.arguments = "clock_now", {"tz": "Asia/Shanghai"}
    for target, internet in ((wid, False), (await _window(env), True)):
        endpoint.requests.clear()
        assert "Asia/Shanghai 当前时间" in await _turn(env, target, "c")
        first = next(request for request in endpoint.requests if request.get("tools"))
        names = {tool["function"]["name"] for tool in first["tools"]}
        assert "clock_now" in names and ("web_search" in names) == internet
        assert ("plugin_catalog" in names) == internet
    endpoint.requests.clear()
    assert (await _change(env, wid, 1, False)).json()["revision"] == 2
    assert not (await env.client.get(BASE)).json()["limits"]
    assert endpoint.requests == []
    for nonce, text, _, _ in commands:
        assert "暂停联网" in await _turn(env, wid, nonce, text)
    assert endpoint.requests == []
    browser.assert_not_awaited()
    plugin.assert_not_awaited()
    await _turn(env, wid, "d")
    first = next(request for request in endpoint.requests if request.get("tools"))
    assert "web_search" in {t["function"]["name"] for t in first["tools"]}
    for nonce, text, name, args in commands:
        accept_command(text)
        endpoint.tool_name, endpoint.arguments = name, args
        await _turn(env, wid, "new-" + nonce, text)
    browser.assert_awaited_once_with("显示器")
    plugin.assert_awaited_once_with(tool_plugins.load_tool_plugins(env.settings.data_dir)[0], "书目")


@pytest.mark.parametrize("case", ["pause", "resume", "emergency_resume"])
async def test_pause_invalidates_already_offered_tool(logged_in, endpoint, monkeypatch, case):
    env = logged_in
    await _bind_model(env, search_sources=None)
    wid = await _window(env)
    called = []

    async def search(query):
        called.append(query)
        return []

    monkeypatch.setattr(web_search, "search_browser", search)
    endpoint.tool_name = "web_search"
    endpoint.arguments = {"query": "显示器", "source": "browser"}
    ready, release = asyncio.Event(), asyncio.Event()
    endpoint.pause_proposal = (ready, release)
    task = asyncio.create_task(_turn(env, wid))
    try:
        await asyncio.wait_for(ready.wait(), 10)
        assert "web_search" in {tool["function"]["name"] for tool in endpoint.requests[0]["tools"]}
        if case == "emergency_resume":
            from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry

            stops = EmergencyStopRegistry(env.settings.data_dir / EMERGENCY_STOP_FILENAME)
            stops.activate()
            stops.clear()
        else:
            assert (await _change(env, wid, 0, True)).is_success
            if case == "resume":
                assert (await _change(env, wid, 1, False)).is_success
    finally:
        release.set()
        await task
    reason = "emergency_stop" if case == "emergency_resume" else "external_tool_scope"
    assert reason in str(endpoint.requests[1]["messages"])
    assert not called


async def test_restore_only_one_published_restriction(logged_in, endpoint):
    env = logged_in
    await _bind_model(env, enabled=False, search_sources=())
    state = (await env.client.get(BASE)).json()
    assert set(state["legacy"]) == {"tools_enabled", "browser_search_enabled", "bilibili_search_enabled"}
    path = BASE + "/restore"
    body = {"key": "tools_enabled", "revision": state["revision"]}
    assert (await env.client.post(path, json={**body, "key": "quiet_start_minute"})).status_code == 422
    response = await env.client.post(path, json=body)
    assert response.is_success, response.text
    assert (await env.client.post(path, json=body)).status_code == 409
    assert (await env.client.get(BASE)).json()["legacy"] == ["browser_search_enabled", "bilibili_search_enabled"]


async def test_projection_sealed_expired_foreign_and_independent(logged_in):
    env = logged_in
    wid = await _window(env)
    now = utcnow()
    async with session_scope() as db:
        window = await db.get(Window, wid)
        for name in ("fresh", "expired", "foreign"):
            db.add(PromptSnapshot(
                id=name, turn_id=name, actor_id="other" if name == "foreign" else window.actor_id,
                window_id=wid, created_at=now - timedelta(days=2),
                expires_at=now + timedelta(days=-1 if name == "expired" else 1),
                payload={"messages": ["private-body"], "tool_evidence": {
                    "executed": [{"tool_id": "web.search", "source": "browser", "outcome": "failed"},
                                 {"tool_id": "web.search", "source": "bilibili", "outcome": "succeeded"}],
                    "rejected": [{"tool_id": "private-name", "code": "private-code"}]}}))
        db.add(ActivityRow(id="own", actor_id=window.actor_id, kind="independent", checkpoint={
            "observation": "private-result", "public_searches": [
                {"at": now.isoformat(), "source": "brave", "status": "failed"},
                {"at": now.isoformat(), "source": "browser", "status": "empty", "receipt_ref": "private-ref"}]}))
    response = await env.client.get(BASE)
    assert "private-" not in response.text
    own, fresh = response.json()["events"]
    assert own["scope"] is None and own["steps"] == [{"tool": "web.search", "source": "browser", "status": "empty"}]
    assert fresh["id"] == "fresh"
    assert [step["status"] for step in fresh["steps"]] == ["failed", "succeeded", "rejected"]
    assert (await env.client.put("/v1/isolation", json={"mode": "sealed"})).is_success
    assert (await env.client.get(BASE)).json()["events"] == [own]
    assert (await _change(env, wid, 0, True)).status_code == 404


async def test_original_text_tool_is_called_over_wire_only_when_needed(logged_in, endpoint, monkeypatch):
    from unittest.mock import AsyncMock

    from ling.kernel import turn
    from tests.integration.test_tools_turn_wiring import _web_reply

    await _bind_model(logged_in, search_sources=None)
    handler = AsyncMock(return_value="synthetic-original-receipt")
    monkeypatch.setattr(turn, "recall_experience", handler)
    endpoint.tool_name = "memory_experience"
    endpoint.arguments = {"query": "见面"}
    question = "帮我查一下第一次说到见面时的原话"
    # The dialogue model can respond directly from the scoped recall result.
    # Providing that result neither replaces the question nor forces a tool.
    endpoint.script = [({"content": "还记得在哪里见的吗？"}, "stop")]
    assert await _web_reply(logged_in, text=question) == "还记得在哪里见的吗？"
    assert not handler.await_count
    assert any(question in m["content"] for m in endpoint.requests[-1]["messages"] if m["role"] == "user")
    assert all(m["role"] != "tool" for m in endpoint.requests[-1]["messages"])
    endpoint.requests.clear()
    endpoint.script.clear()
    await _web_reply(logged_in, text=question + "，后来怎么了？")
    names = {tool["function"]["name"] for tool in endpoint.requests[0]["tools"]}
    assert "memory_experience" in names and "memory_shared_arrangement" not in names
    handler.assert_awaited_once()
    assert any(m["role"] == "tool" and "synthetic-original-receipt" in m["content"]
               for m in endpoint.requests[-1]["messages"])

    endpoint.requests.clear()
    endpoint.script = [({"content": "好。"}, "stop")]
    await _web_reply(logged_in, text="不用查原话，给我写一段见面时的开场白。")
    assert all(t["function"]["name"] != "memory_experience" for r in endpoint.requests for t in r.get("tools", []))
    handler.assert_awaited_once()


async def test_private_lore_excludes_available_tools_only_in_granted_window(logged_in, endpoint, monkeypatch):
    from tests.integration import test_worldbook_ordinary_chat as wb

    client = logged_in.client
    await wb._model(logged_in, monkeypatch)
    archive = await wb._archive(client)
    await wb._activate(client, archive)
    await _bind_model(logged_in, search_sources=None)
    endpoint.script = [({"content": "收到。"}, "stop")] * 6
    sid = await wb._new_window(client, archive["persona_id"])
    sibling = await wb._new_window(client, archive["persona_id"])
    view = await client.get(wb._path(sid))
    assert view.status_code == 200 and wb.KNOWN in view.text
    assert (await client.put(wb._path(sid), json=wb._grant_data(view.json()))).is_success
    capture = []
    router = logged_in.app.state.router
    original = router.stream

    async def probe(config, *, profile, messages, **kwargs):
        text = "\n".join(m.content for m in messages)
        capture.append((text, bool(kwargs.get("tools")), kwargs.get("allow_fallback")))
        async for chunk in original(config, profile=profile, messages=messages, **kwargs):
            yield chunk

    monkeypatch.setattr(router, "stream", probe)
    await wb._send(client, sid, wb.TRIGGER)
    protected = [record for record in capture if wb.KNOWN in record[0]]
    assert protected and all(not tools and fallback is False for _, tools, fallback in protected)
    capture.clear()
    await wb._send(client, sibling, wb.TRIGGER)
    assert any(tools for _, tools, _ in capture)
    assert all(wb.KNOWN not in text for text, _, _ in capture)


@pytest.mark.parametrize("case", ["open", "invalid", "mixed"])
async def test_order_and_open_result_require_receipts(logged_in, endpoint, monkeypatch, case):
    import json
    from unittest.mock import AsyncMock

    await _bind_model(logged_in, search_sources=None)
    browser = AsyncMock(return_value=[{"title": "public", "url": "https://example.org", "snippet": "synthetic"}])
    opened = AsyncMock(return_value={"page": {"text": "synthetic private marker"}})
    monkeypatch.setattr(web_search, "search_browser", browser)
    monkeypatch.setattr(web_search, "_open_page", opened)

    def call(name, args, tag):
        return ({"tool_calls": [{"index": 0, "id": tag, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}]}, "tool_calls")

    search = call("web_search", {"query": "显示器", "source": "browser"}, "look")
    read = call("web_search", {"open_result": 1, "source": "browser"}, "read")
    mixed = [call("unknown_fixture", {}, "reject"), call("clock_now", {}, "local")]
    endpoint.script = {"open": [search, read], "invalid": [read], "mixed": mixed}[case] + [({"content": "收到。"}, "stop")]
    await _turn(logged_in, await _window(logged_in))
    response = await logged_in.client.get(BASE)
    assert response.status_code == 200 and "synthetic" not in response.text
    records = response.json()["events"][0]["steps"]
    if case == "open":
        browser.assert_awaited_once()
        opened.assert_awaited_once()
        assert records[-1]["result"] == "open" and records[-1]["status"] == "succeeded"
    elif case == "invalid":
        opened.assert_not_awaited()
        assert records[-1]["status"] != "succeeded" and "result" not in records[-1]
    else:
        assert [entry["status"] for entry in records] == ["rejected", "succeeded"]
