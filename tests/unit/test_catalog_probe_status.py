"""Exercise the connection result through the endpoint, registry and HTTP adapter."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from ling.api.routes.settings import probe_provider
from ling.models.registry import ProviderRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProviderConfig


@pytest.mark.parametrize("kind", [
    "openai_compatible", "anthropic", "chat_responses", "dashscope_asr", "siliconflow_asr",
])
@pytest.mark.parametrize(("reply", "expected"), [
    (200, "available"),
    (401, "unavailable"),
    (408, "inconclusive"),
    (504, "inconclusive"),
    (httpx.ConnectTimeout, "inconclusive"),
    (httpx.ReadTimeout, "inconclusive"),
    (httpx.WriteTimeout, "inconclusive"),
    (httpx.PoolTimeout, "inconclusive"),
])
async def test_catalog_status_distinguishes_auth_and_timeout(monkeypatch, kind, reply, expected):
    seen = []
    key = "synthetic-probe-credential"

    def respond(request):
        seen.append(request.url.host)
        if not isinstance(reply, int):
            raise reply(key)
        return httpx.Response(reply, json={"data": [{"id": "tiny"}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)),
    )
    config = EffectiveConfig(
        revision=3, profiles={},
        providers={"p": ProviderConfig("p", kind, base_url="https://probe.example.test/v1")},
    )
    store = SimpleNamespace(effective=AsyncMock(return_value=config), read_secret=AsyncMock(return_value=key))
    result = await probe_provider("p", None, store, ModelRouter(ProviderRegistry(lambda _: key)))
    assert seen == ["probe.example.test"]
    assert key not in str(result)
    assert result["status"] == expected
    assert result["ok"] is (expected == "available")
    if expected == "inconclusive":
        assert "超时" in result["detail"]
