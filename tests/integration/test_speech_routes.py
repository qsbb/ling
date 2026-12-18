"""Verify routing, published state and real request destinations together."""

import pytest

from tests.integration.test_life_model_routing import resolution, target
from tests.integration.test_tools_turn_wiring import _web_reply
from tests.integration.test_tools_turn_wiring import endpoint as endpoint
from tests.test_economical_interaction import _configure

pytestmark = pytest.mark.w0_web


async def read(client):
    return (await client.get("/v1/settings/config")).json()


def route(data, key):
    return next(e for e in data["speech_endpoints"] if e["key"] == key)


async def save(client, base, **changes):
    result = await client.put("/v1/settings/models", json={"expected_revision": base["revision"], **changes})
    assert result.status_code == 200, result.text
    view = await read(client)
    assert view["revision"] == result.json()["published_revision"] > base["revision"]
    return view


async def test_default_api_address_does_not_claim_an_installed_account(logged_in, monkeypatch):
    from ling.ports.model_routing import speech_registrations
    for field in speech_registrations()["message", "onebot"].default_evidence:
        monkeypatch.delenv(field, raising=False)
    endpoint = "message:onebot:default"
    assert route(await read(logged_in.client), endpoint)["state"] == "unconnected"
    # An explicitly supplied endpoint and an implicit fallback can have identical values.
    monkeypatch.setenv("LING_ONEBOT_API_BASE", "http://127.0.0.1:5700")
    assert route(await read(logged_in.client), endpoint)["state"] == "available"
    monkeypatch.delenv("LING_ONEBOT_API_BASE")
    monkeypatch.setenv("LING_ONEBOT_SELF_ID", "100200300")
    assert route(await read(logged_in.client), endpoint)["state"] == "available"


async def test_route_preview_pin_follow_release_and_concurrent_edit(logged_in):
    c = logged_in.client
    initial = await read(c)
    routing = {
        "default_model": target("same"),
        "scenes": {"message": target("message"), "realtime": target("call")},
        "groups": [{"endpoints": ["message:web", "realtime:embodiment"], **target("together")}],
    }
    changes = {
        "model_routing": routing,
        "profiles": [
            {"profile": "dialogue.fast", "mode": "default"},
            {"profile": "life.action", "mode": "fixed", **target("same")},
            {"profile": "dialogue.group", "mode": "action"},
        ],
    }
    preview = (await c.post("/v1/settings/resolve", json=changes)).json()
    assert route(preview, "message:web")["source"] == "group"
    assert route(preview, "realtime:embodiment")["effective"] == target("together")
    wechat = route(preview, "message:wechat")
    assert wechat["state"] == "unconnected" and not wechat["available"]
    assert wechat["effective"] is None and "资质" in wechat["reason"]
    assert route(preview, "realtime:web")["effective"] == target("call")
    assert (await read(c))["revision"] == initial["revision"]
    first = await save(c, initial, **changes)
    assert first["speech_endpoints"] == preview["speech_endpoints"]
    stale = await c.put("/v1/settings/models", json={"expected_revision": initial["revision"], **changes})
    assert stale.status_code == 409
    routing.update(default_model=target("new"), groups=[], scenes={"message": target("latest")})
    second = await save(c, first, model_routing=routing)
    assert route(second, "message:web")["effective"] == target("latest")
    assert route(second, "realtime:web")["effective"] == target("new")
    assert resolution(second, "dialogue.fast")["effective"] == target("new")
    assert resolution(second, "dialogue.group")["effective"] == target("same")
    assert resolution(second, "life.action")["effective"] == target("same")
    paused = await save(c, second, model_routing={**routing, "paused": True})
    assert all(e["effective"] is None for e in paused["speech_endpoints"])
    assert resolution(paused, "life.action")["effective"] == target("same")
    unrelated = await save(c, paused, log_access_denials=False)
    assert unrelated["model_routing"] == paused["model_routing"]
    restored = await save(c, unrelated, model_routing=routing)
    assert restored["speech_endpoints"] == second["speech_endpoints"]


async def test_reject_unknown_invalid_or_duplicate_group_without_partial_write(logged_in):
    c = logged_in.client
    initial = await read(c)
    for endpoints in ([], ["message:web"] * 2, ["message:invented"], ["message:wechat"]):
        data = {"groups": [{**target("bad"), "endpoints": endpoints}]}
        response = await c.put("/v1/settings/models", json={
            "expected_revision": initial["revision"], "model_routing": data, "log_access_denials": False,
        })
        assert response.status_code == 422
    result = await c.put("/v1/settings/models", json={
        "expected_revision": initial["revision"], "model_routing": {"default_model": target("text")},
        "profiles": [{"profile": "memory.embed", "mode": "default"}],
    })
    assert result.status_code == 422
    after = await read(c)
    assert after["revisions"] == initial["revisions"]
    assert after["log_access_denials"] == initial["log_access_denials"]


