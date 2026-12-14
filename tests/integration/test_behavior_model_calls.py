"""Exercise configured action and language routes through the Web and group entry points."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ling.kernel.autonomy import CHOICE_PROMPT, Situation
from ling.kernel.onebot_fresh_reply import _draft as fresh_draft
from ling.kernel.private_interaction import PRIVATE_CHOICE_PROMPT
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ModelChunk, ModelError, ModelErrorKind
from tests.integration.test_tools_turn_wiring import _draft, _publish, _web_turn
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.test_economical_interaction import _configure, _prompt


@pytest.mark.parametrize("mode", ["inherit", "separate", "fallback", "silence"])
async def test_private_action_and_expression_models(logged_in, monkeypatch, endpoint, mode):
    await _configure(logged_in, monkeypatch)
    if mode != "inherit":
        await _publish(
            logged_in,
            await _draft(
                logged_in,
                {
                    "profiles": [
                        {
                            "profile": "life.action",
                            "provider_id": "fixture",
                            "model_id": "decision-main",
                            "fallback_provider_id": "fixture",
                            "fallback_model_id": "decision-backup",
                        }
                    ]
                },
            ),
        )
    ledger = SimpleNamespace(record=AsyncMock(), used=AsyncMock(return_value=0))
    logged_in.app.state.router._quota = ledger
    reply = ({"content": "在呢。"}, "stop")
    choose = ({"content": '{"respond":false}' if mode == "silence" else '{"respond":true}'}, "stop")
    endpoint.script = {
        "inherit": [reply],
        "fallback": [choose, choose, reply],
        "separate": [choose, reply],
        "silence": [choose],
    }[mode]
    if mode == "fallback":
        endpoint.fail_request = 1
    events = await _web_turn(logged_in, text="想聊聊吗？")
    calls = [row["model"] for row in endpoint.requests]
    usage = [ev.kwargs["profile"] for ev in ledger.record.await_args_list]
    assert (
        calls
        == {
            "inherit": ["fixture-chat"],
            "separate": ["decision-main", "fixture-chat"],
            "fallback": ["decision-main", "decision-backup", "fixture-chat"],
            "silence": ["decision-main"],
        }[mode]
    )
    rows = (await logged_in.client.get("/v1/logs/model-calls")).json()["items"][::-1]
    assert [a["model_id"] for row in rows for a in row["attempts"] if a["called"]] == calls
    assert [row["purpose"] for row in rows] == (
        ["combined"] if mode == "inherit" else ["decision"] if mode == "silence" else ["decision", "reply"]
    )
    assert all(row["endpoint"] == "message:web" for row in rows)
    if mode == "fallback":
        assert rows[0]["primary"]["model_id"] == "decision-main"
        assert rows[0]["attempts"][1]["fallback"] and rows[0]["attempts"][0]["result"] != "returned"
    if mode == "inherit":
        assert PRIVATE_CHOICE_PROMPT in _prompt(endpoint.requests[0])
        assert usage == ["dialogue.fast"]
    else:
        assert CHOICE_PROMPT in _prompt(endpoint.requests[0])
        assert all(
            "tools" not in row and PRIVATE_CHOICE_PROMPT not in _prompt(row)
            for row in endpoint.requests
        )
        assert usage == (["life.action"] if mode == "silence" else ["life.action", "dialogue.fast"])
    assert (events[-1][1]["decision"] == "silence") == (mode == "silence")


@pytest.mark.parametrize(
    "case", ["success", "routed", "blocked", "choice-revoked", "choice-down", "reply-down"]
)
async def test_group_trial_never_replays_an_external_action(case):
    calls = []

    class Adapter:
        kind = "openai_compatible"

        async def stream(self, request):
            calls.append((request.profile, request.model_id))
            assert not request.tools
            if case == "choice-down" or (case == "reply-down" and len(calls) == 2):
                raise ModelError(ModelErrorKind.unavailable, "test unavailable")
            if len(calls) == 1:
                assert "public-choice" in request.messages[0].content
                assert "expression-only" not in request.messages[0].content
                text = '{"respond":true,"reason":"ok"}'
            else:
                assert "expression-only" in request.messages[0].content
                text = '{"text":"在呢。"}'
            yield ModelChunk(delta=text, done=True, finish_reason="stop")

    class Registry(ProviderRegistry):
        def get(self, cfg):
            return Adapter()

    cfg = EffectiveConfig(
        revision=1,
        providers={"p": ProviderConfig("p", "openai_compatible")},
        profiles={
            "life.action": ProfileBinding("life.action", "p", "act", "p", "act-backup"),
            "dialogue.fast": ProfileBinding("dialogue.fast", "p", "talk", "p", "talk-backup"),
        },
    )
    cfg = replace(cfg, dialogue=replace(cfg.dialogue, group_mention_requires_reply=False))
    if case == "routed":
        from ling.ports.model_routing import ModelRouting, SpeechGroup

        group = SpeechGroup(endpoints=("message:onebot:desk",), provider_id="p", model_id="qq")
        cfg = replace(cfg, model_routing=ModelRouting(groups=(group,)))
    if case == "blocked":
        cfg.profiles["dialogue.group"] = ProfileBinding(
            "dialogue.group", "p", "group", enabled=False
        )
    app = SimpleNamespace(
        state=SimpleNamespace(
            router=ModelRouter(Registry(lambda _: "fixture")), settings=SimpleNamespace(env="test")
        )
    )
    try:
        reply = await fresh_draft(
            app,
            SimpleNamespace(message="在吗", receiver=SimpleNamespace(instance_id="desk")),
            cfg,
            "expression-only",
            Situation(availability="available"),
            AsyncMock(return_value=case != "choice-revoked"),
            decision_persona="public-choice",
        )
    except (ValueError, ModelError):
        reply = None
    first = [("dialogue.group", "act")]
    expected = (
        []
        if case == "blocked"
        else first + [("dialogue.fast", "qq")]
        if case == "routed"
        else first + [("dialogue.fast", "talk")]
        if case in {"success", "reply-down"}
        else first
    )
    assert calls == expected
    assert (bool(reply and reply[1])) == (case in {"success", "routed"})
