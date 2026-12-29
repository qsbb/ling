"""Exercise the published profile through the same entry as the settings console."""

import pytest
from sqlalchemy import select

from ling.config import get_settings
from ling.infra.db import session_scope
from ling.infra.models import ConfigRevision
from ling.infra.security import SecretBox
from ling.kernel.reflection import ReflectionFailure, request_reflection
from ling.models.call_evidence import collect_calls
from ling.settings.service import ConfigService
from tests.integration.test_life_model_routing import resolution, target
from tests.integration.test_speech_routes import read, save
from tests.unit.test_chain_model_routing import _router

pytestmark = pytest.mark.w0_web


async def _request(expected, *, mode):
    async with session_scope() as session:
        current = await ConfigService(session, SecretBox(get_settings())).effective()
    assert current.reflection_mode == mode
    calls = []
    router = _router(calls, primary_ok=True)
    if expected:
        with collect_calls("reflection") as evidence:
            await request_reflection(router, current, prompt="回想", observation={})
        row, = evidence.rows
        assert row[1]["profile"] == "reflection"
        attempt, = row[1]["attempts"]
        assert attempt["estimated"] and attempt["tokens"] > 0
        assert "回想" not in str(row)
        assert calls == [("reflection", expected, False)]
    else:
        with pytest.raises(ReflectionFailure, match=mode):
            await request_reflection(router, current, prompt="回想", observation={})
        assert not calls


async def test_default_timeout_and_saved_override_reach_the_selected_model(logged_in):
    client = logged_in.client
    current = await read(client)
    profile = {"profile": "memory.extract", "provider_id": "writer", "model_id": "paper"}
    for patch, seconds in [
        ({"kind": "fake", "enabled": True}, 120),
        ({"timeout_seconds": 95}, 95),
        ({"enabled": True}, 95),
        ({"timeout_seconds": 7}, 7),
    ]:
        current = await save(client, current, providers=[{"provider_id": "writer", **patch}], profiles=[profile])
        saved = next(item for item in current["providers"] if item["provider_id"] == "writer")
        assert saved["timeout_seconds"] == seconds
        async with session_scope() as session:
            cfg = await ConfigService(session, SecretBox(get_settings())).effective()
        dispatched = []
        await request_reflection(
            _router([], primary_ok=True, on_request=dispatched.append), cfg, prompt="回想", observation={},
        )
        [request] = dispatched
        assert request.timeout_seconds == cfg.model_timeout("reflection") == seconds


async def test_route_after_publish_inherit_disable_change_parent_restore_and_rollback(logged_in):
    c = logged_in.client
    initial = await read(c)
    assert "reflection" in initial["known_profiles"]
    assert "reflection" not in initial["reserved_profiles"]
    assert initial["model_routing"]["reflection_daily_limit"] == 0
    base = await save(c, initial, profiles=[{"profile": "memory.extract", **target("memory")}])
    assert resolution(base, "reflection")["follows"] == "memory.extract"
    await _request("memory", mode="follow")

    own = {"profile": "reflection", "mode": "fixed", **target("reflect")}
    draft = (await c.put("/v1/settings/draft", json={"profiles": [own]})).json()
    assert draft["revision"] > base["revision"]
    await _request("memory", mode="follow")

    patch = {"profiles": [own], "model_routing": {"reflection_daily_limit": 3}}
    preview = (await c.post("/v1/settings/resolve", json=patch)).json()
    assert resolution(preview, "reflection")["effective"] == target("reflect")
    assert preview["model_routing"]["reflection_daily_limit"] == 3
    assigned = await save(c, base, **patch)
    assert assigned["profile_resolutions"] == preview["profile_resolutions"]
    await _request("reflect", mode="explicit")
    changed = await save(
        c, assigned, profiles=[{"profile": "memory.extract", **target("new")}],
        model_routing={"default_model": target("default")},
    )
    assert changed["model_routing"]["reflection_daily_limit"] == 3
    assert resolution(changed, "memory.extract")["effective"] == target("new")
    await _request("reflect", mode="explicit")

    disabled = await save(c, changed, profiles=[{"profile": "reflection", "enabled": False}])
    assert not resolution(disabled, "reflection")["enabled"]
    assert resolution(disabled, "memory.extract")["effective"] == target("new")
    await _request(None, mode="disabled")
    restore = {"profile": "reflection", "mode": "slot", **target("old"),
               "fallback_provider_id": "old", "fallback_model_id": "backup"}
    following = await save(c, disabled, profiles=[restore], model_routing={"reflection_daily_limit": 0})
    binding = next(b for b in following["profiles"] if b["profile"] == "reflection")
    assert binding["provider_id"] == binding["model_id"] == ""
    assert binding["fallback_provider_id"] is binding["fallback_model_id"] is None
    await _request("new", mode="follow")
    assert following["model_routing"]["reflection_daily_limit"] == 0
    assert following["model_routing"]["default_model"] == target("default")
    rollback = await c.post("/v1/settings/rollback", json={"to_revision": disabled["revision"]})
    assert rollback.status_code == 200
    await _request(None, mode="disabled")
    rollback = await c.post("/v1/settings/rollback", json={"to_revision": assigned["revision"]})
    assert rollback.status_code == 200
    await _request("reflect", mode="explicit")


