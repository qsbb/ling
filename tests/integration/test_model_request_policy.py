"""同一份模型策略从控制台预览、发布、旧修订升级到实际路由。"""

import pytest

from ling.config import get_settings
from ling.infra.db import session_scope
from ling.infra.security import SecretBox
from ling.settings.service import ConfigService, effective_from_payload, payload_from_effective
from tests.integration.test_speech_routes import read, save

pytestmark = pytest.mark.w0_web

DEFAULTS = {"timeout_seconds": 120, "first_response_seconds": 60,
            "daily_token_limit": None, "max_output_tokens": None}
POLICY = {"timeout_seconds": 155, "first_response_seconds": 12,
          "daily_token_limit": 4000, "max_output_tokens": 900}


def provider(view, name):
    return next(row for row in view["providers"] if row["provider_id"] == name)


def test_legacy_revision_preserves_explicit_caps_and_custom_waits():
    payload = {"providers": [
        {"provider_id": "common", "timeout_seconds": 60, "daily_token_limit": -1},
        {"provider_id": "limited", "timeout_seconds": 60, "max_output_tokens": 350, "daily_token_limit": 450},
        {"provider_id": "short", "timeout_seconds": 13},
        {"provider_id": "long", "timeout_seconds": 183},
    ]}
    for rev in (1, 2):
        cfg = effective_from_payload(payload, revision=rev, persona_default="ling", log_denials_default=True)
        common, limited, short, long = cfg.providers.values()
        assert (common.request_mode, common.first_response_seconds, common.timeout_seconds) == ("inherit", 60, 120)
        assert (limited.request_mode, limited.timeout_seconds) == ("custom", 120)
        assert (limited.max_output_effective(), limited.daily_limit_effective()) == (350, 450)
        assert (short.request_mode, short.first_response_seconds, short.timeout_seconds) == ("custom", 13, 13)
        assert (long.request_mode, long.first_response_seconds, long.timeout_seconds) == ("custom", 60, 183)
        payload = payload_from_effective(cfg)


def test_programmatic_overrides_round_trip_and_survive_global_settings():
    from ling.ports.config import EffectiveConfig, ProviderConfig, RequestPolicy

    cfg = EffectiveConfig(
        revision=1, request_policy=RequestPolicy(timeout_seconds=170, daily_token_limit=90),
        providers={
            "own": ProviderConfig("own", "fake", timeout_seconds=6, daily_token_limit=10),
            "shared": ProviderConfig("shared", "fake"),
        },
    )
    for current in (cfg, effective_from_payload(
        payload_from_effective(cfg), revision=2, persona_default="", log_denials_default=True,
    )):
        own, shared = current.providers.values()
        assert (own.timeout_seconds, own.first_response_seconds, own.daily_limit_effective()) == (6, 6, 10)
        assert (shared.timeout_seconds, shared.first_response_seconds, shared.daily_limit_effective()) == (170, 60, None)
        assert shared.global_policy.daily_limit_effective() == 90


async def test_inheritance_and_override_survive_publish_preview_draft_and_rollback(logged_in):
    client = logged_in.client
    initial = await read(client)
    assert initial["request_policy"] == DEFAULTS
    patch = {
        "request_policy": POLICY,
        "providers": [
            {"provider_id": "shared", "kind": "fake"},
            {"provider_id": "custom", "kind": "fake", "request_mode": "custom",
             "first_response_seconds": 10, "timeout_seconds": 21,
             "max_output_tokens": 2500, "daily_token_limit": 3200},
        ],
        "profiles": [{"profile": "memory.extract", "provider_id": "shared", "model_id": "paper"}],
    }
    preview = (await client.post("/v1/settings/resolve", json=patch)).json()
    assert preview["request_policy"] == POLICY
    assert provider(preview, "custom")["effective_max_output_tokens"] == 900
    assert provider(preview, "shared")["timeout_seconds"] == 155
    draft = (await client.put("/v1/settings/draft", json=patch)).json()
    assert draft["revision"] > initial["revision"]
    assert (await read(client))["request_policy"] == DEFAULTS
    published = await save(client, initial, **patch)
    assert published["request_policy"] == POLICY
    assert provider(published, "shared")["request_mode"] == "inherit"
    assert provider(published, "custom")["max_output_tokens"] == 2500
    conflict = await client.put("/v1/settings/models", json={
        "expected_revision": initial["revision"], "request_policy": DEFAULTS,
    })
    assert conflict.status_code == 409
    async with session_scope() as session:
        cfg = await ConfigService(session, SecretBox(get_settings())).effective()
    assert cfg.model_timeout("reflection") == 155
    assert cfg.providers["shared"].first_response_seconds == 12
    assert cfg.providers["custom"].max_output_effective() == 900
    assert cfg.providers["custom"].daily_limit_effective() == 3200
    changed = await save(
        client, published,
        request_policy={"timeout_seconds": 240, "max_output_tokens": None},
        providers=[{"provider_id": "custom", "enabled": True}],
    )
    assert changed["request_policy"] == dict(POLICY, timeout_seconds=240, max_output_tokens=None)
    assert provider(changed, "shared")["timeout_seconds"] == 240
    assert provider(changed, "custom")["timeout_seconds"] == 21
    assert provider(changed, "custom")["effective_max_output_tokens"] == 2500
    reset = await save(client, changed, providers=[{"provider_id": "custom", "request_mode": "inherit"}])
    assert provider(reset, "custom")["timeout_seconds"] == 240
    assert provider(reset, "custom")["daily_token_limit"] is None
    rollback = await client.post("/v1/settings/rollback", json={"to_revision": published["revision"]})
    assert rollback.status_code == 200
    restored = await read(client)
    assert restored["request_policy"] == POLICY
    assert provider(restored, "custom")["first_response_seconds"] == 10
    assert provider(restored, "custom")["timeout_seconds"] == 21