async def test_default_backup_preview_publish_web_retry_and_clear(logged_in, monkeypatch, endpoint):
    await _configure(logged_in, monkeypatch)
    c = logged_in.client
    initial = await read(c)
    main = {"provider_id": "fixture", "model_id": "fixture-chat"}
    pair = {**main, "fallback_provider_id": "standby", "fallback_model_id": "fixture-chat"}
    changes = {
        "model_routing": {"default_model": pair},
        "profiles": [{"profile": role, "mode": "default"} for role in ("dialogue.fast", "life.action")],
        "providers": [{"provider_id": "standby", "kind": "openai_compatible",
                       "base_url": "https://backup.example.test/v1", "models": [{"model_id": "fixture-chat"}]}],
    }
    preview = await c.post("/v1/settings/resolve", json=changes)
    assert preview.status_code == 200, preview.text
    assert preview.json()["model_routing"]["default_model"] == pair
    assert (await read(c))["revision"] == initial["revision"]
    saved = await save(c, initial, **changes)
    assert saved["model_routing"]["default_model"] == pair
    assert route(saved, "message:web")["effective"] == main
    assert not any("尚未分配" in issue["message"] and "standby" in issue["message"]
                   for issue in saved["revisions"][0]["validation_errors"])
    endpoint.fail_request = 1
    endpoint.script = [({}, "stop"), ({"content": "听到了。"}, "stop"), ({"content": "还在呢。"}, "stop")]
    assert await _web_reply(logged_in, text="在吗？") == "听到了。"
    row, = (await c.get("/v1/logs/model-calls")).json()["items"]
    assert [(a["provider_id"], a["fallback"]) for a in row["attempts"] if a["called"]] == [
        ("fixture", False), ("standby", True),
    ]
    assert await _web_reply(logged_in, text="还在吗？") == "还在呢。"
    assert len(endpoint.requests) == 3
    latest = (await c.get("/v1/logs/model-calls")).json()["items"][0]
    assert [a["provider_id"] for a in latest["attempts"] if a["called"]] == ["fixture"]
    cleared = await save(c, saved, model_routing={"default_model": main})
    assert cleared["model_routing"]["default_model"] == main
    assert cleared["profiles"] == saved["profiles"]


async def test_default_backup_rejects_invalid_pairs_without_publishing(logged_in):
    c = logged_in.client
    pair = {**target("main"), "fallback_provider_id": "other", "fallback_model_id": "off"}
    scoped = await save(c, await read(c), model_routing={"scenes": {"message": pair}},
                        providers=[{"provider_id": "other", "models": [{"model_id": "off"}]}])
    # 已经停用的场景备用仍可保留原绑定，但不能借此把它新增为默认备用。
    initial = await save(c, scoped, providers=[{"provider_id": "other", "models": [
        {"model_id": "off", "enabled": False},
    ]}])
    for backup in [
        {"fallback_provider_id": "fake"},
        {"fallback_model_id": "other"},
        {"fallback_provider_id": "fake", "fallback_model_id": "main"},
        {"fallback_provider_id": "missing", "fallback_model_id": "main"},
        {"fallback_provider_id": "other", "fallback_model_id": "off"},
    ]:
        response = await c.put("/v1/settings/models", json={
            "expected_revision": initial["revision"],
            "model_routing": {**initial["model_routing"], "default_model": {**target("main"), **backup}},
        })
        assert response.status_code == 422, response.text
    assert (await read(c))["revisions"] == initial["revisions"]


@pytest.mark.parametrize(("voice", "model"), [(False, "typed"), (True, "call")])
async def test_ordinary_and_call_separate_private_decision(logged_in, monkeypatch, endpoint, voice, model):
    await _configure(logged_in, monkeypatch)
    c = logged_in.client
    await save(c, await read(c), model_routing={"scenes": {
        "message": {"provider_id": "fixture", "model_id": "typed"},
        "realtime": {"provider_id": "fixture", "model_id": "call"},
    }})
    session = (await c.post("/v1/sessions", json={"title": "网页会话"})).json()["session_id"]
    endpoint.script = [({"content": '{"respond":true}'}, "stop"), ({"content": "在呢。"}, "stop")]
    response = await c.post(f"/v1/sessions/{session}/turns", json={
        "text": "想聊聊吗？", "client_turn_id": "route-web", "voice_call": voice,
    })
    assert response.status_code == 200, response.text
    assert [r["model"] for r in endpoint.requests] == ["fixture-chat", model]


