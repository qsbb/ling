"""Router evidence distinguishes a capped stream from a role choosing silence."""

from __future__ import annotations

import json

import httpx
import pytest

from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter, StreamOutcome
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ChatMessageIn

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize(
    ("public_text", "finish_reason", "expected"),
    [
        (None, "length", "output_limit"),
        ("   ", "length", "output_limit"),
        (None, "stop", "empty"),
        (None, None, "missing_finish"),
        ("部分可见文本", "length", None),
        ('{"respond":false}', "stop", None),
    ],
)
async def test_stream_classifies_only_missing_deliverable(
    public_text: str | None,
    finish_reason: str | None,
    expected: str | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reasoning = "PRIVATE_REASONING_CANARY"
    prompt = "PRIVATE_PROMPT_CANARY"
    provider = ProviderConfig(
        provider_id="fixture", kind="openai_compatible", base_url="http://stub.local/v1"
    )
    config = EffectiveConfig(
        revision=1,
        providers={"fixture": provider},
        profiles={"dialogue.fast": ProfileBinding(
            profile="dialogue.fast", provider_id="fixture", model_id="stub-model",
        )},
    )

    def event(body: dict) -> str:
        return f"data: {json.dumps(body)}\n\n"

    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        delta = {"reasoning_content": reasoning, "content": public_text}
        content = event({"choices": [{"delta": delta}]})
        if finish_reason is not None:
            content += event({"choices": [{"delta": {}, "finish_reason": finish_reason}]})
        content += event({"usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9}})
        return httpx.Response(
            200, content=(content + "data: [DONE]\n\n").encode(),
            headers={"content-type": "text/event-stream"},
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )
    router = ModelRouter(ProviderRegistry(lambda _: "synthetic-key"))
    outcomes = [
        result async for _chunk, result in router.stream(
            config, profile="dialogue.fast",
            messages=[ChatMessageIn(role="user", content=prompt)],
        )
    ]
    if outcomes:
        outcome = outcomes[-1]
        assert outcome.text == (public_text or "")
        assert outcome.no_output_reason == expected
        assert outcome.usage is not None and outcome.usage.total_tokens == 9
    assert (f"code={expected}" in caplog.text) if expected else "模型流无可见输出" not in caplog.text
    assert reasoning not in caplog.text and prompt not in caplog.text
    assert router.health_snapshot()["fixture/stub-model"]["consecutive_failures"] == 0

    if expected == "output_limit":
        probe = await router.probe_model(config, "fixture", "stub-model")
        assert not probe.ok and "输出上限" in probe.detail


def test_a_tool_proposal_is_not_an_empty_response() -> None:
    outcome = StreamOutcome(finish_reason="length", tool_call_proposed=True)
    assert outcome.no_output_reason is None
