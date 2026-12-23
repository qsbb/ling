import asyncio
import json

import pytest
from connectors.sdk.universal import Client

from ling.ports.model import ModelChunk, ModelChunkKind, ToolCall
from tests.integration.test_universal_dispatch import MOTION
from tests.integration.test_universal_links import ROOT, grant, mixed, state
from tests.regression.chat_fixture import ScriptedProvider, install_provider, new_window, publish

pytestmark = pytest.mark.w0_web


async def test_one_turn_four_transports(logged_in):
    env = logged_in
    source = await new_window(env)
    peers = [Client(f"peer{i}", f"resource{i}") for i in range(4)]
    received = []

    async def perform(frame, progress):
        received.append((frame["capability"], frame["args"]))
        if frame["capability"] == "lookup":
            return {"place": "西门"}
        return {"actual": frame["capability"]}

    peers[0].register({"kind": "input", "id": "mic"})
    peers[0].register({"kind": "display", "id": "screen"}, perform)
    peers[1].register(MOTION, perform)
    peers[2].register(
        {
            "id": "lookup",
            "kind": "tool",
            "inputSchema": {"properties": {"query": {"type": "string"}}, "required": ["query"]},
        },
        perform,
    )
    peers[3].register({"kind": "message", "id": "private"}, perform)
    steps = []

    async def model(request):
        options = {
            t.description.split(" / ")[-1].split("。")[0]: t.name
            for t in request.tools or ()
            if t.name.startswith("uc_")
        }
        if options:
            steps.append((options, request.messages))
            n = len(steps)
            if n in (1, 2):
                items = (
                    [("lookup", {"query": "公园"})]
                    if n == 1
                    else [("motion", {"name": "点头"}), ("private", {"text": "西门"})]
                )
                for i, (name, args) in enumerate(items):
                    yield ModelChunk(
                        kind=ModelChunkKind.tool_call,
                        tool_call=ToolCall(name, options[name], json.dumps(args), i),
                        tool_call_complete=True,
                    )
                yield ModelChunk(done=True, finish_reason="tool_calls")
                return
        yield ModelChunk(delta="我把地址发给你。")
        yield ModelChunk(done=True, finish_reason="stop")

    provider = ScriptedProvider(model, native_tools=True)
    install_provider(env, provider)
    await publish(
        env,
        {
            "providers": [
                {
                    "provider_id": "sample",
                    "kind": "openai_compatible",
                    "base_url": "https://example.test/v1",
                    "extra": {"native_tools": True},
                    "models": [{"model_id": "sample-chat"}],
                }
            ],
            "profiles": [
                {"profile": "dialogue.fast", "provider_id": "sample", "model_id": "sample-chat"}
            ],
            "dialogue": {"tools_enabled": True, "private_may_stay_silent": False},
        },
    )
    async with mixed(env, peers) as keys:
        for key, cap in zip(keys, ("mic", "motion", "lookup", "private"), strict=True):
            await grant(env, key, source, cap, "confirm" if cap == "private" else "allow")
        await grant(env, keys[0], source, "screen", mode="mirror")

        async def say():
            await peers[0].event("mic", "查公园地址，发给我", event_id="one")
            return await asyncio.wait_for(peers[0].inbox.get(), 6)

        ack = await say()
        assert ack["type"] == "input.accepted", ack
        try:
            data = await state(
                env, lambda d: sum(c["state"] == "completed" for c in d["calls"]) == 3
            )
        except TimeoutError:
            pytest.fail(
                str(
                    (
                        received,
                        [(r.profile, len(r.tools or ())) for r in provider.requests],
                        [
                            m.content
                            for r in provider.requests
                            for m in r.messages
                            if m.role == "tool"
                        ],
                        (await state(env))["calls"],
                    )
                )
            )
        assert await say() == ack
        assert len(steps) == 3
        assert any(m.role == "tool" and "西门" in m.content for m in steps[1][1])
        assert {c["turn_id"] for c in data["calls"]} == {ack["turn_id"]}
        assert sorted(received) == [
            ("lookup", {"query": "公园"}),
            ("motion", {"name": "点头"}),
            ("screen", {"text": "我把地址发给你。"}),
        ]
        pending = next(c for c in data["calls"] if c["state"] == "confirm")
        assert pending["args"] == {"text": "西门"}
        r = await env.client.post(f"{ROOT}/{keys[3]}/calls/{pending['id']}", json={"allow": True})
        assert r.status_code == 200, r.text
        await state(env, lambda d: sum(c["state"] == "completed" for c in d["calls"]) == 4)
        assert received[-1] == ("private", {"text": "西门"})
        assert len(received) == 4
