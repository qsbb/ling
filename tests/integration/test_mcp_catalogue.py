"""Negotiation, complete discovery and registration through Ling's management API."""

import json

import httpx
import pytest

from ling.capabilities import mcp_client
from ling.capabilities.mcp_client import MCP_PROTOCOL_VERSION, McpHttpClient

pytestmark = pytest.mark.w0_web
URL = "https://catalogue.example.test/mcp"
KEY = "synthetic-catalogue-key"
CONNECT = {"endpoint": URL, "auth_header_name": "X-Fixture", "auth_token": KEY}
SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}}}
TARGET = {"name": "water_level", "inputSchema": SCHEMA}
OTHER = {"name": "sky_colour", "inputSchema": {"type": "object"}}
CURSOR = " next/+?=&水 "
TOOLS = [{"name": TARGET["name"], "enabled": True, "requires_confirmation": True}]
HANDSHAKE = ["initialize", "notifications/initialized"]


class Catalogue:
    def __init__(self):
        self.mode = "last"
        self.single_schema = SCHEMA
        self.methods = []
        self.ids = set()
        self.cursors = []

    def respond(self, request):
        assert request.headers["X-Fixture"] == KEY
        body = json.loads(request.content)
        method = body["method"]
        self.methods.append(method)
        mode = self.mode
        if method == "initialize":
            assert body["params"]["protocolVersion"] == MCP_PROTOCOL_VERSION
            assert "mcp-session-id" not in request.headers
            self.ids.clear()
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1.0"},
            }
            if mode == "unknown":
                result["protocolVersion"] = "2099-01-01"
            if mode == "absent":
                del result["protocolVersion"]
        else:
            assert request.headers["mcp-session-id"] == "catalogue-session"
            if method == "notifications/initialized":
                assert "id" not in body
                return httpx.Response(202)
            assert method == "tools/list"
            cursor = body["params"].get("cursor")
            self.cursors.append(cursor)
            if mode == "single":
                result = {"tools": [OTHER, {**TARGET, "inputSchema": self.single_schema}]}
            elif mode == "missing":
                result = {"tools": [OTHER]}
            elif cursor is None:
                result = {"tools": [OTHER if mode == "last" else TARGET], "nextCursor": CURSOR}
            elif cursor == CURSOR:
                if mode == "offline":
                    return httpx.Response(503)
                if mode == "rpc_error":
                    return httpx.Response(200, json={
                        "jsonrpc": "2.0", "id": body["id"], "error": {"code": 1, "message": KEY},
                    })
                if mode == "timeout":
                    raise httpx.ReadTimeout("read failed " + KEY)
                result = {
                    "first": {"tools": [OTHER]},
                    "last": {"tools": [TARGET]},
                    "empty": {"tools": [], "nextCursor": "middle"},
                    "cycle": {"tools": [], "nextCursor": "middle"},
                    "repeat": {"tools": [], "nextCursor": CURSOR},
                    "bad_cursor": {"tools": [], "nextCursor": 0},
                    "malformed": {"tools": [None]},
                    "no_tools": {},
                    "no_schema": {"tools": [{"name": OTHER["name"]}]},
                    "bad_schema": {"tools": [{**OTHER, "inputSchema": {"type": "string"}}]},
                    "bad_required": {"tools": [{**OTHER, "inputSchema": {
                        **SCHEMA, "required": "name",
                    }}]},
                    "bad_nested": {"tools": [{**OTHER, "inputSchema": {
                        **SCHEMA, "properties": {"items": {"type": "array", "items": {"type": "bad"}}},
                    }}]},
                    "bad_additional": {"tools": [{**OTHER, "inputSchema": {
                        **SCHEMA, "additionalProperties": 0,
                    }}]},
                    "conflict": {"tools": [{**TARGET, "inputSchema": {"type": "object"}}]},
                    "limit": {"tools": [], "nextCursor": "middle"},
                }[mode]
            else:
                assert cursor == "middle"
                result = {"tools": [], "nextCursor": CURSOR} if mode == "cycle" else {"tools": [OTHER]}
        assert body["id"] not in self.ids
        self.ids.add(body["id"])
        headers = {"Mcp-Session-Id": "catalogue-session"} if method == "initialize" else {}
        return httpx.Response(200, headers=headers, json={
            "jsonrpc": "2.0", "id": body["id"], "result": result,
        })


@pytest.fixture
def catalogue(logged_in):
    server = Catalogue()
    logged_in.app.state.mcp_client = McpHttpClient(transport=httpx.MockTransport(server.respond))
    return server


