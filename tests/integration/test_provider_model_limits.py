"""模型参数随修订保存。旧客户端、取消覆盖和移出清单有不同语义。"""

import pytest

from tests.integration.test_life_model_routing import publish, resolution, target
from tests.integration.test_speech_routes import read, save

pytestmark = pytest.mark.w0_web


def provider(view, pid="fake"):
    return next(row for row in view["providers"] if row["provider_id"] == pid)


def models(view, pid="fake"):
    return {row["model_id"]: row for row in provider(view, pid)["models"]}


async def test_model_overrides_survive_older_client_reorder_clear_and_rollback(logged_in):
    client = logged_in.client
    patch = {"providers": [
        {"provider_id": "fake", "max_output_tokens": 4096, "models": [
            {"model_id": "same", "context_window_tokens": 16384, "max_output_tokens": 8192},
            {"model_id": "fixed", "max_output_tokens": 4096, "enabled": False},
            {"model_id": "automatic", "note": "32K", "context_window_tokens": 2048},
        ]},
        {"provider_id": "other", "kind": "openai_compatible", "base_url": "https://other.test",
         "models": [{"model_id": "same", "context_window_tokens": 512, "max_output_tokens": 96}]},
    ]}
    base = await read(client)
    preview = (await client.post("/v1/settings/resolve", json=patch)).json()
    assert (await read(client))["revisions"] == base["revisions"]
    assert set(provider(preview)) == {
        "provider_id", "models", "request_mode", "timeout_seconds", "first_response_seconds",
        "max_output_tokens", "effective_max_output_tokens", "daily_token_limit",
    }
    assert provider(preview)["request_mode"] == "custom"
    assert provider(preview)["effective_max_output_tokens"] == 4096
    assert provider(preview)["max_output_tokens"] == 4096
    assert models(preview)["same"]["max_output_tokens"] == 8192
    assert models(preview)["same"]["context_window_tokens"] == 16384
    assert models(preview, "other")["same"]["max_output_tokens"] == 96
    assert models(preview, "other")["same"]["context_window_tokens"] == 512
    saved = await save(client, base, **patch)
    assert models(saved) == models(preview)
    assert models(saved, "other") == models(preview, "other")

    # 旧控制台带回列表但不了解新字段。传回顺序变化，且两个供应商有同名型号。
    old = await publish(client, {"providers": [{
        "provider_id": "fake", "max_output_tokens": 32768,
        "models": [{"model_id": name} for name in ("automatic", "same", "fixed")],
    }]})
    assert models(old) == models(saved)
    assert provider(old)["max_output_tokens"] == 32768
    assert models(old)["fixed"]["max_output_tokens"] == 4096
    assert models(old)["fixed"]["enabled"] is False
    assert models(old)["automatic"].get("max_output_tokens") is None
    assert models(old)["automatic"]["context_window_tokens"] == 2048

    cleared = await save(client, old, providers=[{"provider_id": "fake", "models": [
        {"model_id": "same", "context_window_tokens": None},
        {"model_id": "fixed", "max_output_tokens": None},
        {"model_id": "automatic", "max_output_tokens": 1024},
    ]}])
    assert models(cleared)["same"].get("context_window_tokens") is None
    assert models(cleared)["same"]["max_output_tokens"] == 8192
    assert models(cleared)["fixed"].get("max_output_tokens") is None
    assert models(cleared)["fixed"]["enabled"] is False
    assert models(cleared)["automatic"]["context_window_tokens"] == 2048
    assert models(cleared, "other") == models(saved, "other")
    result = await client.post("/v1/settings/rollback", json={"to_revision": saved["revision"]})
    assert result.status_code == 200, result.text
    assert provider(await read(client)) == provider(saved)


async def test_validate_merged_limits_on_both_preview_and_save(logged_in):
    client = logged_in.client
    base = await save(client, await read(client), providers=[{
        "provider_id": "fake", "max_output_tokens": 128,
        "models": [{"model_id": "m", "context_window_tokens": 512, "max_output_tokens": 256}],
    }])
    for field in ("context_window_tokens", "max_output_tokens"):
        invalid = [True, False, 0, -1, 1.2, 2.0, "4"]
        if field == "context_window_tokens":
            invalid.append(1)
        for value in invalid:
            body = {"providers": [{"provider_id": "fake", "models": [{"model_id": "new", field: value}]}]}
            preview = await client.post("/v1/settings/resolve", json=body)
            result = await client.put(
                "/v1/settings/models", json={"expected_revision": base["revision"], **body},
            )
            assert preview.status_code == result.status_code == 422, (field, value)

    # 只发一项时，另一项从旧修订继承。供应商更低的上限不能掩盖配置错误。
    for change in (
        {"context_window_tokens": 256}, {"max_output_tokens": 512}, {"max_output_tokens": 513},
    ):
        body = {"providers": [{"provider_id": "fake", "models": [{"model_id": "m", **change}]}]}
        preview = await client.post("/v1/settings/resolve", json=body)
        result = await client.put(
            "/v1/settings/models", json={"expected_revision": base["revision"], **body},
        )
        for response in (preview, result):
            assert response.status_code == 422, response.text
            assert response.json()["error"]["field"] == "providers.fake.models[0].max_output_tokens"
    assert (await read(client))["revisions"] == base["revisions"]
    saved = await save(client, base, providers=[{"provider_id": "fake", "models": [
        {"model_id": "m", "max_output_tokens": 511},
        {"model_id": "small", "context_window_tokens": 2, "max_output_tokens": 1},
    ]}])
    assert models(saved)["m"]["max_output_tokens"] == 511
    assert models(saved)["small"]["max_output_tokens"] == 1


