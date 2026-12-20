"""Read the in-process assembly through the authenticated API, without running it."""

from contextvars import ContextVar
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, update

from ling import worker
from ling.capabilities.platform_matrix import PLATFORM_MATRIX
from ling.contracts.v1 import ModelRole
from ling.infra.db import get_session_factory, session_scope
from ling.infra.models import ConsoleEvent, User, utcnow
from ling.ports.model_routing import speech_registrations
from ling.ports.tool_ids import BUILTIN_QUERY_IDS
from ling.settings.connector_fields import SCOPES
from tests.integration.test_tools_turn_wiring import _bind_model

pytestmark = pytest.mark.w0_web
BASE = "/v1/health/assembly"


def by_id(rows):
    indexed = {row["id"]: row for row in rows}
    assert len(indexed) == len(rows)
    return indexed


async def read_only(env, path):
    # Ignore unrelated writes by the application's background tasks.
    active = ContextVar("diagnosis", default=False)
    queries = []
    engine = get_session_factory().kw["bind"].sync_engine

    def collect(conn, cursor, statement, params, context, many):
        if active.get():
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", collect)
    token = active.set(True)
    try:
        response = await env.client.get(path)
    finally:
        active.reset(token)
        event.remove(engine, "before_cursor_execute", collect)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert queries
    assert all(q.lstrip().startswith("SELECT") and "FOR UPDATE" not in q for q in queries)
    for private in ("do-not-echo", "fixture-chat", "model.example.test", env.subject_id):
        assert private not in response.text
    return response.json()


async def test_assembly_is_owner_only(web_env):
    assert (await web_env.client.get(BASE)).status_code == 401


async def test_assembly_rejects_authenticated_member(logged_in):
    async with session_scope() as db:
        await db.execute(update(User).where(User.subject_id == logged_in.subject_id).values(role="member"))
    assert (await logged_in.client.get(BASE)).status_code == 403


async def test_actual_catalogue_and_separate_poll_evidence(logged_in, monkeypatch):
    await _bind_model(logged_in, enabled=True)
    state = logged_in.app.state
    runtime = state.connector_runtime
    # Keep the existing registration but make executing a factory or probing a provider fatal.
    def forbidden(*args, **kwargs):
        raise AssertionError("observation crossed the execution boundary")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(state.registry, "get", forbidden)
    monkeypatch.setitem(runtime._factories, "onebot", forbidden)
    monkeypatch.setitem(state.tools._handlers, "clock.now", forbidden)
    monkeypatch.setitem(runtime._effective, ("onebot", "default"), {"token": "do-not-echo"})
    first = await read_only(logged_in, BASE)
    assert first["issues"] == []
    topics = by_id(first["topics"])
    assert {key: tuple(item["sources"]) for key, item in topics.items()} == worker.dispatch_manifest()
    assert topics["life.plan"]["state"] == "manual_only"
    assert topics["desktop.activity.decide"]["state"] == "drain_only"
    assert topics["schedule.observation-replan"]["consumer"] == "worker.main"
    assert topics["media.video.read"]["consumer"] == "worker.media"
    tools = by_id(first["tools"])
    assert set(tools) == set(BUILTIN_QUERY_IDS) | {spec.tool_id for spec in state.tools.list_specs()}
    assert tools["clock.now"]["binding"] == "bound"
    assert tools["clock.now"]["state"] == "enabled"
    assert tools["knowledge.search"]["binding"] == "conditional"
    assert tools["web.search"]["source"] == "turn"
    assert tools["message.recall"]["state"] == "manual_only"
    platforms = by_id(first["platforms"])
    assert set(platforms) == set(SCOPES) | set(PLATFORM_MATRIX) | {k[1] for k in speech_registrations()}
    assert platforms["onebot"]["binding"] == "factory"
    assert platforms["access"]["state"] == "settings_only"
    assert platforms["wechat"]["state"] == "pending"
    assert platforms["web"]["binding"] == "native"
    assert platforms["qqbot"]["local_instances"] == 0
    models = by_id(first["models"])
    assert set(models) == {role.value for role in ModelRole}
    assert models["dialogue.fast"]["state"] == "configured"
    assert models["dialogue.deep"]["state"] == "reserved"
    assert models["life.action"]["source"] == "inherited"
    processes = by_id(first["processes"])
    assert processes["api"]["evidence"] == "serving"
    assert processes["worker.main"]["evidence"] == processes["worker.media"]["evidence"] == "unobserved"
    now = utcnow()
    old = now - timedelta(minutes=first["observation_minutes"] + 1)
    async with session_scope() as db:
        for process, stage, at in (
            ("worker", "main_poll", now), ("worker", "media_poll", old),
            ("api", "media_poll", now), ("worker", "media_poll", now + timedelta(hours=1)),
        ):
            db.add(ConsoleEvent(levelno=20, diag_time=at, payload={
                "process": process, "stage": stage, "domain": "service", "action": "worker",
                "outcome": "running", "message": "do-not-echo",
            }))
    after = by_id((await read_only(logged_in, BASE))["processes"])
    assert after["worker.main"]["evidence"] == "recent_poll"
    assert after["worker.main"]["observed_at"] is not None
    assert after["worker.media"]["evidence"] == "unobserved"
    assert after["worker.media"]["observed_at"] is None


async def test_missing_and_ambiguous_entries_never_look_healthy(logged_in, monkeypatch):
    state = logged_in.app.state
    with monkeypatch.context() as patch:
        patch.delitem(worker.HANDLERS, "memory.extract")
        patch.delitem(state.connector_runtime._factories, "qqbot")
        patch.delitem(state.tools._handlers, "clock.now")
        result = await read_only(logged_in, BASE)
        assert {(i["component"], i["id"]) for i in result["issues"]} >= {
            ("worker", None), ("platform", "qqbot"), ("tool", "clock.now"),
        }
        assert result["topics"] == []
        assert by_id(result["platforms"])["qqbot"]["binding"] == "missing"
        assert by_id(result["tools"])["clock.now"]["binding"] == "missing"

    with monkeypatch.context() as patch:
        patch.setitem(worker.HANDLERS, "do-not-echo", AsyncMock())
        patch.setattr(state, "external_connectors_enabled", False)
        patch.setitem(state.tools._specs, "clock_now", state.tools.spec("clock.now"))
        result = await read_only(logged_in, BASE)
        assert {i["code"] for i in result["issues"]} >= {"invalid_dispatch", "tool_conflict"}
        assert by_id(result["platforms"])["onebot"]["state"] == "disabled"
    assert (await read_only(logged_in, BASE))["issues"] == []


async def test_effective_switch_and_stops_are_not_registration(logged_in):
    await _bind_model(logged_in, enabled=False)
    before = by_id((await read_only(logged_in, BASE))["tools"])
    assert before["clock.now"]["binding"] == "bound" and before["clock.now"]["state"] == "disabled"
    await _bind_model(logged_in, enabled=True)
    assert (await logged_in.client.put("/v1/tools/emergency-stop", json={"scope": "global"})).is_success
    paused = by_id((await read_only(logged_in, BASE))["tools"])
    assert paused["clock.now"]["state"] == "stopped"
    assert paused["clock.now"]["binding"] == "bound"