async def test_unusable_parent_and_explicit_role_do_not_borrow_another_connection(logged_in):
    c = logged_in.client
    current = await read(c)
    for parent in [
        {"profile": "memory.extract", "mode": "slot"},
        {"profile": "memory.extract", "mode": "slot", "enabled": False},
    ]:
        current = await save(c, current, profiles=[parent])
        assert resolution(current, "dialogue.fast")["effective"]
        assert resolution(current, "reflection")["enabled"]
        assert resolution(current, "reflection")["effective"] is None
        await _request(None, mode="unavailable")
    current = await save(c, current, profiles=[{"profile": "reflection", **target("explicit")}])
    await _request("explicit", mode="explicit")
    for bad in [
        {"profiles": [{"profile": "reflection", "mode": "default"}],
         "model_routing": {"default_model": target("default")}},
        {"profiles": [{"profile": "reflection", **target("a"), "fallback_provider_id": "fake",
                       "fallback_model_id": "b"}]},
        *({"model_routing": {"reflection_daily_limit": value}} for value in (-1, False, 1.1)),
    ]:
        result = await c.put("/v1/settings/models", json={"expected_revision": current["revision"], **bad})
        assert result.status_code == 422, result.text
    await _request("explicit", mode="explicit")


@pytest.mark.parametrize("provider", ["fake", "missing"])
async def test_old_draft_is_quarantined_until_explicit_setup(logged_in, provider):
    c = logged_in.client
    draft = (await c.put("/v1/settings/draft", json={
        "profiles": [{"profile": "memory.extract", **target("parent")}],
    })).json()
    async with session_scope() as session:
        row = await session.scalar(select(ConfigRevision).filter_by(revision=draft["revision"]))
        old = {"profile": "reflection", "provider_id": provider, "model_id": "old"}
        row.payload = {**row.payload, "profiles": [*row.payload["profiles"], old]}

    response = await c.post("/v1/settings/publish", json={"revision": draft["revision"]})
    assert response.status_code == 200, response.text
    current = await read(c)
    assert "预留" in resolution(current, "reflection")["reason"]
    assert resolution(current, "memory.extract")["effective"] == target("parent")
    await _request(None, mode="disabled")
    current = await save(c, current, log_access_denials=False)
    assert "预留" in resolution(current, "reflection")["reason"]
    await _request(None, mode="disabled")
    await save(c, current, profiles=[{"profile": "reflection", "mode": "fixed", **target("new")}])
    await _request("new", mode="explicit")