async def test_instance_routes_and_disabled_connection(logged_in):
    from ling.infra.db import session_scope
    from ling.settings.connector_instances import ConnectorInstanceService

    c = logged_in.client
    for kind, name in (("live-features/bilibili", "video"), ("custom-connectors", "radio")):
        response = await c.put(f"/v1/settings/{kind}/{name}", json={"display_name": name, "room_id": name})
        assert response.status_code == 200
    async with session_scope() as db:
        await ConnectorInstanceService(db).create(scope="onebot", instance_id="desk", display_name="工作")
    current = await save(c, await read(c), model_routing={
        "default_model": target("shared"),
        "scenes": {"live": target("stage")},
        "groups": [{"endpoints": ["live:custom_http:video", "message:onebot:desk"], **target("custom")}],
    }, profiles=[
        {"profile": "life.plan", "mode": "default"},
        {"profile": "life.action", "mode": "fixed", **target("decision")},
    ])
    assert "follows" not in resolution(current, "life.plan")
    assert "follows" not in resolution(current, "life.action")
    assert route(current, "live:custom_http:video")["effective"] == target("custom")
    assert route(current, "live:custom_http:radio")["effective"] == target("stage")
    assert route(current, "message:onebot:desk")["available"]
    async with session_scope() as db:
        await ConnectorInstanceService(db).set_enabled(scope="onebot", instance_id="desk", enabled=False)
    item = route(await read(c), "message:onebot:desk")
    assert not item["available"] and item["reason"] and not item["effective"]


def test_unknown_qq_does_not_borrow_default_connection():
    from types import SimpleNamespace

    from ling.ports.config import EffectiveConfig

    cfg = EffectiveConfig(1)
    legacy = SimpleNamespace(channel="onebot", origin_status="unknown", origin_instance_id=None)
    assert cfg.for_window(legacy).speech_endpoint == ""
    assert cfg.for_window(legacy, ("onebot", "desk")).speech_endpoint == "message:onebot:desk"
    assert cfg.for_window(legacy, ("qqbot", "desk")).speech_endpoint == ""


async def test_discover_registered_connector_and_do_not_reuse_deleted_group(logged_in, monkeypatch, tmp_path):
    from ling.infra.db import session_scope
    from ling.infra.models import Window
    from ling.models.registry import ProviderRegistry, bootstrap_config
    from ling.models.router import ModelRouter
    from ling.ports import model_routing as routing
    from ling.ports.model import ChatMessageIn
    from ling.settings.connector_instances import ConnectorInstanceService

    manifest = tmp_path / "third" / "speech.json"
    manifest.parent.mkdir()
    manifest.write_text(
        '[{"scope":"third","label":"新平台","scene":"message","instances":true},'
        '{"scope":"third","label":"新平台通话","scene":"realtime","instances":true}]'
    )
    # 只替换发现路径，不直接注入路由表。其余用例继续使用原有安装包。
    from functools import cache
    monkeypatch.setattr(routing, "files", lambda _: tmp_path)
    monkeypatch.setattr(routing, "speech_registrations", cache(routing.speech_registrations.__wrapped__))
    import ling.settings.speech_catalog as catalog
    monkeypatch.setattr(catalog, "speech_registrations", routing.speech_registrations)
    c = logged_in.client
    async with session_scope() as db:
        service = ConnectorInstanceService(db)
        await service.create(scope="third", instance_id="old", display_name="工作")
    data = {
        "scenes": {"message": target("typed"), "realtime": target("voice")},
        "groups": [{"endpoints": ["message:third:old"], **target("exact")}],
    }
    preview = (await c.post("/v1/settings/resolve", json={"model_routing": data})).json()
    first = await save(c, await read(c), model_routing=data)
    assert first["speech_endpoints"] == preview["speech_endpoints"]
    assert route(first, "realtime:third:old")["effective"] == target("voice")
    assert route(first, "message:third:old")["effective"] == target("exact")
    async with session_scope() as db:
        service = ConnectorInstanceService(db)
        await service.soft_delete(scope="third", instance_id="old")
        await service.create(scope="third", instance_id="new", display_name="工作")
    after = await read(c)
    assert route(after, "message:third:old")["state"] == "deleted"
    assert route(after, "message:third:new")["effective"] == target("typed")
    from dataclasses import replace
    config = replace(bootstrap_config(), model_routing=routing.ModelRouting.model_validate(after["model_routing"]))
    router = ModelRouter(ProviderRegistry(lambda _: None))
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import runtime_window_snapshot_in_session
    async with session_scope() as db:
        db.add(Window(id="third-window", actor_id="demo", persona_id="ling", subject_id="user",
                      channel="third", origin_status="known", origin_scope="third", origin_instance_id="new"))
    async with session_scope() as db:
        window = await db.get(Window, "third-window")
        snapshot = await runtime_window_snapshot_in_session(
            db, ConfigService(db, logged_in.app.state.secret_box, test_mode_default=True), window.id,
        )
        assert (snapshot.instance_scope, snapshot.instance_id) == ("third", "new")
        assert snapshot.config.model_routing == config.model_routing
        config = snapshot.config
    view = config.for_window(window)
    assert view.speech_endpoint == "message:third:new"
    observed = [
        outcome.target.model_id async for _, outcome in router.stream(
            view, profile="dialogue.fast", messages=[ChatMessageIn(role="user", content="hi")],
        )
    ]
    assert set(observed) == {"typed"}
    window.origin_status = "unknown"
    assert not config.for_window(window).speech_endpoint
