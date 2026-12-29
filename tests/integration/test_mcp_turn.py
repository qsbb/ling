"""Offline MCP server + real chat HTTP path + isolated PostgreSQL."""

import asyncio
import json
import logging

import httpx
import pytest
from sqlalchemy import select

from ling.capabilities.mcp_client import MCP_PROTOCOL_VERSION, McpHttpClient
from ling.infra.db import session_scope
from ling.infra.models import Operation
from ling.kernel import mcp_tools
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from tests.integration.test_tool_activity import BASE, _change, _turn, _window
from tests.integration.test_tools_turn_wiring import _bind_model, _model_response
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web
SCHEMA = {"type": "object", "properties": {"keyword": {"type": "string", "minLength": 2}}, "required": ["keyword"]}
SECRET = "synthetic-auth-marker"


async def _setup(env, endpoint, monkeypatch, case, *, receipt="public-receipt", upstream_truncated=False):
    await _bind_model(env, search_sources=None)
    wid = await _window(env)
    events = []
    registration_events = []
    registering = True
    schema = dict(SCHEMA)
    if case == "boolean":
        schema["examples"] = [{"keyword": "显示器", "extra": [1]}]
    params: dict = {"keyword": "previous-private-message" if case == "history" else "显示器"}
    if case in ("dynamic", "private_key"):
        schema["properties"] = {
            **SCHEMA["properties"], "labels": {"type": "object", "additionalProperties": {"type": "boolean"}},
        }
        params["labels"] = {"刷新率" if case == "dynamic" else "另一个窗口的标签": True}

    async def handle(request):
        message = json.loads(request.content)
        method = message["method"]
        assert request.headers.get("X-Test") == SECRET
        (registration_events if registering else events).append(method)
        headers = {"Mcp-Session-Id": "synthetic-session"}
        if method != "initialize":
            assert request.headers.get("Mcp-Session-Id") == "synthetic-session"
        if method == "initialize":
            if not registering and case == "review_handshake":
                raise httpx.ReadTimeout("synthetic handshake timeout")
            result = {"protocolVersion": MCP_PROTOCOL_VERSION, "serverInfo": {"name": "local", "version": "1.0"}}
            if not registering and case == "unsupported":
                result["protocolVersion"] = "2099-01-01"
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            if not registering and case == "pause_during_probe":
                assert (await _change(env, wid, 0, True)).is_success
            target = {"name": "lookup.docs", "inputSchema": schema}
            other = {"name": "other", "inputSchema": {"type": "object"}}
            result = {"tools": [target]}
            if not registering and case == "missing":
                result = {"tools": [other]}
            if not registering and case in ("later", "truncated", "revoked_late", "sibling", "bad_sibling"):
                if case in ("sibling", "bad_sibling"):
                    other["inputSchema"] = {
                        "type": "object", "properties": {"subject": {"type": "string"}},
                        "required": ["subject"] if case == "sibling" else "subject",
                        "x-example": True,
                    }
                if message["params"] == {}:
                    result = {"tools": [other if case == "later" else target], "nextCursor": "p/+2"}
                else:
                    assert message["params"] == {"cursor": "p/+2"}
                    if case == "truncated":
                        return httpx.Response(503)
                    if case == "revoked_late":
                        disabled = await env.client.patch(
                            "/v1/mcp/servers/" + server["id"], json={"enabled": False},
                        )
                        assert disabled.is_success
                    result = {"tools": [target if case == "later" else other]}
        else:
            assert method == "tools/call"
            assert message["params"] == {"name": "lookup.docs", "arguments": params}
            if case in ("timeout", "review_timeout"):
                raise httpx.ReadTimeout("synthetic timeout")
            result = {"content": [{"type": "text", "text": receipt}], "isError": case == "error"}
            if upstream_truncated:
                result["truncated"] = True
        return httpx.Response(200, headers=headers, json={
            "jsonrpc": "2.0", "id": 999 if case == "wrong_id" and method == "tools/call" else message["id"],
            "result": result,
        })

    def offline():
        return McpHttpClient(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(mcp_tools, "McpHttpClient", offline)
    env.app.state.mcp_client = offline()
    tool = {"name": "lookup.docs", "enabled": case != "disabled", "description": "查看指定资料",
            "requires_confirmation": case.startswith("review")}
    if case not in ("old_console", "closed_implicit"):
        tool["input_schema"] = schema
    registered = await env.client.post("/v1/mcp/servers", json={
        "name": "test MCP", "endpoint": "https://mcp.example.test/tools", "auth_header_name": "X-Test",
        "auth_token": SECRET, "tools": [tool],
    })
    assert registered.is_success and SECRET not in registered.text
    server = registered.json()
    assert registration_events == ["initialize", "notifications/initialized", "tools/list"]
    registering = False
    assert server["tools"][0]["input_schema"] == schema
    if case == "changed":
        schema["required"] = []
    elif case in ("closed", "closed_implicit", "review_changed"):
        schema["additionalProperties"] = False
    elif case == "boolean":
        schema["examples"] = [{"keyword": "显示器", "extra": [True]}]
    elif case == "order":
        schema = dict(reversed(schema.items()))
    if case == "after_check":
        original = mcp_tools._check

        async def revoke_after_read(*args, **kwargs):
            permission = await original(*args, **kwargs)
            if events and events[-1] == "tools/list":
                disabled = await env.client.patch(
                    "/v1/mcp/servers/" + server["id"], json={"enabled": False},
                )
                assert disabled.is_success
            return permission

        monkeypatch.setattr(mcp_tools, "_check", revoke_after_read)
    if case == "sealed":
        assert (await env.client.put("/v1/isolation", json={"mode": "sealed"})).is_success
    endpoint.script = [({"content": "好的。"}, "stop")]
    await _turn(env, wid)
    request = endpoint.requests[0]
    assert SECRET not in json.dumps(request)
    offered = [t["function"] for t in request["tools"] if t["function"]["name"].startswith("mcp_")]
    if case in ("sealed", "disabled"):
        assert not offered and not events
        return None
    assert len(offered) == 1 and "keyword" in offered[0]["parameters"]["properties"]
    endpoint.requests.clear()
    endpoint.script = []
    endpoint.tool_name = offered[0]["name"]
    endpoint.arguments = params
    events.clear()
    # A separate new window avoids the pre-reply behavior decision for existing history.
    wid = await _window(env)
    await _turn(env, wid)
    assert SECRET not in json.dumps(endpoint.requests)
    return events, server, wid


@pytest.mark.parametrize("case", ["normal", "old_console", "disabled", "sealed", "changed", "history",
                                   "error", "timeout", "wrong_id", "pause_during_probe", "dynamic", "private_key"])
async def test_native_mcp_receipt(logged_in, endpoint, monkeypatch, case):
    actual = await _setup(logged_in, endpoint, monkeypatch, case)
    if actual is None:
        return
    events, _, _ = actual
    expected = {"normal": "succeeded", "old_console": "succeeded", "history": "denied",
                "dynamic": "succeeded", "private_key": "denied",
                "changed": "denied", "error": "failed", "timeout": "unknown",
                "wrong_id": "unknown", "pause_during_probe": "denied"}[case]
    messages = [m for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"]
    assert len(messages) == 1
    reply = json.loads(messages[0]["content"])
    assert reply["untrusted"] is True and reply["outcome"] == expected, reply
    assert ("public-receipt" in reply["data"]) == (expected == "succeeded")
    assert events.count("tools/call") == (0 if expected == "denied" else 1)
    result = await logged_in.client.get(BASE)
    assert result.status_code == 200
    assert all(word not in result.text for word in (SECRET, "public-receipt", "previous-private-message", "显示器"))
    assert result.json()["events"][0]["steps"] == [{"tool": "mcp", "status": expected}]


@pytest.mark.parametrize("case", [
    "review", "review_cancel", "review_revoked", "review_stop", "review_paused",
    "review_handshake", "review_timeout", "review_changed",
])
async def test_reviewed_action_has_one_claim(logged_in, endpoint, monkeypatch, case, caplog):
    env = logged_in
    events, server, wid = await _setup(env, endpoint, monkeypatch, case)
    result = await env.client.get(BASE)
    pending = result.json()["events"][0]
    assert pending["review"] and not events
    assert "显示器" not in result.text and "public-receipt" not in result.text
    async with session_scope() as db:
        op = await db.scalar(select(Operation).where(Operation.id == pending["id"]))
        assert "显示器" not in str(op.payload) and "sealed" in op.payload
    path = BASE + "/mcp/" + pending["id"]
    details = (await env.client.get(path)).json()
    assert details["arguments"] == {"keyword": "显示器"} and details["name"] == "lookup.docs"
    assert (await env.client.post(path + "/confirm", json={"digest": "0" * 64})).status_code == 409
    assert not events
    if case == "review_revoked":
        for enabled in (False, True):
            assert (await env.client.patch("/v1/mcp/servers/" + server["id"], json={"enabled": enabled})).is_success
    if case == "review_stop":
        stops = EmergencyStopRegistry(env.settings.data_dir / EMERGENCY_STOP_FILENAME)
        stops.activate()
        stops.clear()
    if case == "review_paused":
        assert (await _change(env, wid, 0, True)).is_success
        assert (await _change(env, wid, 1, False)).is_success
    body = {"digest": details["digest"]}
    caplog.clear()
    caplog.set_level(logging.INFO, logger="ling.diagnostics")
    if case == "review_cancel":
        assert (await env.client.post(path + "/cancel", json=body)).is_success
    results = await asyncio.gather(*(env.client.post(path + "/confirm", json=body) for _ in range(2)))
    confirmed = case in ("review", "review_timeout", "review_handshake", "review_changed")
    assert sorted(r.status_code for r in results) == ([200, 409] if confirmed else [409, 409])
    assert events.count("tools/call") == int(case in ("review", "review_timeout"))
    entry = (await env.client.get(BASE)).json()["events"][0]
    expected = {"review": "succeeded", "review_cancel": "cancelled",
                "review_handshake": "failed", "review_timeout": "unknown",
                "review_changed": "denied"}.get(case, "expired")
    assert entry["steps"] == [{"tool": "mcp", "status": expected}]
    assert not entry["review"]
    records = [r for r in caplog.records if getattr(r, "diagnostic", {}).get("action") == "mcp"
               and r.diagnostic["operation_id"] == pending["id"]]
    approvals = [r for r in records if r.diagnostic["stage"] == "confirmation"
                 and r.diagnostic["outcome"] != "cancelled"]
    if confirmed:
        approval, = approvals
        assert approval.diagnostic["owner_only"] and approval.diagnostic["executed"] is False
        assert approval.diagnostic["outcome"] == "observed"
        assert "已授权" in approval.getMessage() and "成功" not in approval.getMessage()
        assert records[-1].diagnostic["outcome"] == expected
    else:
        assert not approvals
    assert [r.diagnostic["stage"] for r in records if r.diagnostic["outcome"] == "succeeded"] == (
        ["receipt"] if case == "review" else []
    )


@pytest.mark.parametrize(("case", "outcome", "listing_pages"), [
    ("later", "succeeded", 2), ("truncated", "failed", 2), ("unsupported", "failed", 0),
    ("missing", "denied", 1), ("revoked_late", "denied", 2),
    ("after_check", "denied", 1),
    ("closed", "denied", 1), ("closed_implicit", "denied", 1),
    ("sibling", "succeeded", 2), ("bad_sibling", "failed", 2),
    ("boolean", "denied", 1), ("order", "succeeded", 1),
])
async def test_dispatch_depends_on_current_complete_catalogue(
    logged_in, endpoint, monkeypatch, case, outcome, listing_pages,
):
    events, server, _ = await _setup(logged_in, endpoint, monkeypatch, case)
    expected = ["initialize"]
    if listing_pages:
        expected += ["notifications/initialized"] + ["tools/list"] * listing_pages
    if case in ("later", "order", "sibling"):
        expected.append("tools/call")
    assert events == expected
    if case in ("revoked_late", "after_check"):
        record, = (await logged_in.client.get("/v1/mcp/servers")).json()["servers"]
        assert record["id"] == server["id"] and record["enabled"] is False
    reply, = [
        json.loads(m["content"]) for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"
    ]
    async with session_scope() as db:
        op, = (await db.scalars(select(Operation).where(Operation.kind == mcp_tools.KIND))).all()
        assert op.state == reply["outcome"] == outcome
    assert ("public-receipt" in reply["data"]) == (outcome == "succeeded")


@pytest.mark.parametrize("mode", ["fits", "pages", "revoked", "upstream"])
async def test_one_tool_call_can_read_its_whole_receipt_without_redispatch(logged_in, endpoint, monkeypatch, mode):
    source = ("折" * 1600 if mode in {"fits", "upstream"} else '细节🌙\n"\\' * 395) + "改为次日"
    original = httpx.MockTransport.handle_async_request
    requested = []

    async def follow(transport, request):
        response = await original(transport, request)
        if request.url.host == "mcp.example.test":
            return response
        body = json.loads(request.content)
        if requested and mode == "revoked":
            # The prior batch has been withdrawn. The generic mock would
            # propose the same operation again when it sees no tool messages.
            return _model_response({"content": "不再查看了。"}, "stop")
        tools = [m for m in body.get("messages", []) if m["role"] == "tool"]
        if not tools or len(tools) > 1 or mode in {"fits", "upstream"}:
            return response
        payload = json.loads(tools[0]["content"])
        data = json.loads(payload["data"])
        name = endpoint.tool_name
        definition = next(t["function"] for t in body["tools"] if t["function"]["name"] == name)
        requested.append((definition, data["next_start"]))
        if mode == "revoked":
            server = (await logged_in.client.get("/v1/mcp/servers")).json()
            rows = server["servers"]
            revoked = await logged_in.client.patch(f"/v1/mcp/servers/{rows[0]['id']}", json={"enabled": False})
            assert revoked.is_success
        return _model_response({"tool_calls": [{
            "index": 0, "id": "read_2", "type": "function",
            "function": {"name": name, "arguments": json.dumps({"start": data["next_start"]})},
        }]}, "tool_calls")

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", follow)
    events, _, _ = await _setup(
        logged_in, endpoint, monkeypatch, "normal", receipt=source, upstream_truncated=mode == "upstream",
    )
    assert events.count("tools/call") == 1
    messages = endpoint.requests[-1]["messages"]
    if mode == "revoked":
        assert requested and len(endpoint.requests) >= 3
        assert "改为次日" not in json.dumps(messages, ensure_ascii=False)
        assert all("细节🌙" not in m["content"] for m in messages if m["role"] == "tool")
        return
    payloads = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
    assert all(p["untrusted"] and len(p["data"]) <= 2000 for p in payloads)
    pages = [json.loads(p["data"]) for p in payloads]
    assert "".join(page["data"] for page in pages) == source
    if mode == "pages":
        assert len(requested) == 1 and requested[0][0]["parameters"]["required"] == ["start"]
        assert len(pages) == 2 and all(p["truncated"] for p in payloads)
        assert pages[0]["total_chars"] == len(source)
        assert pages[1]["start"] == pages[0]["end"] and pages[1]["next_start"] is None
        assert [p["outcome"] for p in payloads] == ["succeeded", "observed"]
    else:
        assert bool(payloads[0].get("truncated")) == (mode == "upstream")
        assert bool(pages[0].get("upstream_truncated")) == (mode == "upstream")
