"""Published text capabilities must select an actual text adapter."""

import json
from functools import partial

import httpx
import pytest

from ling.models.registry import ProviderRegistry, UnknownProviderError
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import (
    PROVIDER_CAPABILITIES,
    ChatMessageIn,
    ModelCapability,
    ProviderKind,
)


@pytest.mark.parametrize("kind", [
    kind for kind, capabilities in PROVIDER_CAPABILITIES.items() if ModelCapability.chat in capabilities
])
def test_each_chat_kind_has_an_adapter(kind):
    provider = ProviderRegistry(lambda _: "fixture").get(
        ProviderConfig("chat", kind, base_url="https://fixture.invalid/v1"),
    )
    assert provider.kind == kind


def test_mimo_chat_without_a_configured_host_cannot_use_another_providers_default():
    with pytest.raises(UnknownProviderError, match="base_url"):
        ProviderRegistry(lambda _: "fixture").get(ProviderConfig("chat", "mimo_chat"))


async def test_mimo_chat_uses_its_own_connection_and_does_not_enable_native_tools(monkeypatch):
    seen = []

    def respond(request):
        seen.append((str(request.url), json.loads(request.content)["model"]))
        frame = {"choices": [{"delta": {"content": "收到"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n")

    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)))
    router = ModelRouter(ProviderRegistry(lambda _: "fixture"))
    role = "dialogue.fast"
    config = EffectiveConfig(
        revision=1,
        providers={"chat": ProviderConfig("chat", ProviderKind.mimo_chat, base_url="https://fixture.invalid/v1")},
        profiles={role: ProfileBinding(role, "chat", "chosen")},
    )
    assert not router.native_tools_support(config, role)
    chunks = [chunk async for chunk, _ in router.stream(
        config, profile=role, messages=[ChatMessageIn(role="user", content="你好")],
    )]
    assert seen == [("https://fixture.invalid/v1/chat/completions", "chosen")]
    assert "".join(chunk.delta for chunk in chunks) == "收到"
    assert chunks[-1].done and chunks[-1].finish_reason == "stop"