async def register(client, tools=TOOLS):
    return await client.post("/v1/mcp/servers", json={**CONNECT, "name": "demo", "tools": tools})


@pytest.mark.parametrize(("mode", "cursors"), [
    ("single", [None]),
    ("first", [None, CURSOR]),
    ("last", [None, CURSOR]),
    ("empty", [None, CURSOR, "middle"]),
])
async def test_probe_and_register_use_all_pages(logged_in, catalogue, mode, cursors):
    catalogue.mode = mode
    client = logged_in.client
    probed = await client.post("/v1/mcp/probe", json=CONNECT)
    assert probed.status_code == 200, probed.text
    registered = await register(client)
    assert registered.status_code == 200, registered.text
    live = probed.json()["tools"]
    assert len(live) == 2
    assert {tool["name"]: tool["input_schema"] for tool in live} == {
        TARGET["name"]: SCHEMA, OTHER["name"]: OTHER["inputSchema"],
    }
    assert catalogue.cursors == cursors * 2
    assert catalogue.methods == (HANDSHAKE + ["tools/list"] * len(cursors)) * 2
    saved, = (await client.get("/v1/mcp/servers")).json()["servers"]
    assert KEY not in str(saved)
    grant, = saved["tools"]
    assert grant["name"] == TARGET["name"] and grant["input_schema"] == SCHEMA
    assert grant["enabled"] and grant["requires_confirmation"]


@pytest.mark.parametrize("mode", [
    "unknown", "absent", "offline", "rpc_error", "timeout", "cycle", "repeat",
    "bad_cursor", "malformed", "no_tools", "no_schema", "bad_schema", "conflict", "limit",
    "bad_required", "bad_nested", "bad_additional",
])
async def test_invalid_discovery_never_authorizes_partial_listing(logged_in, catalogue, mode, monkeypatch):
    client = logged_in.client
    catalogue.mode = mode
    if mode == "limit":
        monkeypatch.setattr(mcp_client, "_MAX_CATALOGUE_PAGES", 2)
    version_error = mode in ("unknown", "absent")
    before = (await client.get("/v1/mcp/servers")).json()
    probe = await client.post("/v1/mcp/probe", json=CONNECT)
    # Even an explicit schema cannot stand in for the live directory.
    explicit = await register(client, [{**TOOLS[0], "input_schema": SCHEMA}])
    implicit = await register(client)
    for response in (probe, explicit, implicit):
        assert response.status_code >= 400, response.text
        assert ("协议版本" if version_error else "目录不完整") in response.json()["error"]["message"]
        assert all(token not in response.text for token in (KEY, CURSOR, TARGET["name"], "目录已变化"))
    assert (await client.get("/v1/mcp/servers")).json() == before
    if version_error:
        assert catalogue.methods == ["initialize"] * 3
    else:
        cursors = [None, CURSOR, "middle"] if mode == "cycle" else [None, CURSOR]
        assert catalogue.cursors == cursors * 3


@pytest.mark.parametrize("mode", ["missing", "stale_schema", "duplicate_grant"])
async def test_complete_catalogue_disagrees_with_proposed_grant(logged_in, catalogue, mode):
    client = logged_in.client
    catalogue.mode = "missing" if mode == "missing" else "single"
    tools = TOOLS
    if mode == "stale_schema":
        tools = [{**TOOLS[0], "input_schema": {"type": "object", "required": ["absent"]}}]
    if mode == "duplicate_grant":
        tools = TOOLS * 2
    result = await register(client, tools)
    assert result.status_code == 422, result.text
    assert "目录不完整" not in result.text
    if mode != "duplicate_grant":
        assert "目录已变化" in result.json()["error"]["message"]
    assert (await client.get("/v1/mcp/servers")).json()["servers"] == []


