"""Owner-scoped window diagnostics use published conditions and durable evidence only."""

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import update

from ling.domains.awareness.service import AwarenessService, IsolationMode
from ling.domains.conversation.service import ReplyReceiptTarget
from ling.infra.db import session_scope
from ling.infra.models import (
    ConnectorInstance,
    DeferredReply,
    Operation,
    Turn,
    User,
    Window,
    utcnow,
)
from ling.kernel import channel_actions as actions
from ling.kernel.platform_turn import remember_check
from ling.kernel.tool_view import EMERGENCY_STOP_FILENAME, EmergencyStopRegistry
from ling.ports.tool_ids import BUILTIN_QUERY_IDS
from tests.integration.test_assembly_catalog import BASE, by_id, read_only
from tests.integration.test_qq_private_defaults import private_chat
from tests.integration.test_qqbot_loop import CFG, _bare_connector, _c2c_event
from tests.integration.test_tools_turn_wiring import _bind_model

pytestmark = pytest.mark.w0_web
WINDOWS = f"{BASE}/windows"


async def _create(env):
    response = await env.client.post("/v1/sessions", json={"title": "do-not-echo"})
    assert response.status_code == 201
    return response.json()["session_id"]


async def _read(env, wid):
    result = await read_only(env, f"{WINDOWS}/{wid}")
    assert set(result) == {"checked_at", "capabilities", "pending"}
    assert wid not in json.dumps(result)
    assert set(by_id(result["capabilities"])) == set(BUILTIN_QUERY_IDS) | {"platform.reply", "platform.actions"}
    return result


async def _capabilities(env, wid):
    return by_id((await _read(env, wid))["capabilities"])


async def test_window_requires_login(web_env):
    assert (await web_env.client.get(f"{WINDOWS}/missing")).status_code == 401


async def test_window_checks_owner_subject_actor_and_visibility(logged_in):
    env = logged_in
    wid = await _create(env)
    bootstrap = await _capabilities(env, wid)
    assert "tool_protocol_unavailable" in bootstrap["clock.now"]["reasons"]
    async with session_scope() as db:
        for name, change in (
            ("another_person", {"subject_id": "do-not-echo"}),
            ("another_actor", {"actor_id": "do-not-echo"}),
            ("recovery", {"visibility": "admin_only"}),
            ("history", {"historical_parent_id": wid}),
        ):
            attrs = dict(actor_id=env.settings.actor_id, subject_id=env.subject_id, persona_id=env.settings.persona_id)
            db.add(Window(id=name, **(attrs | change)))
    for name in ("missing", "another_person", "another_actor", "recovery", "history"):
        response = await env.client.get(f"{WINDOWS}/{name}?subject_id=do-not-echo&actor_id=do-not-echo")
        assert response.status_code == 404
        assert "do-not-echo" not in response.text and "pending" not in response.text
    async with session_scope() as db:
        await db.execute(update(User).where(User.subject_id == env.subject_id).values(role="member"))
    assert (await env.client.get(f"{WINDOWS}/{wid}")).status_code == 403


async def test_effective_window_limits_never_run_the_tool(logged_in, monkeypatch):
    env = logged_in
    first, second = await _create(env), await _create(env)
    await _bind_model(env, enabled=False)
    disabled = await _capabilities(env, first)
    assert disabled["clock.now"]["reasons"] == ["tools_disabled"]
    await _bind_model(env, enabled=True, video_profile=True, search_sources=("browser",))

    def forbidden(*args, **kwargs):
        raise AssertionError("diagnosis must not probe a model, tool or platform")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(env.app.state.registry, "get", forbidden)
    monkeypatch.setattr(actions, "project_tools", forbidden)
    ready = await _capabilities(env, first)
    assert ready["clock.now"]["state"] == "candidate"
    assert ready["knowledge.search"]["state"] == "candidate"
    assert ready["media.watch_video"]["reasons"] == ["video_reference"]
    assert ready["web.search"]["state"] == "conditional"
    assert ready["platform.actions"]["reasons"] == ["no_grant"]
    response = await env.client.put(
        f"/v1/settings/tool-activity/windows/{first}", json={"revision": 0, "paused": True},
    )
    assert response.is_success
    limited = await _capabilities(env, first)
    assert limited["web.search"]["reasons"] == ["external_paused"]
    assert limited["clock.now"]["state"] == "candidate"
    assert (await _capabilities(env, second))["web.search"]["state"] == "conditional"
    stopped = await env.client.put("/v1/tools/emergency-stop", json={"scope": first})
    assert stopped.is_success
    paused = await _capabilities(env, first)
    assert paused["clock.now"]["reasons"] == ["window_stop"]
    assert paused["platform.reply"]["state"] == "candidate"
    assert (await _capabilities(env, second))["clock.now"]["state"] == "candidate"
    async with session_scope() as db:
        await AwarenessService(db).set_mode(env.subject_id, IsolationMode.sealed)
    sealed = await _capabilities(env, second)
    for key in ("knowledge.search", "memory_current_fact", "web.search", "platform.actions"):
        assert sealed[key]["state"] == "blocked" and "sealed" in sealed[key]["reasons"]
    assert sealed["clock.now"]["state"] == "candidate"
    path = env.settings.data_dir / EMERGENCY_STOP_FILENAME
    path.write_text("do-not-echo", encoding="utf-8")
    unreadable = await _capabilities(env, second)
    assert unreadable["clock.now"]["reasons"] == ["stop_unreadable"]
    assert path.read_text(encoding="utf-8") == "do-not-echo"


