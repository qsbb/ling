"""Real web entry and native adapter. The peer proposes clock_now even when hidden."""

import asyncio
import json
from dataclasses import replace

import pytest

from ling.capabilities import tools
from ling.kernel import turn
from ling.kernel.turn import TurnCoordinator
from tests.integration.test_tools_turn_wiring import _bind_model, _web_reply
from tests.integration.test_tools_turn_wiring import endpoint as endpoint

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("mode", ["default", "empty", "only_clock", "hidden", "unexposed", "off", "stop"])
async def test_query_candidate_is_not_an_execution_permit(logged_in, endpoint, monkeypatch, mode):
    await _bind_model(logged_in, enabled=mode != "off")
    calls = []
    original = TurnCoordinator.__init__

    async def read(args):
        calls.append(args)
        return "上午十点整"

    def install(self, *args, **kwargs):
        kwargs["tool_allowlist"] = {
            "empty": frozenset(),
            "only_clock": frozenset({tools.CLOCK_NOW_TOOL_ID}),
            "hidden": frozenset({tools.KNOWLEDGE_SEARCH_TOOL_ID}),
        }[mode]
        original(self, *args, **kwargs)

    def hide_clock(**kwargs):
        registry = tools.build_default_registry(**kwargs)
        clock = registry.spec(tools.CLOCK_NOW_TOOL_ID)
        registry.register(replace(clock, model_callable=False), read, replace=True)
        item, = [r for r in registry.query_assembly() if r.tool_id == tools.CLOCK_NOW_TOOL_ID]
        assert item.registered and not item.model_callable
        return registry

    monkeypatch.setattr(tools, "_clock_tool", read)
    if mode == "unexposed":
        monkeypatch.setattr(turn, "build_default_registry", hide_clock)
    if mode in {"empty", "only_clock", "hidden"}:
        monkeypatch.setattr(TurnCoordinator, "__init__", install)
    if mode == "stop":
        started, release = asyncio.Event(), asyncio.Event()
        endpoint.pause_proposal = started, release
        task = asyncio.create_task(_web_reply(logged_in))
        try:
            await asyncio.wait_for(started.wait(), 5)
            url = "/v1/tools/emergency-stop"
            assert (await logged_in.client.put(url, json={"scope": "global"})).is_success
            assert (await logged_in.client.delete(url, params={"scope": "global"})).is_success
        finally:
            release.set()
            reply = await asyncio.wait_for(task, 5)
    else:
        reply = await _web_reply(logged_in)
    visible = {t["function"]["name"] for t in endpoint.requests[0].get("tools", [])}
    assert ("clock_now" in visible) is (mode in {"default", "only_clock", "stop"})
    assert ("knowledge_search" in visible) is (mode in {"default", "hidden", "unexposed", "stop"})
    ran = mode in {"default", "only_clock"}
    assert calls == ([{"tz": "Asia/Shanghai"}] if ran else [])
    assert ("上午十点整" in reply) is ran
    if mode in {"hidden", "unexposed"}:
        message, = [m for m in endpoint.requests[-1]["messages"] if m["role"] == "tool"]
        payload = json.loads(message["content"])
        assert payload["tool_id"] == tools.CLOCK_NOW_TOOL_ID
        assert payload["error"]["code"] == "tool_not_available"
