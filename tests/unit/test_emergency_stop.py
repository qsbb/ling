"""急停状态持久化、管理接口与真实协调器接线。"""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from ling.api import deps
from ling.app import create_app
from ling.capabilities.tools import CLOCK_NOW_TOOL_ID, build_default_registry
from ling.config import Settings
from ling.kernel import turn
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from ling.models.router import ModelRouter
from ling.ports.config import EffectiveConfig, ProfileBinding, ProviderConfig
from ling.ports.model import ToolCall

PATH = "/v1/tools/emergency-stop"
WINDOW = "win_" + "1" * 24
OTHER = "win_as_" + "2" * 24
OWNER = {"Authorization": "Bearer owner"}


@pytest.mark.parametrize("persistent", [True, False])
def test_permit_does_not_revalidate_old_actions_after_stop(tmp_path, persistent):
    path = tmp_path / EMERGENCY_STOP_FILENAME if persistent else None
    registry = EmergencyStopRegistry(path)
    reader = EmergencyStopRegistry(path) if persistent else registry
    one, two = reader.permit(WINDOW), reader.permit(OTHER)
    assert one is not None and two is not None
    registry.activate(WINDOW)
    assert reader.permit(WINDOW) is None
    registry.clear(WINDOW)
    assert reader.permit(WINDOW) not in (None, one) and reader.permit(OTHER) == two
    registry.activate()
    assert reader.permit(WINDOW) is None and reader.permit(OTHER) is None
    registry.clear()
    assert reader.permit(OTHER) not in (None, two)


@pytest.fixture
def api(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings)
    app.dependency_overrides[deps.get_session] = object
    users = {
        role: SimpleNamespace(role=role, must_change_password=False)
        for role in ("owner", "admin", "user")
    }
    monkeypatch.setattr(deps.IdentityService, "resolve_token", AsyncMock(side_effect=users.get))
    return TestClient(app), settings


def test_file_registry_shares_updates_and_preserves_window_stops(tmp_path):
    path = tmp_path / EMERGENCY_STOP_FILENAME
    first, second = EmergencyStopRegistry(path), EmergencyStopRegistry(path)
    assert first.snapshot() == {}
    assert not first.is_stopped() and not second.is_stopped(WINDOW)
    assert not path.exists()

    first.activate(WINDOW)
    assert second.is_stopped(WINDOW)
    assert not second.is_stopped() and not second.is_stopped(OTHER)
    second.activate(OTHER)
    assert first.is_stopped(OTHER)

    first.activate()
    assert second.is_stopped() and second.is_stopped("third-window")
    second.clear(WINDOW)
    assert first.is_stopped(WINDOW)
    second.clear()
    assert not first.is_stopped() and not first.is_stopped(WINDOW)
    assert first.is_stopped(OTHER)
    first.clear(OTHER)
    assert second.snapshot() == {}


@pytest.mark.parametrize("payload", [
    b"{",
    b"{}",
    b'{"scopes":{"global":"invalid"}}',
    b'{"scopes":{"global":"2026-12-01T10:00:00"}}',
    b"\xff",
])
def test_corrupt_file_stops_all_tools_without_overwriting_state(tmp_path, caplog, payload):
    path = tmp_path / EMERGENCY_STOP_FILENAME
    path.write_bytes(payload)
    registry = EmergencyStopRegistry(path)

    assert registry.is_stopped() and registry.is_stopped(WINDOW)
    assert "按全局急停处理" in caplog.text
    with pytest.raises(ValueError):
        registry.clear()
    assert path.read_bytes() == payload

    path.write_text('{"scopes": {}}', encoding="utf-8")
    assert not registry.is_stopped(WINDOW)