async def test_group_conditions_and_unknown_instance_remain_distinct(logged_in, monkeypatch):
    env = logged_in
    await _bind_model(env, enabled=True, search_sources=("browser",))
    monkeypatch.setattr(env.app.state, "external_connectors_enabled", True)
    async with session_scope() as db:
        db.add(Window(
            id="qa_room", actor_id=env.settings.actor_id, persona_id=env.settings.persona_id,
            channel="onebot", visibility="group_scope", origin_status="unknown", subject_id=env.subject_id,
            connector_window_ref="room:group:100200300",
        ))
    group = await _capabilities(env, "qa_room")
    assert "group_scope" in group["web.search"]["reasons"]
    assert group["platform.reply"]["state"] == "unknown"
    assert group["platform.reply"]["reasons"] == ["origin_unknown"]
    async with session_scope() as db:
        await db.execute(update(Window).where(Window.id == "qa_room").values(archived=True))
    archived = await _capabilities(env, "qa_room")
    assert all(row["state"] == "blocked" and "archived" in row["reasons"] for row in archived.values())


async def test_qq_grant_is_separate_from_connected_account_and_confirmation(logged_in, monkeypatch):
    env = logged_in
    source, target = await _create(env), "qa_local_chat"
    connector, peer = _bare_connector(CFG)
    await private_chat(env, connector)
    state = env.app.state
    monkeypatch.setattr(state, "external_connectors_enabled", True)
    assert (await _capabilities(env, target))["platform.actions"]["state"] == "unknown"

    def forbidden(*args, **kwargs):
        raise AssertionError("a registered component must not be called")

    state.connector_runtime.register(
        "qqbot", forbidden, instance_id="qa_private", instances={"qqbot_connector": connector},
    )
    connector.normalize_inbound(json.loads(_c2c_event()))
    async with session_scope() as db:
        await actions.set_grants(
            db, actor=env.settings.actor_id, window_id=source, target_window_id=target,
            revision=0, tools=["qqbot_c2c_reply"],
        )
    proposed = await actions.propose(
        env.settings, actions.Scope(env.settings.actor_id, env.subject_id, source, "turn:qa_pending", 1),
        lambda _: connector, "qqbot_c2c_reply", {"text": "do-not-echo"},
    )
    assert proposed["state"] == actions.WAIT
    monkeypatch.setattr(connector, "capabilities", forbidden)
    monkeypatch.setattr(actions, "project_tools", forbidden)
    actual = await _read(env, source)
    assert by_id(actual["capabilities"])["platform.actions"]["state"] == "conditional"
    assert actual["pending"]["action_confirmation"] == 1
    assert actual["pending"]["action_receipts"] == 0
    assert (await _read(env, target))["pending"]["action_confirmation"] == 0
    assert target not in json.dumps(actual) and proposed["id"] not in json.dumps(actual)
    assert by_id((await read_only(env, BASE))["platforms"])["qqbot"]["state"] == "attached"
    stops = EmergencyStopRegistry(env.settings.data_dir / EMERGENCY_STOP_FILENAME)
    stops.activate(target)
    limited = await _read(env, source)
    assert by_id(limited["capabilities"])["platform.actions"]["reasons"] == ["target_stop"]
    assert limited["pending"]["action_confirmation"] == 1
    stops.clear(target)
    async with session_scope() as db:
        instance = await db.get(ConnectorInstance, ("qqbot", "qa_private"))
        instance.enabled = False
    assert (await _capabilities(env, target))["platform.reply"]["reasons"] == ["instance_disabled"]
    assert not peer.sends


