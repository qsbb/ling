import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from ling import worker
from ling.domains.agenda.service import AgendaService
from ling.domains.presence.service import PresenceService
from ling.infra.db import session_scope
from ling.infra.models import ActivityRow, Message, Window
from ling.models.router import StreamOutcome
from ling.ports.model import ModelChunk
from tests.integration import test_onebot_loop as ob

pytestmark = pytest.mark.w0_web


@pytest.mark.parametrize("mode", ["private_calendar", "ordinary_scene", "no_scene"])
async def test_focused_worker_projects_scene_before_group_model(logged_in, monkeypatch, mode):
    env = logged_in
    ob._install(env, ob.FakeOneBot())
    await ob._bind(env)

    async def send(text, n):
        return await ob._post(env, ob._event_body(message_type="group", group_id=int(ob.GROUP),
                                                 message_id=n, message=text, raw_message=text))

    await send("预热", 9101)
    now = datetime.now(UTC)
    async with session_scope() as s:
        window = await s.scalar(select(Window))
        old = await s.scalar(select(Message).where(Message.role == "user"))
        old.attention_state = "seen"
        if mode != "no_scene":
            plan = await AgendaService(s, actor_id=env.settings.actor_id).propose_plan(
                kind="errand", title="私人日历任务", start_at=now - timedelta(minutes=2),
                end_at=now + timedelta(hours=1), source_event_ids=["life_calendar"] if mode == "private_calendar" else [],
                commitment_level="confirmed",
            )
            s.add(ActivityRow(id="calendar_activity", actor_id=env.settings.actor_id,
                              kind="errand", state="running", plan_id=plan.plan_id))
            await PresenceService(s, actor_id=env.settings.actor_id).commit_scene(
                state="errand", activity_id="calendar_activity",
            )
    settings = replace(env.settings, onebot_focused_group_windows=frozenset({window.id}),
                       onebot_focused_group_mode="on")
    monkeypatch.setattr(env.app.state, "settings", settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    captured = []

    async def stream(config, *, profile, messages, **kwargs):
        if "在 QQ 群里挑一条你想接的话" in messages[0].content:
            captured.append(json.loads(messages[-1].content))
        yield ModelChunk(delta='{"action":"pass"}'), StreamOutcome()
        yield ModelChunk(done=True), StreamOutcome(text='{"action":"pass"}')

    monkeypatch.setattr(env.app.state.router, "stream", stream)
    monkeypatch.setattr(worker, "_MEMORY_ROUTER", env.app.state.router)
    assert (await send("非@普通消息", 9102)).json()["decision"] == "deferred_attention"
    await worker.handle_attention_tick({})
    assert captured and len(captured) == 1
    assert captured[0].get("scene", "unknown") == ("errand" if mode == "ordinary_scene" else "unknown"), captured
    # Private-source redaction and the natural absence of scene use the same
    # payload shape and independent energy value.
    assert captured[0]["availability"] == "available", captured
