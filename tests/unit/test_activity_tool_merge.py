"""An activity must accept an authorized proposal only from a complete native call."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from ling.kernel import independent_activity as activity
from ling.models.router import StreamOutcome
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ModelChunk, ToolCall


async def test_activity_requires_a_single_complete_native_proposal(monkeypatch):
    @asynccontextmanager
    async def session():
        yield SimpleNamespace(get=AsyncMock(return_value=None))

    provider = ProviderConfig("chosen", "openai_compatible")
    cfg = EffectiveConfig(
        revision=1, persona_id="default", providers={"chosen": provider},
        profiles={"life.action": ProfileBinding("life.action", "chosen", "test")},
    )
    deadline = Mock(wraps=asyncio.timeout)
    monkeypatch.setattr(activity, "asyncio", SimpleNamespace(timeout=deadline))
    monkeypatch.setattr(activity, "session_scope", session)
    monkeypatch.setattr(activity, "SecretBox", lambda _: None)
    monkeypatch.setattr(
        activity,
        "ConfigService",
        lambda *a, **k: SimpleNamespace(effective=AsyncMock(return_value=cfg)),
    )
    spec = SimpleNamespace(tool_id="qq_read", description="read", input_schema={})
    settings = SimpleNamespace(test_mode=True, persona_id="default")

    async def choose(*frames):
        async def stream(*args, **kwargs):
            assert kwargs["profile"] == "life.action" and not kwargs["allow_fallback"]
            assert [tool.name for tool in kwargs.get("tools", ())] == (
                ["qq_read", "activity_search"] if cfg.dialogue.tools_enabled else []
            )
            for frame in frames:
                yield frame, StreamOutcome()

        return await activity._decision(
            settings,
            SimpleNamespace(stream=stream),
            "选择动作",
            {"工具": ["search"]},
            profile="life.action",
            action_tools=[(spec, None)],
        )

    complete = ModelChunk(tool_call=ToolCall("call1", "qq_read", "{}"), tool_call_complete=True)
    end = ModelChunk(done=True, finish_reason="tool_calls")
    stop = ModelChunk(done=True, finish_reason="stop")
    assert await choose(complete, end) == {
        "action": activity._QQ_TOOL,
        "name": "qq_read",
        "args": {},
    }
    deadline.assert_called_once_with(60.0)
    cfg = replace(cfg, providers={"chosen": replace(provider, timeout_seconds=90)})
    assert (
        await choose(ModelChunk(delta='{"action":"__qq_tool","name":"qq_read","args":{}}'), stop)
        == {}
    )
    assert await choose(ModelChunk(delta='{"action":"finish"}'), stop) == {"action": "finish"}
    assert await choose(ModelChunk(delta='{"action":"finish","action":"stop"}'), stop) == {}
    assert await choose(complete) == {}
    assert await choose(complete, complete, end) == {}
    assert await choose(complete, end, end) == {}
    assert await choose(complete, stop) == {}
    assert await choose(ModelChunk(delta='{"action":"stop"}'), complete, end) == {}
    assert await choose(complete, ModelChunk(delta='{"action":"stop"}'), end) == {}
    assert await choose(ModelChunk(delta='{"action":"stop"}', finish_reason="stop"), stop) == {}
    assert (
        await choose(ModelChunk(tool_call=ToolCall("c", "qq_write"), tool_call_complete=True), end)
        == {}
    )

    def proposal(name, arguments):
        return ModelChunk(tool_call=ToolCall("call1", name, arguments), tool_call_complete=True)

    assert await choose(proposal("activity_search", '{"query":"水彩"}'), end) == {
        "action": "search", "query": "水彩",
    }
    for name in ("activity_search", "qq_read"):
        assert await choose(proposal(name, '{"query":"墨","query":"水彩"}'), end) == {}
        assert await choose(proposal(name, '{"value":NaN}'), end) == {}

    deadline.assert_called_with(90)
    cfg = replace(cfg, dialogue=replace(cfg.dialogue, tools_enabled=False))
    assert await choose(complete, end) == {}
    assert await choose(ModelChunk(delta='{"action":"search","query":"雨"}'), stop) == {
        "action": "search",
        "query": "雨",
    }
