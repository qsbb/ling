"""Native tool availability and factual stage/action choices, with no live providers."""

import json
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ling.kernel.action_choice import definitions, resolve
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.models.tool_wire import (
    ToolEndpointRejected,
    ToolOptionRejected,
    check_tools_error,
    collect_wire,
    wire_attempt,
)
from ling.ports.model import ChatMessageIn, ModelChunk, ModelRequest, ToolCall, ToolDefinition


def request():
    return ModelRequest(
        model_id="m",
        profile="dialogue.fast",
        config_revision=4,
        messages=[ChatMessageIn("user", "hello")],
        tools=(ToolDefinition("clock"),),
        tool_choice="auto",
    )


def test_evidence_scoped_to_wire_never_arguments_or_endpoint():
    req = request()
    with collect_wire() as evidence:
        wire = wire_attempt(
            "provider",
            req,
            {"tools": [{"name": "clock", "description": "private schema"}]},
            endpoint="https://unit.invalid",
        )
    assert (
        wire["names"] == ["clock"] and wire["tool_count"] == 1 and len(wire["schema_sha256"]) == 64
    )
    assert all(x not in str(evidence) for x in ["private schema", "hello", "unit.invalid"])
    with pytest.raises(ToolEndpointRejected):
        check_tools_error(wire, req, {"code": "tools_not_supported"}, 422)
    assert wire["state"] == "upstream_rejected"


@pytest.mark.asyncio
async def test_explicit_optional_field_can_retry_once_preserving_all_tools():
    router = ModelRouter(ProviderRegistry(lambda _: None))
    seen = []

    async def stream(provider, req):
        seen.append(req)
        if len(seen) == 1:
            raise ToolOptionRejected("tool_choice", 400)
        yield ModelChunk(delta="ok")

    router._timed_stream = stream
    assert [c.delta async for c in router._compatible_stream(SimpleNamespace(), request())] == [
        "ok"
    ]
    assert len(seen) == 2 and seen[0].tools == seen[1].tools and seen[1].tool_choice is None


@pytest.mark.asyncio
async def test_no_compatibility_replay_after_a_call_or_completed_side_effect():
    router = ModelRouter(ProviderRegistry(lambda _: None))
    seen = []

    async def stream(provider, req):
        seen.append(req)
        yield ModelChunk(tool_call=ToolCall("id", "clock"))
        raise ToolOptionRejected("tool_choice", 400)

    router._timed_stream = stream
    with pytest.raises(ToolOptionRejected):
        _ = [c async for c in router._compatible_stream(SimpleNamespace(), request())]
    assert len(seen) == 1

    async def error(provider, req):
        seen.append(req)
        raise ToolOptionRejected("tool_choice", 400)
        yield

    router._timed_stream = error
    with pytest.raises(ToolOptionRejected):
        _ = [
            c
            async for c in router._compatible_stream(
                SimpleNamespace(),
                replace(request(), messages=[ChatMessageIn("tool", "", provider_call_id="id")]),
            )
        ]
    assert len(seen) == 2


def test_activity_names_and_shapes_come_from_actual_offer_and_are_not_receipts():
    view = definitions(["search", "start_live", "rest", "raw"])
    assert {x.name for x in view} == {"activity_search", "activity_start_live", "activity_rest"}
    assert resolve(ToolCall("id", "activity_start_live", "{}"), view) == {"action": "start_live"}
    assert resolve(ToolCall("id", "activity_search", '{"query":"birds"}'), view) == {
        "action": "search",
        "query": "birds",
    }
    for bad in [
        ToolCall("", "activity_search", '{"query":"hi"}'),
        ToolCall("id", "activity_search", '{"query": false}'),
        ToolCall("id", "raw", "{}"),
        ToolCall("id", "activity_start_live", '{"confirm":true}'),
    ]:
        assert resolve(bad, view) is None


@pytest.mark.parametrize("private", [False, True])
def test_examples_of_text_and_image_drafts_match_their_own_action_schemas(private):
    from ling.kernel.independent_activity import action_formats

    actions = ["save_work"] if private else ["creative_draft", "save_work"]
    instructions = action_formats(actions, private_draft=private)
    view = definitions(actions, private_draft=private)
    examples = [json.loads(block) for block in re.findall(r"\{[^{}]*\}", instructions)]
    assert sorted(item["action"] for item in examples) == sorted(actions)
    for example in examples:
        args = {key: value for key, value in example.items() if key != "action"}
        call = ToolCall("id", "activity_" + example["action"], json.dumps(args))
        assert resolve(call, view) == example


def test_plugin_natural_grant_is_an_explicit_revision_guarded_choice(tmp_path):
    import json

    from ling.capabilities.tool_plugins import (
        MANIFEST_NAME,
        PluginManifestError,
        load_tool_plugins,
        manifest_revision,
        set_natural_grant,
    )

    (tmp_path / MANIFEST_NAME).write_text(
        json.dumps(
            {
                "schema_version": "v1",
                "plugins": [
                    {
                        "id": "atlas",
                        "name": "索引",
                        "enabled": True,
                        "endpoint": "https://fixture.invalid/atlas",
                    }
                ],
            }
        )
    )
    before = load_tool_plugins(tmp_path)
    assert not before[0].model_callable
    first = manifest_revision(before)
    second = set_natural_grant(tmp_path, "atlas", expected_revision=first, enabled=True)
    assert first != second and load_tool_plugins(tmp_path)[0].model_callable
    with pytest.raises(PluginManifestError):
        set_natural_grant(tmp_path, "atlas", expected_revision=first, enabled=False)
    set_natural_grant(tmp_path, "atlas", expected_revision=second, enabled=False)
    assert not load_tool_plugins(tmp_path)[0].model_callable


def test_current_qq_reader_uses_actual_profile_and_equally_authorized_fallback():
    from ling.kernel.qq_browse import QQBrowse

    cfg = object()
    router = SimpleNamespace(
        native_tools_support=lambda c, p: c is cfg and p == "dialogue.group",
        fallback_encodes_tools=lambda c, p: c is cfg and p == "dialogue.deep",
    )
    assert QQBrowse.profile_encodes_tools(router, cfg, "dialogue.group")
    assert QQBrowse.profile_encodes_tools(router, cfg, "dialogue.deep")
    assert not QQBrowse.profile_encodes_tools(router, cfg, "dialogue.fast")


def test_endpoint_result_is_not_shared_between_profiles():
    from dataclasses import replace

    from ling.models.tool_wire import latest_wire, wire_finished

    req = replace(request(), config_revision=317, model_id="same-model")
    evidence = wire_attempt("same-provider", req, {"tools": [{"name": "a"}]})
    wire_finished(evidence, False)
    assert (
        latest_wire("same-provider", "same-model", 317, req.profile)["model_selection"]
        == "not_selected"
    )
    assert latest_wire("same-provider", "same-model", 317, "dialogue.group") is None
