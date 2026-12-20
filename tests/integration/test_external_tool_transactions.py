"""The plugin check must finish before the first and subsequent HTTP requests."""
from __future__ import annotations

import json
from functools import partial

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import text

from ling.capabilities.external_plugins_service import PluginServiceError
from ling.capabilities.external_plugins_wiring import load_external_tools
from ling.infra import db
from ling.infra.models import ExternalPluginStateRow
from tests.integration.test_external_plugins_turn import (
    PLUGIN_ID,
    _register,
    plugin_client_mod,
    plugin_server,  # noqa: F401
)
from tests.integration.turn_transactions import observe_wait

pytestmark = pytest.mark.w0_web


async def test_observer_detects_a_held_postgres_transaction(logged_in):
    with pytest.raises(AssertionError, match="idle in transaction"):
        async with observe_wait(logged_in) as capture, db.session_scope() as session:
            await session.execute(text("SELECT 1"))
            await capture("control-enter")
            await capture("control-return")


async def test_plugin_releases_registration_and_rechecks_grant(
    logged_in, plugin_server, monkeypatch,  # noqa: F811
):
    await _register(logged_in)
    (_, handler), = await load_external_tools()

    async def delayed(request):
        if request.url.path != "/v1/invoke":
            return await plugin_server.handler(request)
        await capture("handler-enter")
        result = await plugin_server.handler(request)
        await capture("handler-return")
        return result

    client = partial(AsyncClient, transport=httpx.MockTransport(delayed))
    monkeypatch.setattr(plugin_client_mod.httpx, "AsyncClient", client)
    async with observe_wait(logged_in) as capture:
        result = await handler({"query": "绿茶"})
        assert json.loads(result)["host_state"]["writes"] == 1
        async with db.independent_session_scope() as check:
            row = await check.get(ExternalPluginStateRow, (PLUGIN_ID, "note"))
            assert row is not None and row.value == "绿茶"
        first, second = plugin_server.calls
        assert first["request_id"] == second["request_id"]
        response = await logged_in.client.post(f"/v1/plugins/{PLUGIN_ID}/disable")
        assert response.is_success
        with pytest.raises(PluginServiceError):
            await handler({"query": "已撤销"})
        assert len(plugin_server.calls) == 2