async def test_specialized_models_require_clearing_generation_overrides(logged_in):
    client = logged_in.client
    base = await save(client, await read(client), providers=[{
        "provider_id": "alt", "kind": "openai_compatible", "base_url": "https://models.test",
        "models": [{"model_id": "x", "context_window_tokens": 256}],
    }])
    for kind in ("openai_embedding", "siliconflow_rerank", "siliconflow_asr", "minimax_tts"):
        patch = {"provider_id": "alt", "kind": kind}
        for overrides in ({}, {"context_window_tokens": None, "max_output_tokens": 32}):
            body = {"providers": [{**patch, "models": [{"model_id": "x", **overrides}]}]}
            response = await client.put(
                "/v1/settings/models", json={"expected_revision": base["revision"], **body},
            )
            assert response.status_code == 422 and "生成模型" in response.text
    assert (await read(client))["revisions"] == base["revisions"]
    saved = await save(client, base, providers=[{
        "provider_id": "alt", "kind": "openai_embedding",
        "models": [{"model_id": "x", "context_window_tokens": None, "enabled": False}],
    }])
    assert models(saved, "alt")["x"] == {"model_id": "x", "enabled": False, "note": ""}


async def test_disabled_models_keep_limits_and_bindings_until_reassigned(logged_in):
    client = logged_in.client
    selection = {"profile": "life.plan", "mode": "fixed", **target("same")}
    assigned = await save(client, await read(client), profiles=[selection], providers=[
        {"provider_id": "fake", "models": [
            {"model_id": "same", "max_output_tokens": 48}, {"model_id": "another"},
        ]},
        {"provider_id": "other", "models": [{"model_id": "same"}]},
    ])
    assert resolution(assigned, "life.plan")["effective"] == target("same")
    patch = {"providers": [
        {"provider_id": "fake", "models": [
            {"model_id": "same", "enabled": False}, {"model_id": "another"},
        ]},
        {"provider_id": "other", "models": []},
    ]}
    preview = (await client.post("/v1/settings/resolve", json=patch)).json()
    assert resolution(preview, "life.plan")["effective"] is None
    off = await save(client, assigned, **patch)
    paused = await save(client, off, providers=[{"provider_id": "fake", "enabled": False}])
    resumed = await save(client, paused, providers=[{"provider_id": "fake", "enabled": True}])
    assert provider(resumed, "other")["models"] == []
    assert models(resumed)["another"]["enabled"] is True
    assert models(resumed)["same"]["enabled"] is False
    assert models(resumed)["same"]["max_output_tokens"] == 48
    assert resolution(resumed, "life.plan")["requested"] == target("same")
    assert resolution(resumed, "life.plan")["effective"] is None
    # 引导配置中的 deterministic 一直未登记。新增、删除其他型号不能拦住旧引用。
    assert resolution(resumed, "dialogue.fast")["effective"] == target("deterministic")
    without = [{"provider_id": "fake", "models": [{"model_id": "another"}]}]
    draft = await client.put("/v1/settings/draft", json={"providers": without})
    assert draft.status_code == 422 and "解除绑定" in draft.text
    moved = await save(client, resumed, providers=without, profiles=[{**selection, "model_id": "another"}])
    assert list(models(moved)) == ["another"]
    assert resolution(moved, "life.plan")["effective"] == target("another")


async def test_removal_checks_default_and_all_primary_and_backup_references(logged_in):
    client = logged_in.client
    names = ("default", "default-alt", "role", "backup", "scene", "scene-alt", "group", "group-alt", "slot")

    def choice(name, alt):
        return {**target(name), "fallback_provider_id": "fake", "fallback_model_id": alt}

    legacy = await publish(client, {"slots": [{"slot": "fast", **target("slot")}]})
    base = await save(client, legacy, providers=[{
        "provider_id": "fake", "models": [{"model_id": name} for name in names],
    }], profiles=[{"profile": "life.plan", "mode": "fixed", **choice("role", "backup")}],
        model_routing={
            "default_model": choice("default", "default-alt"),
            "scenes": {"message": choice("scene", "scene-alt")},
            "groups": [{"endpoints": ["message:web"], **choice("group", "group-alt")}],
        })
    for name in names:
        patch = {"providers": [{
            "provider_id": "fake", "models": [{"model_id": n} for n in names if n != name],
        }]}
        preview = await client.post("/v1/settings/resolve", json=patch)
        result = await client.put(
            "/v1/settings/models", json={"expected_revision": base["revision"], **patch},
        )
        for response in (preview, result):
            assert response.status_code == 422, (name, response.text)
            assert f"fake · {name}」仍有分配" in response.text
    assert (await read(client))["revisions"] == base["revisions"]
    # 旧修订本就没有型号清单，显式回滚应恢复完整的旧版行为。
    result = await client.post("/v1/settings/rollback", json={"to_revision": legacy["revision"]})
    assert result.status_code == 200
    assert models(await read(client)) == {}


async def test_legacy_draft_cannot_drop_a_limit_registered_before_publication(logged_in):
    client = logged_in.client
    # 引导修订已使用 deterministic，但旧草稿还不了解这个型号的参数。
    legacy = await client.put("/v1/settings/draft", json={"log_access_denials": False})
    assert legacy.status_code == 200
    active = await save(client, await read(client), providers=[{
        "provider_id": "fake", "models": [{"model_id": "deterministic", "max_output_tokens": 128}],
    }])
    response = await client.post("/v1/settings/publish", json={"revision": legacy.json()["revision"]})
    assert response.status_code == 422 and "解除绑定" in response.text
    restored = await read(client)
    assert restored["revision"] == active["revision"]
    assert models(restored)["deterministic"]["max_output_tokens"] == 128
