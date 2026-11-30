from __future__ import annotations

import json

import httpx
import pytest

from tests.integration.conftest import TestEnv


@pytest.mark.parametrize(("status", "state"), [(200, "ready"), (502, "uncertain")])
async def test_creative_uses_saved_model_and_persists_generation_outcome(
    logged_in: TestEnv, status: int, state: str,
) -> None:
    client = logged_in.client
    configured = await client.put("/v1/settings/draft", json={
        "test_mode": False,
        "providers": [{
            "provider_id": "studio", "kind": "openai_compatible",
            "base_url": "https://example.test/v1", "timeout_seconds": 12,
            "models": [{"model_id": "image-model"}],
        }],
        "profiles": [
            {"profile": profile, "provider_id": "studio", "model_id": "image-model"}
            for profile in ("dialogue.fast", "dialogue.group", "memory.extract")
        ],
    })
    assert configured.status_code == 200
    published = await client.post("/v1/settings/publish", json={"revision": configured.json()["revision"]})
    assert published.status_code == 200, published.text

    requests: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"data": [{"url": "https://example.test/image.png"}]})

    logged_in.app.state.creative_image_transport = httpx.MockTransport(upstream)
    outfit = await client.put("/v1/world/wardrobe/one", json={
        "name": "轻便外套", "description_zh": "亚麻外套", "prompt_tags_en": "linen coat",
    })
    assert outfit.status_code == 200, outfit.text
    made = await client.post("/v1/world/creative", json={
        "kind": "creative_sketch", "caption": "散步", "image_prompt": "a quiet street",
    })
    draft_id = made.json()["draft"]["draft_id"]
    path = f"/v1/world/creative/{draft_id}/generate"
    body = {"targets": [{"provider_id": "studio", "model_id": "image-model"}]}
    response = await client.post(path, json=body)
    assert response.status_code == 200, response.text
    draft = response.json()["draft"]
    assert draft["generation_state"] == state
    assert (await client.post(path, json=body)).status_code == 409
    request, = requests
    assert request.url.path == "/v1/images/generations"
    assert "linen coat" in json.loads(request.content)["prompt"]
    assert (draft["image_url"] is not None) == (status == 200)
