"""Run the shipped stdlib HTTP server with Ling's ASGI app and isolated PostgreSQL."""

import json
import runpy
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from ling.capabilities.external_plugins_client import PluginClient
from ling.capabilities.external_plugins_wiring import load_external_tools
from ling.capabilities.tools import ToolRisk
from ling.infra.db import session_scope
from ling.infra.models import ExternalPluginStateRow
from tests.integration import test_tools_turn_wiring as wiring
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web
ROOT = Path(__file__).resolve().parents[2]
PLUGIN = "example.notes"
BASE = f"/v1/plugins/{PLUGIN}"
COMMAND = "/plugincmd example.notes lookup 茶"
LOOKUP = "示例目录：茉莉花茶、白茶"


@pytest.fixture
def example(request, monkeypatch):
    # Only the two manifest controls substitute the GET response. The positive
    # path runs the original handler. Observe calls on the host side of HTTP.
    module = runpy.run_path(str(ROOT / "examples/external-plugin/server.py"))
    handler = module["Handler"]
    variant = getattr(request, "param", "shipped")
    if variant != "shipped":
        if variant == "docs":
            doc = (ROOT / "docs/EXTERNAL-PLUGINS.md").read_text(encoding="utf-8")
            manifest = json.loads(doc.split("```json\n", 1)[1].split("```", 1)[0])
        else:
            manifest = dict(module["manifest"](), min_host_version="99.0.0", max_host_version="99.0.0")

        class Control(handler):
            def do_GET(self):
                assert self.path == "/v1/manifest"
                module["_send"](self, 200, manifest)

        handler = Control

    calls = []
    post = PluginClient._post

    async def observe(self, endpoint, path, body):
        response = await post(self, endpoint, path, body)
        calls.append((body, response))
        return response

    monkeypatch.setattr(PluginClient, "_post", observe)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


def registration(url, *grants):
    return {
        "endpoint": url, "expected_id": PLUGIN, "enabled": True,
        "granted_capabilities": list(grants),
    }


@pytest.mark.parametrize(("example", "accepted"), [("docs", True), ("incompatible", False)], indirect=["example"])
async def test_manifest_controls(logged_in, example, accepted):
    url, calls = example
    client = logged_in.client
    response = await client.post("/v1/plugins/register", json=registration(url, "commands"))
    assert response.status_code == (200 if accepted else 422), response.text
    status = await client.get(BASE + "/status")
    assert status.status_code == (200 if accepted else 404)
    assert not calls


async def test_shipped_command_tool_permissions_and_disable(logged_in, endpoint, example):
    url, calls = example
    client = logged_in.client
    await wiring._bind_model(logged_in, enabled=True)
    commands = registration(url, "commands")
    response = await client.post("/v1/plugins/register", json={**commands, "enabled": False})
    assert response.status_code == 200, response.text
    assert await wiring._web_reply(logged_in, text=COMMAND) != LOOKUP and not calls
    assert (await client.post(BASE + "/enable", json={"enabled": True})).is_success
    assert (await client.get(BASE + "/status")).json()["reachable"]
    assert await wiring._web_reply(logged_in, text=COMMAND) == LOOKUP
    assert [body["method"] for body, _ in calls] == ["commands.call"]

    async def lookup(allowed):
        endpoint.requests.clear()
        endpoint.tool_name = "plugin_example_notes_lookup"
        endpoint.arguments = {"query": "茶"}
        reply = await wiring._web_reply(logged_in, text="帮我查一下茶")
        offered = {item["function"]["name"] for item in endpoint.requests[0]["tools"]}
        assert (endpoint.tool_name in offered) is allowed
        assert (LOOKUP in reply) is allowed

    await lookup(False)
    assert len(calls) == 1
    response = await client.post("/v1/plugins/register?force=true", json=registration(url, "tools"))
    assert response.json()["granted_capabilities"] == ["tools"]
    assert await wiring._web_reply(logged_in, text=COMMAND) != LOOKUP
    await lookup(True)
    assert [body["method"] for body, _ in calls] == ["commands.call", "tools.call"]
    assert (await client.post(BASE + "/disable")).is_success
    await lookup(False)
    assert len(calls) == 2


@pytest.mark.parametrize("granted", [True, False])
async def test_note_agrees_with_host_and_database(logged_in, endpoint, example, granted):
    url, calls = example
    await wiring._bind_model(logged_in, enabled=True)
    grants = ["tools", "host.state"] if granted else ["tools"]
    response = await logged_in.client.post("/v1/plugins/register", json=registration(url, *grants))
    assert response.status_code == 200, response.text
    endpoint.tool_name = "plugin_example_notes_remember"
    endpoint.arguments = {"note": "白茶，少糖"}
    reply = await wiring._web_reply(logged_in, text="帮我记下白茶，少糖")
    (initial, _), (followup, result) = calls
    assert followup["request_id"] == initial["request_id"] == result["request_id"]
    receipt, = followup["host_results"]
    assert receipt["call_id"] == "call_set" and receipt["ok"] is granted
    async with session_scope() as session:
        row = await session.get(ExternalPluginStateRow, (PLUGIN, "note"))
        if granted:
            assert row is not None and row.value == "白茶，少糖"
        else:
            assert row is None and receipt["error"] == "capability_not_granted"
    assert ("已保存" in result.get("result", {}).get("text", "")) is granted
    assert ("已保存" in reply) is granted
    tool_message, = [m for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"]
    payload = json.loads(tool_message["content"])
    assert payload["outcome"] == ("succeeded" if granted else "denied")
    assert json.loads(payload["data"])["host_state"]["writes"] == int(granted)
    assert payload["untrusted"]
    if granted:
        endpoint.tool_name = "plugin_example_notes_recall"
        endpoint.arguments = {}
        assert "白茶，少糖" in await wiring._web_reply(logged_in, text="刚才记了什么？")
        assert calls[-1][0]["host_results"][0]["value"] == "白茶，少糖"


@pytest.mark.parametrize("receipts", [
    [{"call_id": "call_set", "ok": False, "error": "capability_not_granted"}],
    [{"call_id": "call_get", "ok": True, "value": "已保存"}],
    [{"call_id": "call_set", "ok": "true"}],
    [{"call_id": "call_set", "ok": False}, {"call_id": "call_set", "ok": True}],
])
async def test_example_rejects_unconfirmed_save_receipt(example, receipts):
    url, _ = example
    async with httpx.AsyncClient(base_url=url, trust_env=False) as client:
        response = await client.post("/v1/invoke", json={
            "api_version": "ling-plugin/1", "request_id": "r", "plugin_id": PLUGIN,
            "method": "tools.call", "params": {"tool": "remember", "arguments": {"note": "茶"}},
            "host_results": receipts,
        })
    assert response.status_code == 200
    assert response.json()["error"]["code"] == "state_not_confirmed"
    assert "已保存" not in response.text


async def test_example_effects_are_per_tool(logged_in, example):
    url, _ = example
    result = await logged_in.client.post(
        "/v1/plugins/register", json=registration(url, "tools", "host.state")
    )
    assert result.is_success
    specs = {spec.tool_id: spec for spec, _ in await load_external_tools()}
    write = specs["plugin_example_notes_remember"]
    assert write.risk == ToolRisk.external_call and write.action_receipt
    assert not write.reversible and not write.idempotent
    for name in ("lookup", "recall"):
        read = specs["plugin_example_notes_" + name]
        assert read.risk == ToolRisk.read_only and read.idempotent