async def test_invalid_model_policy_rejected_in_both_preview_and_save(logged_in):
    client = logged_in.client
    old = await read(client)
    for options in [
        {"first_response_seconds": 0}, {"timeout_seconds": 601},
        {"first_response_seconds": 23, "timeout_seconds": 22},
        {"max_output_tokens": 0}, {"daily_token_limit": -2},
        {"max_output_tokens": 1.5}, {"first_response_seconds": True},
    ]:
        for patch in [
            {"request_policy": options},
            {"providers": [{"provider_id": "other", "request_mode": "custom", **options}]},
        ]:
            assert (await client.post("/v1/settings/resolve", json=patch)).status_code == 422
            r = await client.put("/v1/settings/models", json={"expected_revision": old["revision"], **patch})
            assert r.status_code == 422
    assert (await read(client))["revision"] == old["revision"]


async def test_shared_usage_covers_retired_providers_and_is_checked_before_fallback(logged_in):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ling.domains.media.watch import video_quota_denial
    from ling.ports.config import ProfileBinding
    from ling.ports.model import ChatMessageIn, ModelError, ModelErrorKind

    c = logged_in.client
    state = logged_in.app.state
    await save(c, await read(c), request_policy={"daily_token_limit": 10000}, providers=[
        {"provider_id": "fake", "request_mode": "custom", "daily_token_limit": 30},
        {"provider_id": "second", "kind": "fake"},
    ])
    async with session_scope() as session:
        cfg = await ConfigService(session, SecretBox(get_settings())).effective()
    cfg = replace(cfg, test_mode=True, profiles={
        "dialogue.fast": ProfileBinding("dialogue.fast", "fake", "basic", "second", "backup"),
        "perception.video": ProfileBinding("perception.video", "second", "basic"),
    })
    await state.quota.record("fake", 30)

    async def invoke():
        return [outcome async for _, outcome in state.router.stream(
            cfg, profile="dialogue.fast", messages=[ChatMessageIn(role="user", content="试一下")],
        )]

    first = (await invoke())[-1]
    assert first.fallback_used and first.target.provider_id == "second"
    before = (await c.get("/v1/settings/usage")).json()
    assert before["shared_daily_limit"] == 10000
    assert 30 < before["total_tokens"] < 10000
    await state.quota.record("retired", 10000 - before["total_tokens"], estimated=True)
    after = (await c.get("/v1/settings/usage")).json()
    assert "retired" not in after["usage"]
    assert after["total_tokens"] == 10000
    assert after["total_estimated"] is True
    with pytest.raises(ModelError) as exc:
        await invoke()
    assert exc.value.kind == ModelErrorKind.quota_exhausted
    assert exc.value.diagnostic_code == "global_quota_exhausted"
    reader = SimpleNamespace(effective=AsyncMock(return_value=cfg))
    reason = await video_quota_denial(config_reader=reader, quota=state.quota, profile="perception.video")
    assert "全局" in reason and "10000" in reason
    assert (await c.get("/v1/settings/usage")).json()["total_tokens"] == 10000


async def test_shared_accounting_outage_is_reported_without_dispatch_or_false_zero(logged_in, monkeypatch):
    from unittest.mock import AsyncMock

    c = logged_in.client
    state = logged_in.app.state
    await save(c, await read(c), request_policy={"daily_token_limit": 10000})
    async with session_scope() as session:
        cfg = await ConfigService(session, SecretBox(get_settings())).effective()
    monkeypatch.setattr(state.quota, "usage_today", AsyncMock(return_value=({}, None)))
    error = await state.router._quota_block(cfg.providers["fake"])
    assert error.diagnostic_code == "quota_unavailable"
    current = (await c.get("/v1/settings/usage")).json()
    assert current["total_tokens"] is None and current["total_estimated"] is None
