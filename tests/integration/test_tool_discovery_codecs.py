"""Keep provider call IDs and their results paired when a tool enters or leaves the view."""

import json
from dataclasses import replace
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

from ling.capabilities import external_plugins_wiring
from ling.kernel.tool_discovery import DISCOVER
from ling.models import anthropic, chat_responses
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from tests.integration.test_tool_discovery import catalog as catalog
from tests.integration.test_tools_turn_wiring import (
    _bind_model,
    _reply_text,
    _web_turn,
)


def _tool_events(kind, calls):
    if kind == "chat_responses":
        return [
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {
                            "type": "function_call",
                            "id": "fc_" + id_,
                            "call_id": id_,
                            "name": name,
                            "arguments": json.dumps(args, ensure_ascii=False),
                            "status": "completed",
                        }
                        for id_, name, args in calls
                    ]
                },
            }
        ]
    result = []
    for i, (id_, name, args) in enumerate(calls):
        result.extend(
            [
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {"type": "tool_use", "id": id_, "name": name, "input": {}},
                },
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(args, ensure_ascii=False),
                    },
                },
                {"type": "content_block_stop", "index": i},
            ]
        )
    return result + [
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ]


def _finish(kind):
    if kind == "chat_responses":
        return [
            {"type": "response.output_text.delta", "delta": "结束测试。"},
            {"type": "response.completed", "response": {"output": []}},
        ]
    return [
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "结束测试。"},
        },
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        {"type": "message_stop"},
    ]


def _results(kind, body):
    if kind == "chat_responses":
        return {
            t["call_id"]: json.loads(t["output"])
            for t in body["input"]
            if t.get("type") == "function_call_output"
        }
    return {
        t["tool_use_id"]: json.loads(t["content"])
        for m in body["messages"]
        if m["role"] == "user" and isinstance(m["content"], list)
        for t in m["content"]
        if t.get("type") == "tool_result"
    }


@pytest.mark.parametrize("kind", ["chat_responses", "anthropic"])
@pytest.mark.parametrize("change", ["none", "withdraw", "replace", "unrelated", "after_call"])
async def test_native_discovery_freezes_each_batch_and_rechecks_before_forwarding(
    logged_in, monkeypatch, catalog, kind, change
):
    calls, offers = catalog
    target = "plugin_station_159"
    requests = []
    adapter = chat_responses if kind == "chat_responses" else anthropic
    stop_early = change in ("withdraw", "replace")
    steps = [
        _tool_events(
            kind, [("call_lookup", DISCOVER, {"query": target}), ("call_guess", target, {})]
        )
    ]
    if not stop_early:
        steps.append(_tool_events(kind, [("call_fetch", target, {})]))
    steps.append(_finish(kind))

    def send(request):
        assert request.url.host == "model.example.test"
        payload = steps[len(requests)]
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(f"data: {json.dumps(x)}\n\n" for x in payload),
        )

    async def refresh():
        if target in offers and (stop_early or (change == "after_call" and calls)):
            spec, handler = offers.pop(target)
            if change == "replace":
                offers[target] = replace(spec, binding_revision="reinstalled"), handler
        elif change == "unrelated":
            offers.pop("plugin_station_153", None)
        return list(offers.values())

    monkeypatch.setattr(external_plugins_wiring, "load_external_tools", refresh)
    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(send))
    monkeypatch.setattr(
        adapter, "httpx", SimpleNamespace(**(vars(httpx) | {"AsyncClient": client}))
    )
    logged_in.app.state.router = ModelRouter(ProviderRegistry(lambda _: "fixture-key"))
    await _bind_model(logged_in, enabled=True, kind=kind)
    events_ui = await _web_turn(logged_in, text="出门转一圈吧。")
    assert _reply_text(events_ui) == "结束测试。"
    assert len(requests) == len(steps)
    names = [{t["name"] for t in step["tools"]} for step in requests]
    assert target not in names[0] and DISCOVER in names[0]
    if stop_early:
        # Both calls came from the same reply. Never replay a partial batch.
        assert not calls and target not in str(requests[1]) and not _results(kind, requests[1])
        return
    assert target in names[1] and calls == [(target, {})]
    # The guessed call in the discovery batch must fail, even if the search matched.
    lookup = _results(kind, requests[1])
    assert lookup["call_guess"]["error"]["code"] == "tool_not_available"
    assert lookup["call_lookup"]["outcome"] == "catalogue"
    assert json.loads(lookup["call_lookup"]["data"]) == {
        "matches": [target],
        "status": "ok",
        "executed": False,
    }
    if change == "after_call":
        third = json.dumps(requests[2], ensure_ascii=False)
        assert "蓝莓冰茶" not in third and target not in third
        assert not _results(kind, requests[2])
    else:
        assert _results(kind, requests[2])["call_fetch"]["data"] == "蓝莓冰茶"
