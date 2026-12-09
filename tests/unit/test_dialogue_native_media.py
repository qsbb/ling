"""Original media travels on the dialogue request, not as tool output or prompt text."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from ling.models.registry import ProviderRegistry, bootstrap_config
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import (
    ChatMessageIn,
    ImagePart,
    ModelError,
    ModelErrorKind,
    ModelRequest,
    ToolCall,
    ToolDefinition,
    VideoPart,
)

IMAGE = ImagePart.from_bytes(b"synthetic-png-body", "image/png")
VIDEO = VideoPart.from_bytes(b"synthetic-mp4-body", "video/mp4")


def provider(kind):
    return ProviderRegistry(lambda _: "fixture-key").get(
        ProviderConfig(
            provider_id="dialogue",
            kind=kind,
            base_url="https://example.test/v1",
            extra={"native_tools": True},
        )
    )


def mock_http(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **kw: client(*a, **kw, transport=httpx.MockTransport(handler)),
    )


def sse(event):
    return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")


@pytest.mark.parametrize("kind", ["openai_compatible", "local", "chat_responses", "anthropic"])
async def test_bytes_in_continuation_after_tool_result(monkeypatch, kind):
    sent = []
    completions = kind in {"openai_compatible", "local"}

    def capture(request):
        sent.append(json.loads(request.content))
        if kind == "anthropic":
            assert request.headers["x-api-key"] == "fixture-key"
            return sse({"type": "message_stop"})
        assert request.headers["Authorization"] == "Bearer fixture-key"
        return sse(
            {"choices": [{"delta": {}, "finish_reason": "stop"}]}
            if completions
            else {"type": "response.completed", "response": {"output": []}}
        )

    mock_http(monkeypatch, capture)
    req = ModelRequest(
        "current-dialogue",
        [
            ChatMessageIn("system", "Role"),
            ChatMessageIn("user", "Open attachment"),
            ChatMessageIn("assistant", "", tool_calls=(ToolCall("call_42", "open", "{}"),)),
            ChatMessageIn("tool", "opened", provider_call_id="call_42"),
            ChatMessageIn(
                "user", "Original", images=(IMAGE,), videos=(VIDEO,) if completions else ()
            ),
        ],
        tools=(ToolDefinition("open"),),
    )
    assert any([part.done async for part in provider(kind).stream(req)])
    assert len(sent) == 1 and sent[0]["model"] == "current-dialogue"
    body = sent[0]
    if completions:
        call, result, original = body["messages"][-3:]
        assert call["tool_calls"][0]["id"] == result["tool_call_id"] == "call_42"
        assert result["content"] == "opened"
        assert original == {
            "role": "user",
            "content": [
                {"type": "text", "text": "Original"},
                {"type": "image_url", "image_url": {"url": IMAGE.url}},
                {"type": "video_url", "video_url": {"url": VIDEO.url}},
            ],
        }
    elif kind == "anthropic":
        call, result, original = body["messages"][-3:]
        assert call["content"][0]["id"] == result["content"][0]["tool_use_id"] == "call_42"
        assert result["content"][0]["content"] == "opened"
        assert original == {
            "role": "user",
            "content": [
                {"type": "text", "text": "Original"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": base64.b64encode(b"synthetic-png-body").decode(),
                    },
                },
            ],
        }
    else:
        call, result, original = body["input"][-3:]
        assert call["call_id"] == result["call_id"] == "call_42"
        assert result["type"] == "function_call_output" and result["output"] == "opened"
        assert original == {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Original"},
                {"type": "input_image", "image_url": IMAGE.url, "detail": "auto"},
            ],
        }


@pytest.mark.parametrize("kind", ["chat_responses", "anthropic"])
async def test_native_video_not_dropped_or_transmitted_by_unsupported_adapter(monkeypatch, kind):
    mock_http(monkeypatch, lambda _: pytest.fail("unsupported input must not send a request"))
    with pytest.raises(ModelError) as exc:
        async for _ in provider(kind).stream(
            ModelRequest(
                "current",
                [
                    ChatMessageIn("user", "Inspect", videos=(VIDEO,)),
                ],
            )
        ):
            pass
    assert exc.value.kind is ModelErrorKind.unsupported
    assert "视频" in exc.value.message


@pytest.mark.parametrize("kind", ["openai_compatible", "chat_responses", "anthropic"])
@pytest.mark.parametrize("status", [200, 413])
async def test_media_error_is_actionable_without_echoing_attachment(monkeypatch, kind, status):
    echo = f"private chat body; rejected image: {IMAGE.url}"

    def reject(_):
        if status != 200:
            return httpx.Response(status, json={"error": {"message": echo}})
        return sse({"type": "error", "error": {"message": echo}})

    mock_http(monkeypatch, reject)
    with pytest.raises(ModelError) as exc:
        async for _ in provider(kind).stream(
            ModelRequest(
                "current",
                [
                    ChatMessageIn("user", "Inspect", images=(IMAGE,)),
                ],
            )
        ):
            pass
    assert exc.value.kind is ModelErrorKind.error
    assert "媒体" in exc.value.message and echo not in exc.value.message
    if status == 413:
        assert exc.value.http_status == status and "大小" in exc.value.message


async def test_rejected_video_does_not_open_circuit_for_text():
    cfg = bootstrap_config(test_mode=True)
    router = ModelRouter(ProviderRegistry(lambda _: None))
    for _ in range(router.BREAKER_THRESHOLD + 1):
        with pytest.raises(ModelError) as exc:
            async for _ in router.stream(
                cfg,
                profile="dialogue.fast",
                messages=[
                    ChatMessageIn("user", "this video", videos=(VIDEO,)),
                ],
            ):
                pass
        assert exc.value.kind is ModelErrorKind.unsupported
    assert any(
        [
            chunk.delta
            async for chunk, _ in router.stream(
                cfg,
                profile="dialogue.fast",
                messages=[ChatMessageIn("user", "hello")],
            )
        ]
    )


async def test_configured_dialogue_fallback_keeps_video_as_video(monkeypatch):
    # Primary Responses rejects video locally; the user's configured backup is
    # Chat Completions-compatible. No model should receive a text-only retry.
    cfg = EffectiveConfig(
        revision=1,
        providers={
            key: ProviderConfig(key, kind, base_url=f"https://{key}.test/v1", has_secret=True)
            for key, kind in (("primary", "chat_responses"), ("backup", "openai_compatible"))
        },
        profiles={
            "dialogue.fast": ProfileBinding("dialogue.fast", "primary", "m1", "backup", "m2")
        },
    )
    sent = []

    def capture(request):
        sent.append(request.url.host)
        body = json.loads(request.content)
        assert body["model"] == "m2"
        assert body["messages"] == [
            {"role": "user", "content": [{"type": "video_url", "video_url": {"url": VIDEO.url}}]}
        ]
        return sse({"choices": [{"delta": {"content": "reply"}, "finish_reason": "stop"}]})

    mock_http(monkeypatch, capture)
    router = ModelRouter(ProviderRegistry(lambda _: "fixture-key"))
    assert any(
        [
            chunk.delta == "reply" and outcome.fallback_used
            async for chunk, outcome in router.stream(
                cfg,
                profile="dialogue.fast",
                messages=[
                    ChatMessageIn("user", "", videos=(VIDEO,)),
                ],
            )
        ]
    )
    assert sent == ["backup.test"]