async def test_enabling_after_registration_rechecks_catalogue_but_revocation_is_local(logged_in, catalogue):
    client = logged_in.client
    registered = await register(client, [{**TOOLS[0], "input_schema": SCHEMA}])
    assert registered.is_success, registered.text
    path = "/v1/mcp/servers/" + registered.json()["id"]
    catalogue.mode = "offline"
    catalogue.methods.clear()
    revoke = await client.patch(path, json={"tools": [{"name": TARGET["name"], "enabled": False}]})
    assert revoke.is_success and not revoke.json()["tools"][0]["enabled"]
    assert catalogue.methods == []
    update = {"tools": [{"name": TARGET["name"], "enabled": True}]}
    blocked = await client.patch(path, json=update)
    assert blocked.is_error and "目录不完整" in blocked.text
    assert (await client.get("/v1/mcp/servers")).json()["servers"] == [revoke.json()]
    catalogue.mode = "last"
    enabled = await client.patch(path, json=update)
    assert enabled.is_success and enabled.json()["tools"][0]["enabled"]
    assert enabled.json()["tools"][0]["requires_confirmation"]
    catalogue.mode = "unknown"
    remove_review = {"tools": [{"name": TARGET["name"], "requires_confirmation": False}]}
    rejected = await client.patch(path, json=remove_review)
    assert rejected.is_error and "协议版本" in rejected.text
    assert (await client.get("/v1/mcp/servers")).json()["servers"] == [enabled.json()]
    # Service switches control local authorization, not live readiness. They
    # must remain usable offline. Execution negotiates again in a fresh session.
    catalogue.methods.clear()
    for value in (False, True):
        changed = await client.patch(path, json={"enabled": value})
        assert changed.is_success and changed.json()["enabled"] is value
        assert changed.json()["tools"] == enabled.json()["tools"]
    assert not catalogue.methods


async def test_new_patch_grant_is_bound_to_the_live_definition(logged_in, catalogue):
    client = logged_in.client
    original = await register(client)
    assert original.is_success
    path = "/v1/mcp/servers/" + original.json()["id"]
    missing = await client.patch(path, json={"tools": [{"name": "absent", "enabled": True}]})
    assert missing.status_code == 422 and "目录已变化" in missing.text
    assert (await client.get("/v1/mcp/servers")).json()["servers"] == [original.json()]
    update = await client.patch(path, json={"tools": [{"name": OTHER["name"], "enabled": True}]})
    assert update.is_success
    saved = update.json()["tools"]
    assert saved[0] == original.json()["tools"][0]
    assert saved[1]["enabled"] and saved[1]["input_schema"] == OTHER["inputSchema"]


async def test_revocation_during_grant_probe_is_not_overwritten(logged_in, catalogue):
    client = logged_in.client
    original = await register(client, [{**TOOLS[0], "enabled": False}])
    assert original.is_success
    path = "/v1/mcp/servers/" + original.json()["id"]
    revisions = []

    async def revoke(request):
        if json.loads(request.content)["method"] == "initialize":
            changed = await client.patch(path, json={"enabled": False})
            assert changed.is_success
            revisions.append(changed.json())
        return catalogue.respond(request)

    logged_in.app.state.mcp_client = McpHttpClient(transport=httpx.MockTransport(revoke))
    response = await client.patch(path, json={"tools": [{"name": TARGET["name"], "enabled": True}]})
    assert response.status_code == 409
    assert (await client.get("/v1/mcp/servers")).json()["servers"] == revisions
    assert len(revisions) == 1 and not revisions[0]["enabled"] and not revisions[0]["tools"][0]["enabled"]


@pytest.mark.parametrize(("change", "accepted"), [
    ("order", True), ("closed", False), ("boolean", False),
])
async def test_registration_and_new_permission_bind_the_raw_schema(logged_in, catalogue, change, accepted):
    client = logged_in.client
    catalogue.mode = "single"
    original = {**SCHEMA, "examples": [{"name": "河", "optional": [0]}]}
    catalogue.single_schema = original
    saved = await register(client, [{**TOOLS[0], "enabled": False}])
    assert saved.is_success and saved.json()["tools"][0]["input_schema"] == original
    path = "/v1/mcp/servers/" + saved.json()["id"]
    catalogue.single_schema = {
        "order": dict(reversed(original.items())),
        "closed": {**original, "additionalProperties": False},
        "boolean": {**original, "examples": [{"name": "河", "optional": [False]}]},
    }[change]
    explicit = await register(client, [{**TOOLS[0], "input_schema": original}])
    enable = await client.patch(path, json={"tools": [{"name": TARGET["name"], "enabled": True}]})
    for response in (explicit, enable):
        assert response.status_code == (200 if accepted else 422), response.text
        if not accepted:
            assert "目录已变化" in response.text
    servers = (await client.get("/v1/mcp/servers")).json()["servers"]
    assert len(servers) == 1 + int(accepted)
    stored, = [s for s in servers if s["id"] == saved.json()["id"]]
    assert stored["tools"][0]["enabled"] is accepted
    assert stored["tools"][0]["input_schema"]["examples"][0]["optional"][0] is not False
