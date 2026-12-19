"""The same compatible stream must distinguish placeholders, partial calls and outages."""

import json

import httpx
import pytest

from ling.logging_setup import JsonFormatter
from ling.models.openai_compatible import OpenAICompatibleProvider
from ling.models.tool_wire import collect_wire
from ling.ops import diagnostics
from ling.ports.model import ChatMessageIn, ModelError, ModelRequest, ToolDefinition
from tests.unit.test_chain_model_routing import _config, _primary, _router

pytestmark = pytest.mark.w0_web

ROLE = "dialogue.fast"
TOOLS = (ToolDefinition("clock"),)
CALL = {"index": 0, "id": "private-id", "function": {"name": "clock", "arguments": "{}"}}


@pytest.fixture
def stream(monkeypatch):
    responses = []
    requests = []
    original = httpx.AsyncClient

    def reply(request):
        requests.append(json.loads(request.content))
        data = responses.pop(0)
        if isinstance(data, int):
            return httpx.Response(data)
        frames = [json.dumps({"choices": [{"delta": delta, "finish_reason": end}]}) for delta, end in data]
        return httpx.Response(200, text="".join(f"data: {frame}\n\n" for frame in [*frames, "[DONE]"]))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(reply), **kw))
    adapter = OpenAICompatibleProvider(provider_id="p", api_key="fixture", base_url="https://unit.invalid")
    router = _router([])
    monkeypatch.setattr(router, "_provider", lambda *args: adapter)
    return adapter, router, responses, requests


@pytest.mark.parametrize("placeholder", [{}, {"index": 0}, {"index": 0, "function": {"arguments": "", "name": ""}}])
async def test_empty_slots_do_not_open_a_call_or_consume_the_first_real_index(stream, placeholder):
    adapter, _, responses, _ = stream
    request = ModelRequest(model_id=ROLE, tools=TOOLS, messages=[ChatMessageIn("user", "time")])
    first = {"tool_calls": [placeholder]}
    responses.extend([
        [(first, None), ({"content": "ok"}, "stop")],
        [(first, None), ({"tool_calls": [CALL]}, "tool_calls")],
    ])
    plain = [part async for part in adapter.stream(request)]
    assert "".join(p.delta for p in plain) == "ok" and plain[-1].done
    assert not any(p.is_tool_event() for p in plain)
    parts = [part async for part in adapter.stream(request)]
    start, end = [p for p in parts if p.tool_call]
    assert not start.tool_call_complete and end.tool_call_complete
    assert end.tool_call.name == "clock" and end.tool_call.arguments == "{}"


@pytest.mark.parametrize(("fragment", "finish"), [
    (CALL, "stop"), (CALL, "length"), ({"id": "private-id"}, "stop"),
    ({"function": {"arguments": "private-args"}}, None), (CALL, "untrusted-finish"),
])
async def test_wrong_tool_end_neither_executes_nor_opens_the_text_breaker(stream, fragment, finish, caplog):
    _, router, responses, requests = stream
    cfg = _config(_primary(ROLE))
    messages = [ChatMessageIn("user", "time")]
    for _ in range(router.BREAKER_THRESHOLD):
        responses.append([({"tool_calls": [fragment]}, finish)])
        seen = []
        with collect_wire() as wire, pytest.raises(ModelError, match="工具"):
            async for part, _ in router.stream(cfg, profile=ROLE, messages=messages, tools=TOOLS):
                seen.append(part)
        assert all(not p.tool_call_complete for p in seen)
        assert wire[0]["state"] == "stream_error"
        assert wire[0]["finish_reason"] == ({"untrusted-finish": "other", None: "eof"}.get(finish, finish))
        assert wire[0]["tool_fragments"] == 1
        record = next(
            r for r in reversed(caplog.records)
            if getattr(r, "diagnostic", {}).get("code") == "tool_stream_invalid"
        )
        line = JsonFormatter(service="ling", version="test", role="worker").format(record)
        assert json.loads(line)["attributes"] == {
            "code": "tool_stream_invalid", "finish_reason": wire[0]["finish_reason"],
            "tool_fragments": 1,
        }
        for token in ("private-id", "private-args", "untrusted-finish"):
            assert token not in str(wire) + caplog.text + line
    responses.append([({"content": "ordinary"}, "stop")])
    text = [p.delta async for p, _ in router.stream(cfg, profile=ROLE, messages=messages)]
    assert "".join(text) == "ordinary"
    assert [item["model"] for item in requests] == [ROLE] * (router.BREAKER_THRESHOLD + 1)


def test_tool_diagnostic_exports_only_known_reasons_and_integer_counts(caplog):
    formatter = JsonFormatter(service="ling", version="test", role="worker")
    for stage, count in (("tool_custom", 1), ("tool_eof", True), ("tool_length", -1)):
        diagnostics.record("model", "candidate", "failed", code="tool_stream_invalid",
                           stage=stage, count=count)
        assert "attributes" not in json.loads(formatter.format(caplog.records[-1]))
    diagnostics.record("model", "candidate", "failed", code="tool_stream_invalid",
                       stage="tool_tool_calls", count=0, provider_id="private-provider")
    assert json.loads(formatter.format(caplog.records[-1]))["attributes"] == {
        "code": "tool_stream_invalid", "finish_reason": "tool_calls", "tool_fragments": 0,
    }


async def test_real_provider_faults_still_trip_breaker(stream):
    _, router, responses, requests = stream
    cfg = _config(_primary(ROLE))
    responses.extend([503] * router.BREAKER_THRESHOLD)
    for _ in range(router.BREAKER_THRESHOLD + 1):
        with pytest.raises(ModelError):
            async for _ in router.stream(
                cfg, profile=ROLE, messages=[ChatMessageIn("user", "hello")], allow_fallback=False
            ):
                pytest.fail("faults cannot return output")
    assert len(requests) == router.BREAKER_THRESHOLD
    assert router._health["p/" + ROLE].is_open()
