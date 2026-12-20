"""Public entry points must emit verifiable metadata even without a message or DB."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ling.domains.media.describe import MediaDescribeError, MediaDescriber
from ling.domains.media.errors import MediaRefError
from ling.domains.memory.service import MemoryService
from ling.models.call_evidence import collect_calls
from ling.models.openai_embedding import OpenAICompatibleRerank
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ops.diagnostics import current, new_ref, scope
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ChatMessageIn, ModelError, ToolDefinition

PRIVATE = "private-canary-for-diagnostics"
PROFILE = "dialogue.fast"


def events(caplog):
    rows = [r.diagnostic for r in caplog.records if getattr(r, "event_name", "") == "diagnostic"]
    assert rows and PRIVATE not in str(rows)
    return rows


def setup(monkeypatch, caplog, handler, *, fallback=False):
    caplog.set_level(logging.INFO, logger="ling.diagnostics")
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    config = EffectiveConfig(
        revision=7,
        providers={"gateway": ProviderConfig("gateway", "openai_compatible", base_url="https://unit.invalid/v1")},
        profiles={PROFILE: ProfileBinding(
            PROFILE, "gateway", "first", "gateway" if fallback else None, "other" if fallback else None,
        )},
    )
    return config, ModelRouter(ProviderRegistry(lambda _: PRIVATE))


@pytest.mark.parametrize("failure", ["gateway", "timeout"])
async def test_observed_failure_has_separate_request_and_call_without_guessed_upstream(
    monkeypatch, caplog, failure,
):
    def handler(request):
        if failure == "timeout":
            raise httpx.ReadTimeout(PRIVATE)
        return httpx.Response(500, json={"error": {"message": PRIVATE + " upstream 429"}})

    config, router = setup(monkeypatch, caplog, handler)
    with collect_calls("reply") as calls, pytest.raises(ModelError):
        _ = [x async for x in router.stream(
            config, profile=PROFILE, messages=[ChatMessageIn("user", PRIVATE)],
        )]
    rows = events(caplog)
    candidate, = [r for r in rows if r["action"] == "candidate" and r["outcome"] == "failed"]
    exchange, = [r for r in rows if r["action"] == "request"]
    evidence = calls.rows[0][1]
    assert candidate["call_id"] == exchange["call_id"] == evidence["call_id"]
    assert candidate["operation_id"] == exchange["operation_id"]
    assert candidate["trace_id"] == exchange["trace_id"]
    assert candidate["output_chars"] == 0 and exchange["request_id"]
    assert candidate["retryable"] and candidate["called"]
    assert candidate["model_id"] == "first" and candidate["revision"] == 7
    if failure == "gateway":
        assert exchange["http_status"] == candidate["http_status"] == evidence["attempts"][0]["http_status"] == 500
        assert candidate["code"] == "provider_error"
    else:
        assert exchange["code"] == "read_timeout" and "http_status" not in candidate
    assert PRIVATE not in str(evidence) and PRIVATE not in caplog.text


@pytest.mark.parametrize("mode", ["compatibility", "fallback"])
async def test_two_network_attempts_do_not_imply_two_candidates(monkeypatch, caplog, mode):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            if mode == "fallback":
                return httpx.Response(503)
            return httpx.Response(400, json={"error": {
                "param": "tool_choice", "code": "unsupported_parameter", "message": PRIVATE,
            }})
        body = {"choices": [{"delta": {"content": PRIVATE}, "finish_reason": "stop"}]}
        return httpx.Response(200, text="data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n")

    config, router = setup(monkeypatch, caplog, handler, fallback=mode == "fallback")
    with scope(operation_id=new_ref()) as root, collect_calls("reply") as calls:
        async for _ in router.stream(
            config, profile=PROFILE, messages=[ChatMessageIn("user", PRIVATE)],
            tools=(ToolDefinition("clock"),), tool_choice="auto",
        ):
            assert current() == root
    rows = events(caplog)
    wire = [r for r in rows if r["stage"] == "http" and r["action"] == "request"]
    assert len(seen) == len(wire) == len({r["request_id"] for r in wire}) == 2
    assert len({r["call_id"] for r in rows}) == 1
    assert all(r["operation_id"] == root["operation_id"] for r in rows)
    assert [r["model_id"] for r in wire] == ["first", "other" if mode == "fallback" else "first"]
    assert len(calls.rows[0][1]["attempts"]) == (2 if mode == "fallback" else 1)
    assert any(r["outcome"] == "retrying" for r in rows)
    assert rows[-1]["output_chars"] == len(PRIVATE)
    if mode == "fallback":
        assert rows[-1]["outcome"] == "recovered" and rows[-1]["fallback"]
    else:
        assert rows[-1]["outcome"] == "succeeded" and "tool_choice" not in seen[1]


@pytest.mark.parametrize(
    ("error", "stage", "retryable"),
    [(MediaRefError(PRIVATE), "reference", False), (TimeoutError(PRIVATE), "fetch", True)],
)
async def test_media_failure_before_vision_without_exposing_references(caplog, error, stage, retryable):
    service = SimpleNamespace(ensure_description_authorized=AsyncMock(return_value=True))
    reader = MediaDescriber(service=service, fetch_media=AsyncMock(side_effect=error),
                            router=None, config_reader=None)
    with pytest.raises(MediaDescribeError):
        await reader.describe_one(SimpleNamespace(
            evidence_id=PRIVATE, window_id=PRIVATE, media_ref=PRIVATE, description=None, kind="image",
        ))
    failure, = events(caplog)
    assert failure["action"] == "download" and failure["stage"] == stage
    assert failure["owner_only"] and failure["retryable"] is retryable


async def test_rerank_failure_preserves_order_and_reports_degradation(caplog):
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(503, text=PRIVATE),
    )) as client:
        reranker = OpenAICompatibleRerank(
            api_key=PRIVATE, base_url="https://unit.invalid/v1", model="rank", http=client,
        )
        service = MemoryService(None, embedder=object(), reranker=reranker)
        hits = [SimpleNamespace(text=PRIVATE, kind="assertion")]
        with scope(call_id=new_ref(), owner_only=True):
            assert await service._rerank_hits(PRIVATE, hits) is hits
    exchange, result = events(caplog)
    assert exchange["http_status"] == 503 and exchange["outcome"] == "failed"
    assert result["outcome"] == "degraded" and result["code"] == "rank_unavailable"
    assert exchange["call_id"] == result["call_id"]


@pytest.mark.parametrize("handshake", [True, False])
async def test_mcp_timeout_before_or_after_dispatch(monkeypatch, caplog, handshake):
    from contextlib import asynccontextmanager

    from ling.capabilities.mcp_client import McpClientError
    from ling.kernel import mcp_execution, mcp_tools

    caplog.set_level(logging.INFO, logger="ling.diagnostics")
    grant = SimpleNamespace(name="lookup", input_schema={}, enabled=True, requires_confirmation=False)
    server = SimpleNamespace(endpoint="https://unit.invalid/" + PRIVATE)
    operation = SimpleNamespace(state="dispatching")
    op_id = "mcp_" + new_ref()
    client = SimpleNamespace(
        open_session=AsyncMock(return_value=(SimpleNamespace(tools=[grant]), None)),
        call_tool=AsyncMock(),
    )
    wrapped = McpClientError(PRIVATE)
    wrapped.__cause__ = httpx.ReadTimeout(PRIVATE)
    (client.open_session if handshake else client.call_tool).side_effect = wrapped

    @asynccontextmanager
    async def db():
        yield SimpleNamespace(get=AsyncMock(return_value=operation), scalars=AsyncMock(return_value=[PRIVATE]))

    monkeypatch.setattr(mcp_tools, "session_scope", db)
    monkeypatch.setattr(mcp_tools, "McpHttpClient", lambda: client)
    monkeypatch.setattr(mcp_tools, "_check", AsyncMock(return_value=(server, grant, {})))
    monkeypatch.setattr(mcp_execution, "current_grant", lambda *a: (server, grant, {}))
    await mcp_tools._dispatch(None, op_id, {"turn": "t", "source": "w", "channel": "web"},
                              "s", {}, confirmed=True)
    failure = events(caplog)[-1]
    assert failure["operation_id"] == op_id and failure["owner_only"]
    assert failure["action"] == "mcp" and failure["code"] == "read_timeout"
    assert failure["stage"] == ("handshake" if handshake else "dispatch")
    assert failure["outcome"] == operation.state == ("failed" if handshake else "unknown")
    assert failure.get("executed") is (False if handshake else None)
    assert client.call_tool.await_count == (0 if handshake else 1)


async def test_unconfigured_model_does_not_issue_http(caplog):
    caplog.set_level(logging.INFO, logger="ling.diagnostics")
    router = ModelRouter(ProviderRegistry(lambda _: PRIVATE))
    with pytest.raises(ModelError):
        _ = [x async for x in router.stream(
            EffectiveConfig(revision=1, profiles={}, providers={}), profile=PROFILE, messages=[],
        )]
    blocked, = events(caplog)
    assert blocked["called"] is False and blocked["outcome"] == "skipped"
    assert blocked["stage"] == "resolve" and "request_id" not in blocked