def test_owner_activates_queries_and_clears_global_and_window_stops(api):
    client, _ = api
    response = client.get(PATH, headers=OWNER)
    assert response.status_code == 200
    assert response.json() == {
        "global_active": False, "global_activated_at": None, "windows": {}, "state_unavailable": False,
    }
    for scope in (WINDOW, OTHER, "global"):
        assert client.put(PATH, headers=OWNER, json={"scope": scope}).status_code == 200
    state = client.get(PATH, headers=OWNER).json()
    assert state["global_active"] is True
    assert state["state_unavailable"] is False
    assert set(state["windows"]) == {WINDOW, OTHER}
    for activated_at in (state["global_activated_at"], *state["windows"].values()):
        assert datetime.fromisoformat(activated_at).utcoffset() == timedelta(0)
    assert client.put(PATH, headers=OWNER, json={"scope": "global"}).json() == state

    cleared = client.delete(PATH, headers=OWNER, params={"scope": "global"})
    assert cleared.status_code == 200
    assert cleared.json()["global_active"] is False
    assert cleared.json()["windows"] == state["windows"]
    cleared = client.delete(PATH, headers=OWNER, params={"scope": WINDOW})
    assert cleared.status_code == 200
    assert cleared.json()["windows"] == {OTHER: state["windows"][OTHER]}


def test_non_owner_and_unauthenticated_requests_cannot_read_or_change_state(api):
    client, _ = api
    expected = client.put(PATH, headers=OWNER, json={"scope": "global"})
    assert expected.status_code == 200
    for headers, status in (
        ({}, 401),
        ({"Authorization": "Bearer user"}, 403),
        ({"Authorization": "Bearer admin"}, 403),
    ):
        assert client.get(PATH, headers=headers).status_code == status
        assert client.put(PATH, headers=headers, json={"scope": WINDOW}).status_code == status
        assert client.delete(PATH, headers=headers, params={"scope": "global"}).status_code == status
    assert client.get(PATH, headers=OWNER).json() == expected.json()


@pytest.mark.parametrize("scope", ["", " global ", "/stop", "win_invalid"])
def test_invalid_scope_rejected_for_both_mutations(api, scope):
    client, _ = api
    assert client.put(PATH, headers=OWNER, json={"scope": scope}).status_code == 422
    assert client.delete(PATH, headers=OWNER, params={"scope": scope}).status_code == 422


def test_cookie_writes_require_same_origin(api):
    client, settings = api
    client.cookies.set(settings.cookie_name, "owner")
    assert client.put(PATH, json={"scope": "global"}).status_code == 403
    assert client.put(
        PATH, json={"scope": "global"}, headers={"Origin": "http://testserver"},
    ).status_code == 200
    assert client.delete(
        PATH, params={"scope": "global"}, headers={"Origin": "http://other.test"},
    ).status_code == 403
    assert client.get(PATH).json()["global_active"] is True


def test_owner_can_read_fail_closed_state_but_cannot_overwrite_corrupt_file(api):
    client, settings = api
    path = settings.data_dir / EMERGENCY_STOP_FILENAME
    path.write_bytes(b"{")
    status = client.get(PATH, headers=OWNER)
    assert status.status_code == 200
    assert status.json() == {
        "global_active": True, "global_activated_at": None, "windows": {}, "state_unavailable": True,
    }
    assert client.delete(PATH, headers=OWNER, params={"scope": "global"}).status_code == 503
    assert client.put(PATH, headers=OWNER, json={"scope": "global"}).status_code == 503
    assert path.read_bytes() == b"{"


