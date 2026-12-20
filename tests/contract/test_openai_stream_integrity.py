"""Transport framing may change. Corrupt data must never join two valid fragments."""

import json
from functools import partial

import httpx
import pytest

from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.models.tool_wire import ToolStreamError, collect_wire
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ChatMessageIn, ModelError, ToolDefinition

ROLE = "life.action"
CALL = {"index": 0, "id": "id", "function": {"name": "read", "arguments": '{"file":'}}
TAIL = {"index": 0, "function": {"arguments": '"旧稿"}'}}


def _data(delta, reason=None):
    frame = {"choices": [{"delta": delta, "finish_reason": reason}]}
    return f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"


class _Split(httpx.AsyncByteStream):
    def __init__(self, data):
        self.body = data.encode()

    async def __aiter__(self):
        for offset in range(0, len(self.body), 3):
            yield self.body[offset:offset + 3]


@pytest.fixture
def chat(monkeypatch):
    responses, requests = [], []

    def respond(request):
        requests.append(json.loads(request.content)["model"])
        return httpx.Response(200, stream=_Split(responses.pop(0)))

    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)))
    cfg = EffectiveConfig(
        revision=1,
        providers={"p": ProviderConfig("p", "openai_compatible", base_url="https://fixture.invalid")},
        profiles={ROLE: ProfileBinding(ROLE, "p", "primary", "p", "backup")},
    )
    router = ModelRouter(ProviderRegistry(lambda _: "fixture"))

    async def run(*, allow=True, emitted=None):
        parts = emitted if emitted is not None else []
        async for event in router.stream(
            cfg, profile=ROLE, messages=[ChatMessageIn("user", "选一步")],
            tools=(ToolDefinition("read"), ToolDefinition("knowledge.search")), allow_fallback=allow,
        ):
            parts.append(event)
        return parts

    return run, responses, requests


@pytest.mark.parametrize("tool", [False, True])
async def test_chunking_heartbeat_usage_and_empty_slots_keep_the_original_answer(chat, tool):
    run, responses, requests = chat
    header = ": keep-alive\r\n\r\nevent: ping\ndata: ping\n\ndata:\n\n"
    header += _data({"role": "assistant", "content": None, "tool_calls": [{"index": 0}]})
    if tool:
        body = _data({"tool_calls": [CALL]}) + _data({"tool_calls": [TAIL]}, "tool_calls")
    else:
        body = _data({"content": "你"}).replace('"choices": ', '"choices":\ndata: ')
        body += _data({"content": "好"}, "stop")
    usage = 'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":3,"total_tokens":5}}\n\n'
    responses.append(header + body + usage + "data: [DONE]\n\n")
    parts = await run()
    assert requests == ["primary"]
    terminal, outcome = parts[-1]
    assert terminal.done and terminal.finish_reason == ("tool_calls" if tool else "stop")
    assert outcome.usage.total_tokens == 5
    assert outcome.text == ("" if tool else "你好")
    calls = [p.tool_call for p, _ in parts if p.tool_call_complete]
    if tool:
        assert len(calls) == 1 and calls[0].parsed_arguments() == {"file": "旧稿"}
    else:
        assert not calls


@pytest.mark.parametrize("tool", [False, True])
@pytest.mark.parametrize("bad", ["{private-fragment", "[]", '{"choices":[{"delta":{"content":false}}]}'])
async def test_corrupt_data_after_output_cannot_complete_or_retry(chat, tool, bad):
    run, responses, requests = chat
    if tool:
        start = _data({"tool_calls": [CALL]})
        end = _data({"tool_calls": [TAIL]}, "tool_calls")
    else:
        start = _data({"content": '{"action":'})
        end = _data({"content": '"stop"}'}, "stop")
    responses.extend([start + f"data: {bad}\n\n" + end, _data({"content": "backup"}, "stop")])
    with collect_wire() as wire, pytest.raises(ModelError) as error:
        await run()
    assert requests == ["primary"]
    assert wire[0]["state"] == "stream_error"
    assert "private-fragment" not in str(error.value)


@pytest.mark.parametrize("allow", [True, False])
async def test_corruption_before_any_output_obeys_the_fallback_policy(chat, allow):
    run, responses, requests = chat
    responses.extend(["data: {bad\n\n" + _data({"content": "trailing"}, "stop"), _data({"content": "backup"}, "stop")])
    if allow:
        parts = await run(allow=True)
        outcome = parts[-1][1]
        assert outcome.fallback_used and outcome.text == "backup"
        assert requests == ["primary", "backup"]
    else:
        with pytest.raises(ModelError):
            await run(allow=False)
        assert requests == ["primary"]


async def test_individual_data_lines_without_separators_or_finish_are_still_delivered(chat):
    run, responses, requests = chat
    body = _data({"content": "保留"}) + _data({"content": "增量"})
    responses.append(body.replace("\n\n", "\n") + "data: [DONE]\n")
    parts = await run()
    assert requests == ["primary"]
    assert "".join(p.delta for p, _ in parts) == "保留增量"
    assert not any(p.done for p, _ in parts)


