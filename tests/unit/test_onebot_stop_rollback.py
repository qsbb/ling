"""停用失败重建连接时，恢复已发布的配置，不能提前放行候选。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.onebot.ws_session import Session, WsTransport

from ling.kernel.connector_runtime import ConnectorRuntime, SwapPlan
from ling.settings.connector_service import ConnectorServiceError


def _connector(mode):
    connector = OneBotV11Connector(OneBotConfig(transport=mode, self_id="100200300"))
    if connector.single_ws:
        connector._ling_ws_candidate = True
        transport = WsTransport(connector, reverse=mode == "reverse_ws")
        # 模拟已完成账号验证的会话，能否收发只取决于实例是否活跃且已发布。
        session = Session(transport, socket=None, asserted="100200300")
        session.verified = True
        transport.sessions.add(session)
        assert not transport.ready
    return connector


def _register(app, start, *, mode="reverse_ws", generation=6, error=OSError, instance="default"):
    runtime = ConnectorRuntime(app)
    old = _connector(mode)
    values = {"LING_ONEBOT_TRANSPORT": mode, "LING_ONEBOT_SELF_ID": "100200300"}
    factory = AsyncMock(return_value=SwapPlan(stops=(), start=start))
    runtime.register(
        "onebot", factory, instance_id=instance, values=values,
        instances={"onebot_connector": old, "onebot_ws_server": SimpleNamespace(stop=AsyncMock(side_effect=error))},
    )
    if generation is not None:
        runtime.publish_onebot_generation(instance, generation, values)
    return runtime, old


@pytest.mark.parametrize(("mode", "generation", "error"), [
    ("reverse_ws", 0, OSError),
    ("forward_ws", 6, asyncio.CancelledError),
    ("legacy", 9, OSError),
    ("http", 3, OSError),
])
async def test_failed_stop_restores_published_generation(mode, generation, error):
    app = SimpleNamespace(state=SimpleNamespace())
    replacement = _connector(mode)
    start = AsyncMock(return_value={"onebot_connector": replacement})
    runtime, old = _register(
        app, start, mode=mode, generation=generation, error=error, instance="daily",
    )
    before = runtime.snapshot("onebot", "daily")

    with pytest.raises(ConnectorServiceError) as failure:
        await runtime.stop("onebot", "daily")

    assert failure.value.code == "connector_stop_failed"
    assert isinstance(failure.value.__cause__, error)
    assert not old._ling_runtime_active
    assert runtime.connector("onebot", "daily") is replacement
    assert runtime.snapshot("onebot", "daily") == before
    assert replacement._ling_config_generation == generation
    if replacement.single_ws:
        assert not replacement._ling_ws_candidate
        assert replacement.ws_transport.ready
        assert not old.ws_transport.ready


async def test_failed_stop_does_not_publish_a_pending_candidate():
    app = SimpleNamespace(state=SimpleNamespace())
    replacement = _connector("reverse_ws")
    start = AsyncMock(return_value={"onebot_connector": replacement})
    runtime, _ = _register(app, start, generation=None)
    with pytest.raises(ConnectorServiceError) as failure:
        await runtime.stop("onebot")
    assert failure.value.code == "connector_stop_failed"
    assert app.state.onebot_connector is replacement
    assert not hasattr(replacement, "_ling_config_generation")
    assert replacement._ling_ws_candidate
    assert not replacement.ws_transport.ready


@pytest.mark.parametrize("start_error", [OSError, asyncio.CancelledError, None])
async def test_failed_rebuild_does_not_claim_recovery(start_error):
    app = SimpleNamespace(state=SimpleNamespace())
    start = AsyncMock(side_effect=start_error, return_value={})
    runtime, old = _register(app, start)
    with pytest.raises(ConnectorServiceError) as failure:
        await runtime.stop("onebot")
    assert failure.value.code == "rollback_failed"
    assert not old._ling_runtime_active
    assert app.state.onebot_connector is None
    assert not runtime.components("onebot")
    assert not runtime.snapshot("onebot")


async def test_successful_stop_does_not_restart():
    app = SimpleNamespace(state=SimpleNamespace())
    start = AsyncMock()
    runtime, old = _register(app, start, error=None)
    await runtime.stop("onebot")
    start.assert_not_awaited()
    assert not old._ling_runtime_active
    assert app.state.onebot_connector is None
    assert not runtime.components("onebot")
    assert not runtime.snapshot("onebot")
