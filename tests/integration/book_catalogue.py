"""Local catalogue at the MCP transport boundary. The host owns all policy decisions."""

import json

import httpx
import pytest

from ling.capabilities.mcp_client import MCP_PROTOCOL_VERSION, McpHttpClient
from ling.kernel import mcp_tools
from ling.kernel.work import remote_tools
from tests.integration.test_tool_activity import _turn, _window

SERVERS = "/v1/mcp/servers"
BOOKS = {"湖边的风筝": "vol-145", "海上的邮局": "vol-619"}
HOST = "books.example.test"
LOOKUP = "find_book"


class Catalogue:
    def __init__(self):
        self.calls = []
        self.probes = []
        self.tools = {
            LOOKUP: {
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": ["title"],
                "additionalProperties": False,
            },
        }

    def find(self, host, title):
        ref = BOOKS[title]
        return {"title": title, "book_id": ref, "url": f"https://{host}/books/{ref}"}

    def call(self, host, name, args):
        assert name == LOOKUP
        return self.find(host, args["title"])

    async def handle(self, request):
        msg = json.loads(request.content)
        host = request.url.host
        method = msg["method"]
        if method == "initialize":
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "serverInfo": {"name": host, "version": "1"},
            }
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            self.probes.append(host)
            result = {"tools": [{"name": k, "inputSchema": v} for k, v in self.tools.items()]}
        else:
            assert method == "tools/call"
            params = msg["params"]
            self.calls.append((host, params["name"], params["arguments"]))
            receipt = self.call(*self.calls[-1])
            result = {"content": [{"type": "text", "text": json.dumps(receipt, ensure_ascii=False)}]}
        return httpx.Response(
            200, headers={"Mcp-Session-Id": "offline-books"},
            json={"jsonrpc": "2.0", "id": msg["id"], "result": result},
        )

    async def register(self, env, host=HOST, *, status=200, extra=()):
        response = await env.client.post(SERVERS, json={
            "name": "图书馆",
            "endpoint": f"https://{host}/mcp",
            "tools": [{"name": LOOKUP, "enabled": True, "description": "按书名查公开书目"}, *extra],
        })
        assert response.status_code == status, response.text
        return response.json()


@pytest.fixture
def catalogue(logged_in, monkeypatch):
    peer = Catalogue()

    def offline():
        return McpHttpClient(transport=httpx.MockTransport(peer.handle))

    logged_in.app.state.mcp_client = offline()
    monkeypatch.setattr(mcp_tools, "McpHttpClient", offline)
    monkeypatch.setattr(remote_tools, "McpHttpClient", offline)
    return peer


async def chat_menu(env, endpoint):
    endpoint.requests.clear()
    endpoint.script = [({"content": "下午好。"}, "stop")]
    await _turn(env, await _window(env), text="下午好")
    endpoint.script.clear()
    return [t["function"] for t in endpoint.requests[0]["tools"] if t["function"]["name"].startswith("mcp_")]


async def chat_query(env, endpoint, window, name, title, *, requested=None):
    endpoint.requests.clear()
    endpoint.tool_name = name
    endpoint.arguments = {"title": requested or title}
    await _turn(env, window, text=f"查一下《{title}》的公开书目。")
    assert name in {t["function"]["name"] for t in endpoint.requests[0]["tools"]}
    reply, = [json.loads(m["content"]) for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"]
    assert reply["untrusted"] is True
    if reply["outcome"] == "succeeded":
        receipt = json.loads(reply["data"])
        assert receipt["status"] == reply["outcome"]
        return {**reply, "data": receipt["data"]}
    return reply
