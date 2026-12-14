"""Verify routing, published state and real request destinations together."""

import pytest

from tests.integration.test_life_model_routing import resolution, target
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


async def test_route_preview_pin_follow_release_and_concurrent_edit(logged_in):
    c = logged_in.client
    initial = await read(c)
    routing = {
        "default_model": target("same"),
        "scenes": {"message": target("message"), "realtime": target("call")},
        "groups": [{"endpoints": ["message:web", "message:wechat"], **target("together")}],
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
    assert route(preview, "message:wechat")["effective"] == target("together")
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
    for endpoints in ([], ["message:web"] * 2, ["message:invented"]):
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