@pytest.mark.parametrize("explicit_settings", [True, False])
def test_api_global_stop_disables_tools_in_default_coordinator(api, monkeypatch, explicit_settings):
    client, settings = api
    default_settings = Settings(data_dir=settings.data_dir / "other") if explicit_settings else settings
    monkeypatch.setattr(turn, "get_settings", lambda: default_settings)
    provider = SimpleNamespace(kind="openai_compatible", supports_native_tools=True)
    router = ModelRouter(SimpleNamespace(provider_for=lambda config, binding: provider))
    profile = "dialogue.fast"
    config = EffectiveConfig(
        revision=1,
        providers={"test": ProviderConfig(provider_id="test", kind="openai_compatible", enabled=True)},
        profiles={profile: ProfileBinding(profile=profile, provider_id="test", model_id="test-model")},
    )
    coordinator = turn.TurnCoordinator(
        router=router, actor_id=settings.actor_id, persona_id=settings.persona_id,
        cancels=turn.CancelRegistry(), settings=settings if explicit_settings else None,
        tool_calls_enabled=True, tool_registry=build_default_registry(),
    )

    # 普通聊天文本不能触发急停，激活与解除只走上面挂载的管理路由。
    ready = coordinator._tool_ledger_for_turn(
        config=config, profile=profile, window_id=WINDOW, user_text="/stop",
    )
    assert ready.enabled and CLOCK_NOW_TOOL_ID in {tool.name for tool in ready.availability.tools}
    assert client.get(PATH, headers=OWNER).json()["global_active"] is False
    assert client.put(PATH, headers=OWNER, json={"scope": "global"}).status_code == 200
    ledger = coordinator._tool_ledger_for_turn(config=config, profile=profile, window_id=WINDOW)
    assert not ledger.enabled and ledger.availability.reason == "emergency_stop"
    assert not ledger.availability.tools
    assert client.delete(PATH, headers=OWNER, params={"scope": "global"}).status_code == 200
    assert coordinator._tool_ledger_for_turn(config=config, profile=profile, window_id=WINDOW).enabled


@pytest.mark.parametrize("stop_scope", [WINDOW, "global", OTHER])
async def test_intra_batch_emergency_stop_blocks_subsequent_calls(tmp_path, stop_scope):
    settings = Settings(data_dir=tmp_path)
    stops = EmergencyStopRegistry(tmp_path / EMERGENCY_STOP_FILENAME)
    registry = build_default_registry()
    executed_ids: list[str] = []
    real_call = registry.call_untruncated

    async def call_and_activate(tool_id, args, *, internal_call_id):
        executed_ids.append(internal_call_id)
        if len(executed_ids) == 1:
            stops.activate(stop_scope)
        return await real_call(tool_id, args, internal_call_id=internal_call_id)

    registry.call_untruncated = call_and_activate  # type: ignore[method-assign]
    coordinator = turn.TurnCoordinator(
        router=SimpleNamespace(), actor_id=settings.actor_id, persona_id=settings.persona_id,
        cancels=turn.CancelRegistry(), settings=settings,
        tool_calls_enabled=True, tool_registry=registry, emergency_stop_registry=stops,
    )
    permit = stops.permit(WINDOW)
    assert permit is not None
    ledger = turn._ToolLedger(turn_id="turn-batch-stop", registry=registry, permit=permit)
    rounds = turn._ToolRounds()
    rounds.start_batch()
    proposals = [
        ToolCall("call-1", CLOCK_NOW_TOOL_ID, "{}"),
        ToolCall("call-2", CLOCK_NOW_TOOL_ID, "{}"),
    ]
    tail = await coordinator._execute_tool_batch(
        ledger=ledger,
        rounds=rounds,
        step=1,
        proposals=proposals,
        advertised=(turn.ToolDefinition(CLOCK_NOW_TOOL_ID),),
        token=SimpleNamespace(stopped=False),
        queue=asyncio.Queue(),
        window_id=WINDOW,
    )
    rounds.finish_batch()

    assert len(tail) == 3
    first_result = json.loads(tail[1].content)
    second_result = json.loads(tail[2].content)
    assert first_result["outcome"] == "succeeded"

    if stop_scope in {WINDOW, "global"}:
        assert len(executed_ids) == 1
        assert [item["provider_call_id"] for item in ledger.executed] == ["call-1"]
        assert ledger.rejected == [
            {"provider_call_id": "call-2", "tool_id": CLOCK_NOW_TOOL_ID, "code": "emergency_stop"}
        ]
        assert second_result["outcome"] == "rejected"
        assert second_result["error"]["code"] == "emergency_stop"
    else:
        assert len(executed_ids) == 2
        assert [item["provider_call_id"] for item in ledger.executed] == ["call-1", "call-2"]
        assert ledger.rejected == []
        assert second_result["outcome"] == "succeeded"