async def test_only_matching_nonterminal_receipts_and_current_turn_attempt(logged_in):
    env = logged_in
    actor, subject = env.settings.actor_id, env.subject_id
    wid, other = "qa_first", "qa_second"
    ref = "qa:private:100200300"
    now = utcnow()
    async with session_scope() as db:
        db.add(ConnectorInstance(scope="onebot", instance_id="qa_local", display_name="do-not-echo"))
        await db.flush()
        for win in (wid, other):
            db.add(Window(
                id=win, actor_id=actor, persona_id=env.settings.persona_id, subject_id=subject,
                channel="onebot", origin_status="known", origin_scope="onebot", origin_instance_id="qa_local",
                platform_account_ref="100200301", connector_window_ref=ref,
            ))
        await db.flush()
        for win in (wid, other):
            db.add(Turn(id=f"turn_{win}", window_id=win, client_turn_id="test", attempt=2))
        await db.flush()
        await remember_check(
            db, target=ReplyReceiptTarget(wid, f"turn_{wid}", 2, None),
            actor_id=actor, subject_id=subject, window=await db.get(Window, wid), source_id=None,
        )
        for win in (wid, other):
            db.add(DeferredReply(
                id=f"deferred_{win}", actor_id=actor, subject_id=subject, window_id=win,
                state="claimed", reason="turn_checking", source_turn_id=f"turn_{win}", chosen_due_at=now,
                hard_deadline_at=now + timedelta(minutes=1), requested_delay_ms=1, applied_delay_ms=1,
            ))

        def operation(name, kind, state, payload, **changes):
            who = dict(actor_id=actor, subject_id=subject)
            db.add(Operation(
                id=name, kind=kind, state=state, payload=payload, detail="do-not-echo", **(who | changes),
            ))

        data = {"channel": "onebot", "target_instance_id": "qa_local", "window_ref": ref, "text": "do-not-echo"}
        manual = data | {"manual_window_id": wid}
        plan = data | {"reply_plan": f"plan_turn_{wid}"}
        operation("current", "delivery", "uncertain", manual)
        operation("plan", "delivery", "uncertain", plan)
        operation("expired", "delivery", "uncertain", plan | {"reconcile_expired": True})
        operation("other", "delivery", "uncertain", data | {"manual_window_id": other})
        operation("other_plan", "delivery", "uncertain", data | {"reply_plan": f"plan_turn_{other}"})
        operation("foreign", "delivery", "uncertain", manual, subject_id="another")
        operation("wrong_actor", "delivery", "uncertain", manual, actor_id="another")
        operation("wrong_instance", "delivery", "uncertain", manual | {"target_instance_id": "other"})
        operation("wrong_account", "delivery", "uncertain", manual | {"onebot_account": "other"})
        operation("ambiguous", "delivery", "uncertain", data)
        operation("conflict", "delivery", "uncertain", manual | {"target_window_id": other})
        operation("another_ref", "delivery", "uncertain", manual | {"window_ref": "qa:private:100200302"})
        operation("done", "delivery", "sent", manual)
        operation("obsolete", "turn.checking", "proposed", {
            "reply_window_id": wid, "turn_id": f"turn_{wid}", "reply_attempt": 1,
        })
        operation("sent_action", actions.KIND, "succeeded", {"source": wid})
        operation("in_progress", actions.KIND, "submitted", {"source": wid})
        operation("elsewhere", actions.KIND, actions.WAIT, {"source": other, "target": wid})

    first = await _read(env, wid)
    assert ref not in json.dumps(first)
    assert first["pending"] == {
        "delivery_uncertain": 2, "delivery_expired": 1, "turn_checking": 2,
        "action_receipts": 1, "action_confirmation": 0,
    }
    assert (await _read(env, other))["pending"] == {
        "delivery_uncertain": 2, "delivery_expired": 0, "turn_checking": 1,
        "action_receipts": 0, "action_confirmation": 1,
    }
    async with session_scope() as db:
        await db.execute(update(Operation).where(Operation.id.in_(("current", "plan", "in_progress")))
                         .values(state="succeeded"))
        await db.execute(update(Turn).where(Turn.window_id == wid).values(attempt=3))
    after = (await _read(env, wid))["pending"]
    assert after["delivery_uncertain"] == after["action_receipts"] == 0
    assert after["turn_checking"] == after["delivery_expired"] == 1
