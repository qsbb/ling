"""S2 单元测试：标准 MCP Streamable HTTP 客户端、存储脱敏、执行策略与路由鉴权。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ling.api.deps import AuthContext, current_auth
from ling.api.error_handlers import register_error_handlers
from ling.api.routes.mcp import (
    McpProbeRequest,
    McpRegisterRequest,
    McpUpdateRequest,
)
from ling.api.routes.mcp import (
    router as mcp_router,
)
from ling.capabilities.mcp_client import (
    MCP_PROTOCOL_VERSION,
    McpClientError,
    McpHttpClient,
    McpServerStore,
    McpToolGrant,
    McpToolSpec,
    check_tool_execution_policy,
    validate_mcp_endpoint,
)

# ---------------------------------------------------------------------------
# URL 校验
# ---------------------------------------------------------------------------


def test_validate_mcp_endpoint_accepts_http_and_https() -> None:
    assert validate_mcp_endpoint("http://192.0.2.10:8080/mcp") == "http://192.0.2.10:8080/mcp"
    assert validate_mcp_endpoint("https://mcp.example.test/v1") == "https://mcp.example.test/v1"


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "file:///etc/passwd",
        "ftp://192.0.2.10/mcp",
        "javascript:alert(1)",
        "https:///missing-host",
        "https://mcp.example.test:0/mcp",
        "https://mcp.example.test/with space",
        "https://mcp.example.test/back\\slash",
        "https://mcp.example.test/" + "a" * 500,
    ],
)
def test_validate_mcp_endpoint_rejects_invalid_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_mcp_endpoint(bad_url)


# ---------------------------------------------------------------------------
# McpHttpClient.probe() — JSON / SSE / 异常
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_json_response_and_session_propagation() -> None:
    seen_requests: list[tuple[dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((dict(request.headers), body))
        method = body["method"]
        if method == "initialize":
            assert body["params"]["protocolVersion"] == MCP_PROTOCOL_VERSION
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-123"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "serverInfo": {"name": "demo-mcp", "version": "1.2.3"},
                    },
                },
            )
        if method == "notifications/initialized":
            assert "id" not in body and request.headers["mcp-session-id"] == "sess-123"
            return httpx.Response(202)
        if method == "tools/list":
            assert request.headers.get("mcp-session-id") == "sess-123"
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "search_docs",
                                "description": "Search documentation",
                                "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                            }
                        ]
                    },
                },
            )
        raise AssertionError(f"unexpected method: {method}")

    client = McpHttpClient(transport=httpx.MockTransport(handler))
    result = await client.probe(
        "https://mcp.example.test/rpc",
        headers={"X-Custom-Auth": "token-abc"},
    )

    assert result.server_name == "demo-mcp"
    assert result.server_version == "1.2.3"
    assert len(result.tools) == 1
    assert result.tools[0].name == "search_docs"
    assert result.tools[0].description == "Search documentation"
    assert result.tools[0].input_schema["type"] == "object"
    assert len(seen_requests) == 3
    assert seen_requests[0][0].get("x-custom-auth") == "token-abc"


@pytest.mark.asyncio
async def test_probe_sse_single_frame_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "initialize":
            frame = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": MCP_PROTOCOL_VERSION, "serverInfo": {"name": "sse-server", "version": "0.9.0"}},
                }
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=f"event: message\ndata: {frame}\n\n",
            )
        frame = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "tools": [
                        {"name": "ping", "description": "Health ping", "inputSchema": {"type": "object"}}
                    ]
                },
            }
        )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream; charset=utf-8"},
            text=f"data: {frame}\n\n",
        )

    client = McpHttpClient(transport=httpx.MockTransport(handler))
    result = await client.probe("http://192.0.2.20:9000/mcp")

    assert result.server_name == "sse-server"
    assert result.server_version == "0.9.0"
    assert [t.name for t in result.tools] == ["ping"]


@pytest.mark.asyncio
async def test_probe_raises_mcp_client_error_on_http_rpc_or_network_failure() -> None:
    # 1. HTTP 500
    http_err_client = McpHttpClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="boom"))
    )
    with pytest.raises(McpClientError, match="HTTP 500"):
        await http_err_client.probe("https://mcp.example.test/rpc")

    # 2. JSON-RPC error
    rpc_err_client = McpHttpClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}},
            )
        )
    )
    with pytest.raises(McpClientError, match="JSON-RPC"):
        await rpc_err_client.probe("https://mcp.example.test/rpc")

    # 3. Network error
    def fail_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    net_err_client = McpHttpClient(transport=httpx.MockTransport(fail_connect))
    with pytest.raises(McpClientError, match="无法连接"):
        await net_err_client.probe("https://mcp.example.test/rpc")


# ---------------------------------------------------------------------------
# McpHttpClient.call_tool()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_success_and_error_flag() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["method"] == "tools/call"
        name = body["params"]["name"]
        if name == "echo":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "isError": False,
                        "content": [
                            {"type": "text", "text": f"hello {body['params']['arguments']['who']}"}
                        ],
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "permission denied"}],
                },
            },
        )

    client = McpHttpClient(transport=httpx.MockTransport(handler))
    ok = await client.call_tool("https://mcp.example.test/rpc", "echo", {"who": "ling"})
    assert ok.is_error is False
    assert ok.text == "hello ling"

    err = await client.call_tool("https://mcp.example.test/rpc", "restricted", {})
    assert err.is_error is True
    assert err.text == "permission denied"


# ---------------------------------------------------------------------------
# McpServerStore 持久化、fail-closed 与脱敏
# ---------------------------------------------------------------------------


def test_store_persistence_fail_closed_and_token_redaction(tmp_path: Path) -> None:
    store_path = tmp_path / "mcp_servers.json"
    store = McpServerStore(store_path)

    secret_value = "demo-top-secret-bearer-token-999"
    created = store.register_server(
        name="Internal Docs",
        endpoint="https://mcp.example.test/rpc",
        auth_header_name="X-Mcp-Key",
        auth_token=secret_value,
        tools=[
            McpToolSpec(name="read_doc", description="Read a document"),
            McpToolSpec(name="delete_doc", description="Delete a document"),
        ],
    )

    # 1. 新探测工具默认 fail-closed（enabled=False）
    assert len(created.tools) == 2
    assert all(tool.enabled is False for tool in created.tools)
    assert all(tool.requires_confirmation is False for tool in created.tools)

    # 2. 公开视图绝不泄漏明文 Token
    assert created.has_auth_token is True
    assert created.auth_header_name == "X-Mcp-Key"
    assert secret_value not in created.model_dump_json()
    assert not hasattr(created, "auth_token")

    # 3. 内部读取鉴权头可用
    assert store.get_auth_headers(created.id) == {"X-Mcp-Key": secret_value}

    # 4. 重新加载仍保持持久化与脱敏
    reloaded = McpServerStore(store_path)
    listed = reloaded.list_servers()
    assert len(listed) == 1
    assert listed[0].id == created.id
    assert listed[0].has_auth_token is True
    assert secret_value not in listed[0].model_dump_json()

    # 5. 逐项更新工具授权
    updated = reloaded.update_server(
        created.id,
        name="Docs V2",
        tools=[
            {"name": "read_doc", "enabled": True, "requires_confirmation": False},
            {"name": "delete_doc", "enabled": True, "requires_confirmation": True},
        ],
    )
    assert updated.name == "Docs V2"
    by_name = {t.name: t for t in updated.tools}
    assert by_name["read_doc"].enabled is True
    assert by_name["read_doc"].requires_confirmation is False
    assert by_name["read_doc"].description == "Read a document"
    assert by_name["delete_doc"].enabled is True
    assert by_name["delete_doc"].requires_confirmation is True

    # 6. 删除服务
    assert reloaded.delete_server(created.id) is True
    assert reloaded.get_server(created.id) is None
    assert reloaded.delete_server(created.id) is False


# ---------------------------------------------------------------------------
# check_tool_execution_policy 差异化降级
# ---------------------------------------------------------------------------


def test_execution_policy_disabled_tool_is_always_denied() -> None:
    tool = McpToolGrant(name="read_doc", enabled=False, requires_confirmation=False)
    decision = check_tool_execution_policy(tool, channel="web", confirmed=True)
    assert decision.allowed is False
    assert decision.decision == "denied"


def test_execution_policy_confirmation_differs_between_web_and_non_interactive_channels() -> None:
    sensitive = McpToolGrant(name="delete_doc", enabled=True, requires_confirmation=True)

    # Web 端未确认 -> 弹确认卡
    web_decision = check_tool_execution_policy(sensitive, channel="web", confirmed=False)
    assert web_decision.allowed is False
    assert web_decision.decision == "needs_confirmation"

    # 非交互渠道未确认 -> 明确降级并附带人话提示
    for ch in ("onebot", "qqbot", "wechat", "bilibili"):
        non_interactive = check_tool_execution_policy(sensitive, channel=ch, confirmed=False)
        assert non_interactive.allowed is False
        assert non_interactive.decision == "requires_web_confirmation"
        assert non_interactive.message == "该工具属于敏感操作，请在 Web 控制台确认后执行"

    # 已确认 -> 放行
    confirmed_decision = check_tool_execution_policy(sensitive, channel="web", confirmed=True)
    assert confirmed_decision.allowed is True
    assert confirmed_decision.decision == "allow"


def test_execution_policy_enabled_non_sensitive_tool_allowed_everywhere() -> None:
    normal = McpToolGrant(name="search", enabled=True, requires_confirmation=False)
    for ch in ("web", "qqbot", "onebot"):
        decision = check_tool_execution_policy(normal, channel=ch, confirmed=False)
        assert decision.allowed is True
        assert decision.decision == "allow"


# ---------------------------------------------------------------------------
# Pydantic extra="forbid"
# ---------------------------------------------------------------------------


def test_pydantic_models_forbid_extra_fields() -> None:
    with pytest.raises(ValidationError):
        McpProbeRequest(endpoint="https://mcp.example.test/rpc", unexpected="nope")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        McpRegisterRequest(
            name="demo",
            endpoint="https://mcp.example.test/rpc",
            extra_field=123,  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        McpUpdateRequest(enabled=True, rogue=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        McpToolGrant(name="t", unknown_key=True)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# 路由鉴权与端到端脱敏检查
# ---------------------------------------------------------------------------


def _build_test_app(tmp_path: Path, *, role: str, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    app.state.settings = SimpleNamespace(data_dir=tmp_path)
    if transport is not None:
        app.state.mcp_client = McpHttpClient(transport=transport)
    app.include_router(mcp_router, prefix="/v1")

    async def fake_auth() -> AuthContext:
        user = SimpleNamespace(id="u1", username="deploy", role=role, must_change_password=False)
        return AuthContext(user=user, token="fake-session", source="bearer")  # type: ignore[arg-type]

    app.dependency_overrides[current_auth] = fake_auth
    return app


def test_mcp_routes_owner_only_writes_and_sanitized_crud(tmp_path: Path) -> None:
    # 非 owner 写操作返回 403
    member_app = _build_test_app(tmp_path, role="member")
    member_client = TestClient(member_app)
    assert member_client.get("/v1/mcp/servers").status_code == 200
    assert (
        member_client.post(
            "/v1/mcp/probe", json={"endpoint": "https://mcp.example.test/rpc"}
        ).status_code
        == 403
    )
    assert (
        member_client.post(
            "/v1/mcp/servers",
            json={"name": "s", "endpoint": "https://mcp.example.test/rpc"},
        ).status_code
        == 403
    )
    assert member_client.patch("/v1/mcp/servers/mcp_1", json={"enabled": False}).status_code == 403
    assert member_client.delete("/v1/mcp/servers/mcp_1").status_code == 403

    # owner 可完整 probe -> register -> list -> patch -> delete
    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": MCP_PROTOCOL_VERSION, "serverInfo": {"name": "route-mcp", "version": "2.0.0"}},
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"tools": [{"name": "lookup", "description": "Lookup item", "inputSchema": {"type": "object"}}]},
            },
        )

    owner_app = _build_test_app(
        tmp_path, role="owner", transport=httpx.MockTransport(mock_handler)
    )
    owner_client = TestClient(owner_app)

    probe_resp = owner_client.post(
        "/v1/mcp/probe",
        json={"endpoint": "https://mcp.example.test/rpc", "auth_token": "route-secret-token"},
    )
    assert probe_resp.status_code == 200
    probe_data = probe_resp.json()
    assert probe_data["server_name"] == "route-mcp"
    assert probe_data["tools"][0]["name"] == "lookup"

    reg_resp = owner_client.post(
        "/v1/mcp/servers",
        json={
            "name": "Route MCP",
            "endpoint": "https://mcp.example.test/rpc",
            "auth_header_name": "Authorization",
            "auth_token": "route-secret-token",
            "tools": [{"name": "lookup", "description": "Lookup item"}],
        },
    )
    assert reg_resp.status_code == 200
    reg_data = reg_resp.json()
    server_id = reg_data["id"]
    assert reg_data["has_auth_token"] is True
    assert "route-secret-token" not in reg_resp.text
    assert reg_data["tools"][0]["enabled"] is False

    list_resp = owner_client.get("/v1/mcp/servers")
    assert list_resp.status_code == 200
    assert "route-secret-token" not in list_resp.text
    assert len(list_resp.json()["servers"]) == 1

    patch_resp = owner_client.patch(
        f"/v1/mcp/servers/{server_id}",
        json={"tools": [{"name": "lookup", "enabled": True, "requires_confirmation": True}]},
    )
    assert patch_resp.status_code == 200
    patched_tool = patch_resp.json()["tools"][0]
    assert patched_tool["enabled"] is True
    assert patched_tool["requires_confirmation"] is True

    del_resp = owner_client.delete(f"/v1/mcp/servers/{server_id}")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"id": server_id, "deleted": True}


@pytest.mark.parametrize("version", [None, "2099-01-01", 123])
async def test_open_session_requires_supported_version_before_ready(version):
    methods = []

    def respond(request):
        body = json.loads(request.content)
        methods.append(body["method"])
        result = {"protocolVersion": version} if version is not None else {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result})

    client = McpHttpClient(transport=httpx.MockTransport(respond))
    with pytest.raises(McpClientError, match="协议版本"):
        await client.open_session("https://mcp.example.test/rpc")
    assert methods == ["initialize"]


@pytest.mark.parametrize("mode", ["ok", "delay", "changed_session", "cycle"])
async def test_paginated_session_keeps_one_budget_and_session(mode):
    import asyncio

    methods = []
    ids = []
    cursor = "Opaque+1/=% "

    async def respond(request):
        body = json.loads(request.content)
        method = body["method"]
        methods.append(method)
        if method != "initialize":
            assert request.headers["Mcp-Session-Id"] == "first"
        if method == "notifications/initialized":
            return httpx.Response(202)
        assert body["id"] not in ids
        ids.append(body["id"])
        headers = {}
        if method == "initialize":
            result = {"protocolVersion": MCP_PROTOCOL_VERSION}
            headers["Mcp-Session-Id"] = "first"
        elif method == "tools/list" and not body["params"]:
            if mode == "delay":
                await asyncio.sleep(0.1)
            result = {"tools": [], "nextCursor": cursor}
        elif method == "tools/list":
            assert body["params"] == {"cursor": cursor}
            if mode == "delay":
                await asyncio.sleep(0.1)
            if mode == "changed_session":
                headers["Mcp-Session-Id"] = "second"
            result = {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]}
            if mode == "cycle":
                result["nextCursor"] = cursor
        else:
            assert method == "tools/call"
            result = {"content": [{"type": "text", "text": "pong"}]}
        return httpx.Response(
            200, headers=headers, json={"jsonrpc": "2.0", "id": body["id"], "result": result},
        )

    url = "https://mcp.example.test/rpc"
    client = McpHttpClient(transport=httpx.MockTransport(respond))
    if mode == "ok":
        listing, session = await client.open_session(url)
        assert [item.name for item in listing.tools] == ["ping"] and session == "first"
        result = await client.call_tool(url, "ping", headers={"Mcp-Session-Id": session})
        assert result.text == "pong" and methods[-1] == "tools/call"
    else:
        with pytest.raises(McpClientError, match="目录不完整"):
            await client.open_session(url, timeout=0.16 if mode == "delay" else 5.0)
        assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/list"]


async def test_explicit_absence_of_tool_capability_stops_discovery():
    methods = []

    def respond(request):
        body = json.loads(request.content)
        methods.append(body["method"])
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": body.get("id"),
            "result": {"protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {}},
        })

    client = McpHttpClient(transport=httpx.MockTransport(respond))
    with pytest.raises(McpClientError, match="工具能力"):
        await client.open_session("https://mcp.example.test/rpc")
    assert methods == ["initialize"]


def test_legacy_unbound_grant_uses_a_live_restricted_schema_for_chat_only(tmp_path):
    from ling.capabilities.mcp_client import MCP_SERVERS_FILENAME, McpProbeResult
    from ling.kernel import mcp_tools
    from ling.kernel.work import remote_tools

    store = McpServerStore(tmp_path / MCP_SERVERS_FILENAME)
    stored = store.register_server(
        name="demo", endpoint="https://library.example.test/",
        tools=[McpToolGrant(name="lookup", enabled=True)],
    )
    grant, = stored.tools
    assert grant.input_schema is None
    listing = McpProbeResult(server_name="demo", server_version="1", tools=[
        McpToolSpec(name="lookup", input_schema={
            "type": "object", "properties": {"book": {"type": "string"}},
            "additionalProperties": True,
        }),
    ])
    (_, _, projected, _), = mcp_tools.catalogue(store)
    assert projected == {"type": "object"}
    allowed = mcp_tools.validate_session(listing, grant, {"book": "茶经"})
    assert allowed["additionalProperties"] is False
    assert listing.tools[0].input_schema["additionalProperties"] is True
    with pytest.raises(mcp_tools.Unavailable):
        mcp_tools.validate_session(listing, grant, {"book": "茶经", "extra": "越界"})
    with pytest.raises(mcp_tools.Unavailable):
        mcp_tools.validate_session(listing, grant.model_copy(update={"input_schema": {}}), {"book": "茶经"})
    assert not list(remote_tools.configured(SimpleNamespace(data_dir=tmp_path), ["mcp"], {"channel": "web"}))