def _tools(*fragments, finish=None):
    return _data({"tool_calls": list(fragments)}, finish)


async def _reject_tool_stream(chat, body):
    run, responses, requests = chat
    responses.extend([body + "data: [DONE]\n\n", _data({"content": "backup"}, "stop")])
    emitted = []
    with collect_wire() as wire, pytest.raises(ToolStreamError) as caught:
        await run(emitted=emitted)
    assert requests == ["primary"]
    assert not any(part.tool_call_complete for part, _ in emitted)
    assert not caught.value.retriable
    assert (wire[0]["state"], wire[0]["model_selection"]) == ("stream_error", "unknown")
    assert "private-id" not in str(wire) + str(caught.value)


@pytest.mark.parametrize("fragment", [
    pytest.param({"id": "private-id"}, id="conflicting-id"),
    pytest.param({"id": 0}, id="invalid-id"),
    pytest.param({"type": "custom"}, id="other-tool-type"),
    pytest.param({"function": False}, id="invalid-function"),
    pytest.param({"function": {"arguments": 17}}, id="invalid-arguments"),
    pytest.param({"function": {"name": []}}, id="invalid-name"),
    pytest.param({"index": False}, id="invalid-empty-slot"),
    pytest.param({"arguments": "misplaced"}, id="misplaced-arguments"),
])
async def test_invalid_fragment_cannot_hide_between_two_valid_parts(chat, fragment):
    await _reject_tool_stream(
        chat, _tools(CALL) + _tools({"index": 0, **fragment}) + _tools(TAIL, finish="tool_calls"),
    )


@pytest.mark.parametrize("index", [False, 0.5, "0", -1, None, []])
async def test_invalid_index_is_not_coerced_or_assigned_a_slot(chat, index):
    call = {**CALL, "index": index, "function": {"name": "read", "arguments": "{}"}}
    await _reject_tool_stream(chat, _tools(call, finish="tool_calls"))


@pytest.mark.parametrize("calls", [False, [False], [{"index": 0, "function": False}]])
async def test_even_the_first_malformed_tool_event_prevents_fallback(chat, calls):
    await _reject_tool_stream(chat, _data({"tool_calls": calls}) + _tools(CALL, TAIL, finish="tool_calls"))


async def test_a_missing_index_must_not_join_an_existing_sparse_index(chat):
    start = _tools({**CALL, "index": 1})
    await _reject_tool_stream(chat, start + _tools({"function": TAIL["function"]}, finish="tool_calls"))


async def test_interleaved_calls_preserve_ids_name_mapping_and_argument_boundaries(chat):
    run, responses, requests = chat
    first = {"index": 3, "id": "search", "type": "function", "function": {"name": "knowledge_"}}
    start = _tools(first, CALL)
    middle = _tools(
        {"index": 3, "id": "search", "function": {"name": "search", "arguments": '{"query":'}},
        {"index": 0, "id": "id", "type": "function"},
        {"index": 0, "function": {"name": None, "arguments": ""}},
    )
    end = _tools(TAIL, {"index": 3, "function": {"arguments": '"新书"}'}}, finish="tool_calls")
    responses.append(start + middle + end + "data: [DONE]\n\n")
    with collect_wire() as wire:
        parts = await run()
    assert requests == ["primary"] and wire[0]["model_selection"] == "selected"
    starts = [p.tool_call for p, _ in parts if p.tool_call and not p.tool_call_complete]
    assert [(c.raw_index, c.provider_call_id) for c in starts] == [(3, "search"), (0, "id")]
    calls = [p.tool_call for p, _ in parts if p.tool_call_complete]
    assert [(c.raw_index, c.provider_call_id, c.name, c.parsed_arguments()) for c in calls] == [
        (3, "search", "knowledge.search", {"query": "新书"}),
        (0, "id", "read", {"file": "旧稿"}),
    ]
    assert [p.finish_reason for p, _ in parts if p.done] == ["tool_calls"]


async def test_invalid_field_in_first_response_with_a_tool_is_not_a_text_failure(chat):
    await _reject_tool_stream(chat, _data({"tool_calls": [CALL], "content": False}))


async def test_invalid_sibling_cannot_complete_the_valid_call(chat):
    broken = {"index": 1, "id": "other", "function": {"name": "read", "arguments": 17}}
    await _reject_tool_stream(chat, _tools(CALL) + _tools(TAIL, broken, finish="tool_calls"))


async def test_single_compatible_call_can_omit_index_but_cannot_be_spliced(chat):
    run, responses, requests = chat
    single = {"id": "id", "function": {"name": "read", "arguments": "{}"}}
    responses.append(_tools(single, finish="tool_calls"))
    result = await run()
    calls = [p.tool_call for p, _ in result if p.tool_call_complete]
    assert requests == ["primary"]
    assert [(c.raw_index, c.name, c.parsed_arguments()) for c in calls] == [(0, "read", {})]
    requests.clear()
    unindexed = {"id": "id", "function": CALL["function"]}
    await _reject_tool_stream(chat, _tools(unindexed) + _tools(TAIL, finish="tool_calls"))
