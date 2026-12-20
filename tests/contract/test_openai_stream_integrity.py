"""Transport framing may change. Corrupt data must never join two valid fragments."""

import json
from functools import partial

import httpx
import pytest

from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.models.tool_wire import collect_wire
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

    async def run(*, allow=True):
        return [(part, outcome) async for part, outcome in router.stream(
            cfg, profile=ROLE, messages=[ChatMessageIn("user", "选一步")],
            tools=(ToolDefinition("read"),), allow_fallback=allow,
        )]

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
