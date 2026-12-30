"""Owner's per-model Test action, with real config/registry/adapter and offline HTTP/SSE."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


async def test_model_probe_distinguishes_evidence_without_echoing_provider_data(
    logged_in: TestEnv,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "synthetic-secret-canary"
    reasoning = "private-reasoning-canary"
    cases = {
        "visible": ("available", "已返回文本"),
        "length": ("inconclusive", "输出上限"),
        "empty": ("inconclusive", "没有返回文本"),
        "no-finish": ("inconclusive", "未收到可见文本或结束标记"),
        "auth": ("unavailable", "鉴权失败"),
        "denied": ("unavailable", "鉴权失败"),
        "unknown-model": ("unavailable", "找不到该模型"),
        "stream-error": ("unavailable", "找不到该模型"),
        "rate-limit": ("inconclusive", "限流（HTTP 429）"),
        "unavailable-upstream": ("inconclusive", "服务暂时异常（HTTP 503）"),
        "upstream-timeout": ("inconclusive", "模型探测超时"),
        "read-timeout": ("inconclusive", "模型探测超时"),
        "connection-refused": ("inconclusive", "未能连接供应商"),
        "bad-endpoint": ("unavailable", "检查端点"),
    }
    models = [{"model_id": model_id} for model_id in (*cases, "probe-deadline")]
    draft = await logged_in.client.put(
        "/v1/settings/draft",
        json={
            "providers": [
                {"provider_id": "fake", "kind": "fake", "enabled": True},
                {
                    "provider_id": "fixture",
                    "first_response_seconds": 1,
                    "timeout_seconds": 2,
                    "kind": "openai_compatible",
                    "enabled": True,
                    "base_url": "http://stub.invalid/v1",
                    "models": models,
                },
                {
                    "provider_id": "capped",
                    "kind": "openai_compatible",
                    "enabled": True,
                    "base_url": "http://stub.invalid/v1",
                    "max_output_tokens": 32,
                    "models": models,
                },
            ],
            "profiles": [
                {"profile": "dialogue.fast", "provider_id": "fake", "model_id": "deterministic"}
            ],
            "test_mode": True,
        },
    )
    assert draft.status_code == 200
    for pid in ("fixture", "capped"):
        saved = await logged_in.client.put(
            f"/v1/settings/providers/{pid}/secret", json={"secret": secret}
        )
        assert saved.status_code == 200
    published = await logged_in.client.post(
        "/v1/settings/publish", json={"revision": draft.json()["revision"]}
    )
    assert published.status_code == 200, published.text
    calls = []

    cancelled = asyncio.Event()

    async def upstream(request: httpx.Request) -> httpx.Response:
        assert (
            request.method == "POST"
            and str(request.url) == "http://stub.invalid/v1/chat/completions"
        )
        assert request.headers["authorization"] == f"Bearer {secret}"
        payload = json.loads(request.content)
        model = payload["model"]
        calls.append((model, payload["max_tokens"]))
        err = {"error": {"code": "model_not_found", "message": f"do not echo {secret}"}}
        if model in {"auth", "denied", "bad-endpoint"}:
            return httpx.Response(
                {"auth": 401, "denied": 403, "bad-endpoint": 404}[model], text=secret
            )
        if model == "rate-limit":
            return httpx.Response(429, text=secret)
        if model == "unavailable-upstream":
            # A 5xx status is transient evidence, even if a broken gateway echoes this code.
            return httpx.Response(503, json=err)
        if model == "upstream-timeout":
            return httpx.Response(408, text=secret)
        if model == "read-timeout":
            raise httpx.ReadTimeout(secret, request=request)
        if model == "connection-refused":
            raise httpx.ConnectError(secret, request=request)
        if model == "probe-deadline":
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        if model == "unknown-model":
            return httpx.Response(404, json=err)
        events: list[dict] = [{"choices": [{"delta": {"reasoning_content": reasoning}}]}]
        if model == "stream-error":
            events.append(err)
        elif model != "no-finish":
            # Both visible and reasoning-only completions can finish at the cap.
            finish = "stop" if model == "empty" else "length"
            events.append(
                {
                    "choices": [
                        {
                            "delta": {"content": "Any answer" if model == "visible" else " "},
                            "finish_reason": finish,
                        }
                    ]
                }
            )
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, text=data + "data: [DONE]\n\n"
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(upstream), **kw)
    )
    for model_id, (status, detail) in cases.items():
        response = await logged_in.client.post(
            "/v1/settings/providers/fixture/model-probe",
            json={"model_id": model_id},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == status and body["ok"] is (status == "available"), body
        assert body["model_id"] == model_id and detail in body["detail"]
        assert secret not in response.text and reasoning not in response.text
    limited = await logged_in.client.post(
        "/v1/settings/providers/capped/model-probe", json={"model_id": "visible"}
    )
    assert limited.json()["status"] == "available"
    assert calls[-1][1] == 32
    deadline = await logged_in.client.post(
        "/v1/settings/providers/fixture/model-probe", json={"model_id": "probe-deadline"}
    )
    assert deadline.status_code == 200
    assert deadline.json()["ok"] is False and deadline.json()["status"] == "inconclusive"
    assert "模型探测超时" in deadline.json()["detail"] and cancelled.is_set()
    assert 950 <= deadline.json()["latency_ms"] < 2000
    assert [name for name, _ in calls] == [
        *cases,
        "visible",
        "probe-deadline",
    ]  # exactly one attempt
    assert all(4 < budget <= 512 for _, budget in calls[: len(cases)])
    assert reasoning not in caplog.text and secret not in caplog.text


async def test_specialized_probe_honors_global_and_provider_deadlines(logged_in, monkeypatch):
    from types import SimpleNamespace

    from ling.capabilities.voice_reply import VoiceReplyService
    from ling.models.openai_embedding import OpenAICompatibleEmbedding, OpenAICompatibleRerank
    from ling.models.siliconflow_asr import SiliconFlowAsr
    from ling.ports.speech import TtsChunk

    client = logged_in.client
    kinds = {"vec": "openai_embedding", "rank": "openai_rerank",
             "asr": "siliconflow_asr", "tts": "minimax_tts"}
    providers = [{"provider_id": "fake", "kind": "fake", "enabled": True}]
    for pid, kind in kinds.items():
        providers.append({
            "provider_id": pid, "kind": kind, "base_url": "https://fixture.invalid/v1",
            "enabled": True, "models": [{"model_id": "test"}],
        })
    providers.append({
        **providers[1], "provider_id": "longer", "request_mode": "custom",
        "first_response_seconds": 1, "timeout_seconds": 90,
    })
    draft = await client.put("/v1/settings/draft", json={
        "request_policy": {"first_response_seconds": 1, "timeout_seconds": 1},
        "providers": providers, "test_mode": True,
        "profiles": [{"profile": "dialogue.fast", "provider_id": "fake", "model_id": "deterministic"}],
    })
    assert draft.status_code == 200, draft.text
    for pid in (*kinds, "longer"):
        saved = await client.put(f"/v1/settings/providers/{pid}/secret", json={"secret": "test-fixture"})
        assert saved.is_success
    published = await client.post("/v1/settings/publish", json={"revision": draft.json()["revision"]})
    assert published.status_code == 200, published.text

    cancelled = []

    async def slow_call(*args, **kwargs):
        try:
            await asyncio.sleep(1.4)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        raise AssertionError("model call exceeded the published deadline")

    async def synthesize(*args, **kwargs):
        yield TtsChunk(0, b"partial")
        await slow_call()

    async def prepare(*args, **kwargs):
        return SimpleNamespace(provider_id="tts", model_id="test", voice=None,
                               provider=SimpleNamespace(synthesize=synthesize))

    monkeypatch.setattr(OpenAICompatibleEmbedding, "embed", slow_call)
    monkeypatch.setattr(OpenAICompatibleRerank, "rerank", slow_call)
    monkeypatch.setattr(SiliconFlowAsr, "transcribe", slow_call)
    monkeypatch.setattr(VoiceReplyService, "prepare", prepare)
    for count, pid in enumerate(kinds, 1):
        result = await client.post(f"/v1/settings/providers/{pid}/model-probe", json={"model_id": "test"})
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "inconclusive", result.text
        assert "超时" in result.json()["detail"]
        assert len(cancelled) == count

    # The published override survives both the global limit and the first-chunk
    # timer. Embeddings only report a result once the whole response arrives.
    async def complete(self, texts):
        assert self._timeout == 90
        await asyncio.sleep(1.2)
        return [[0.1] for _ in texts]

    monkeypatch.setattr(OpenAICompatibleEmbedding, "embed", complete)
    result = await client.post("/v1/settings/providers/longer/model-probe", json={"model_id": "test"})
    assert result.json()["status"] == "available", result.text
