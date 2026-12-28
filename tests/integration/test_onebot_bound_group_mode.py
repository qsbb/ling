"""Receiver ownership changes must never turn archived events into ordinary chat."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.models import Message, OneBotRecoveryInput, Turn, Window
from ling.kernel import onebot_recovery
from ling.kernel.inbound_intake import process_inbound_payload
from tests.integration.conftest import TestEnv
from tests.integration.test_onebot_recovery import (
    GROUP,
    RECEIVER,
    SENDER,
    Probe,
    _bind,
    _connector,
    _message,
    _real_http,
    _recall,
    _send,
    _state,
)

pytestmark = pytest.mark.w0_web


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_bound_flag_off_pauses_before_single_old_window_or_duplicate(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        connector = _connector(env, adapter)
        assert await _bind(env, 0) == 1
        async with session_scope() as db:
            old = Window(id="win_older", title=f"{connector.instance_id}:group:{GROUP}",
                         actor_id=env.settings.actor_id, subject_id=env.subject_id,
                         persona_id=env.settings.persona_id, channel="onebot",
                         origin_status="unknown", visibility="group_scope")
            db.add(old)
            await db.flush()
            db.add(Message(id="msg_older", role="user", window_id=old.id, sequence=1, text="old fixture"))
        sent = _message(81, "synthetic question")
        sent["message"] = [{"type": "at", "data": {"qq": RECEIVER}},
                           {"type": "text", "data": {"text": "synthetic question"}}]
        poke = {"post_type": "notice", "notice_type": "notify", "sub_type": "poke",
                "group_id": GROUP, "user_id": SENDER, "target_id": RECEIVER, "self_id": RECEIVER}
        async with _real_http(env.app) as client:
            saved = (await _send(client, sent)).json()
            assert saved["status"] == "saved"
            assert await onebot_recovery.drain(env.app) == 1
            archive = (await _state(env))["events"]
            assert len(archive) == 1 and archive[0]["at_self"] and archive[0]["state"] == "projected"
            # Safety sentinel; even on an unpatched tree do not invoke a model or a platform action.
            original_normalizer = connector.normalize_inbound
            trap = Mock(side_effect=AssertionError("entered stock normalization for a bound source"))
            monkeypatch.setattr(connector, "normalize_inbound", trap)
            env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
            for evt in (sent, _message(82, "new"), _recall(81), poke):
                response = await _send(client, evt)
                assert response.status_code == 200
                assert response.json()["reason"] == "bound_group_intake_paused"
                assert response.json()["accepted"] is False
            state = await _state(env)
            assert (state["enabled"], state["mode"], state["replies_enabled"]) == (False, "paused_bound", False)
            assert state["events"] == archive
            assert (await _send(client, sent, valid=False)).status_code == 403
            trap.assert_not_called()
            monkeypatch.setattr(connector, "normalize_inbound", original_normalizer)
            # Re-enabling recovery resumes archive, not conversation. A duplicate cannot become new.
            env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset({"default"}))
            same = (await _send(client, sent)).json()
            assert same["duplicate"] and same["event_id"] == saved["event_id"] and same["status"] == "projected"
            assert (await _send(client, poke)).json()["reason"] == "recovery_not_live"
            assert (await _state(env))["events"] == archive
            trap.assert_not_called()
        async with session_scope() as db:
            assert (await db.get(Message, "msg_older")).text == "old fixture"
            assert await db.scalar(select(func.count(Message.id))) == 2
            assert await db.scalar(select(func.count(OneBotRecoveryInput.id))) == 1
            assert await db.scalar(select(func.count(Turn.id))) == 0


async def test_guard_only_applies_to_conversational_inputs_of_affected_source(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        connector = _connector(env, adapter)
        active = await _state(env)
        assert active["mode"] == "receive_only" and active["replies_enabled"] is False
        assert await _bind(env, 0) == await _bind(env, 1) == 1
        envelope = connector.normalize_recovery(_message(301, "simulated group voice ticket"))
        key = ("onebot", "default")
        for enabled, why in [(True, "recovery_not_live"), (False, "bound_group_intake_paused")]:
            env.app.state.settings = replace(env.app.state.settings,
                onebot_recovery_instances=frozenset({"default"}) if enabled else frozenset())
            for name in ("_asr_resume", "_ticket_resume"):
                assert (await process_inbound_payload(env.app, connector, {}, trusted_instance_key=key,
                        **{name: (envelope, "resume", "unused")}))["reason"] == why
        guard = onebot_recovery.bound_group_guard
        assert await guard(env.app, connector, ("onebot", "different"), "message") is None
        assert await guard(env.app, SimpleNamespace(connector_id="qqbot"), key, "message") is None
        no_key = SimpleNamespace(connector_id="onebot")
        assert (await guard(env.app, no_key, None, "message"))["accepted"] is False
        assert (await guard(env.app, connector, None, "resume"))["accepted"] is False
        # Lookup failure must neither send nor put the error text in the HTTP response.
        monkeypatch.setattr(onebot_recovery, "capture_receiver_epoch", AsyncMock(side_effect=RuntimeError("private-fixture")))
        for payload in ({"post_type": "message", "message_type": "private"},
                        {"post_type": "notice", "notice_type": "group_decrease"},
                        {"post_type": "notice", "notice_type": "friend_recall"},
                        {"post_type": "notice", "notice_type": "notify", "sub_type": "poke"}):
            assert await guard(env.app, connector, key, onebot_recovery.group_event_kind(payload)) is None
        response = await _send(env.client, _message(302, "fixture"))
        assert response.status_code == 503 and response.json()["reason"] == "storage_unavailable"
        assert "private-fixture" not in response.text


async def test_unbound_off_status_does_not_promise_replies(logged_in: TestEnv) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        connector = _connector(env, adapter)
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        state = await _state(env)
        assert (state["epoch"], state["mode"], state["replies_enabled"]) == (0, "ordinary", None)
        assert await onebot_recovery.bound_group_guard(env.app, connector, ("onebot", "default"), "message") is None


@pytest.mark.parametrize("enabled", [True, False], ids=["archive", "paused"])
async def test_same_bound_instance_private_reply_still_delivers_to_private_fake(logged_in: TestEnv, enabled) -> None:
    """Actual app/DB/decision/HTTP action construction; transport is an isolated fake."""
    from tests.integration import test_onebot_loop as ordinary

    class AccountAndPrivate(ordinary.FakeOneBot):
        async def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/get_login_info":
                return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 10001}})
            assert request.url.path == "/send_private_msg"
            return await super().handler(request)

    fake = AccountAndPrivate()
    env = logged_in
    ordinary._install(env, fake)
    await ordinary._bind(env)
    env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset({"default"}))
    assert await _bind(env, 0) == 1
    if not enabled:
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
    result = (await ordinary._post(env, ordinary._event_body())).json()
    assert result["decision"] == "reply" and result["delivered"] is True
    assert fake.sent and all(call["action"] == "send_private_msg"
                             and str(call["body"]["user_id"]) == ordinary.QQ_USER for call in fake.sent)
    assert (await _state(env))["events"] == []


async def test_reverse_ws_paused_group_explains_missing_messages_without_archiving_them(
    logged_in: TestEnv, caplog: pytest.LogCaptureFixture,
) -> None:
    import json
    import logging

    from connectors.onebot.ws_server import OneBotWsServer

    from ling.infra.models import ConsoleEvent
    from ling.ops.event_archive import ArchiveHandler

    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        connector = _connector(env, adapter)
        assert await _bind(env, 0) == 1
        server = OneBotWsServer(
            host="127.0.0.1", port=0, app=env.app, connector=connector,
            token="test-ws", trusted_instance_key=("onebot", "default"),
        )
        payload = json.dumps(_message(123, "private_text_not_for_logs"))
        # The live app already archives API events. A second writer duplicates warnings on its next tick.
        handler, = (h for h in logging.getLogger().handlers if isinstance(h, ArchiveHandler))
        assert handler.process == "api"
        # Same connection and payload, distinct causes. Only a paused binding produces this alert.
        assert (await server.handle_raw(payload))["reason"] == "transport_unverified"
        assert not any(getattr(r, "event_name", None) == "bound_group_intake_paused" for r in caplog.records)
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        result = await server.handle_raw(payload, recovery_transport_verified=True)
        assert result["reason"] == "bound_group_intake_paused" and not result["accepted"]
        await handler.flush_batch()
        async with session_scope() as db:
            assert not await db.scalar(select(OneBotRecoveryInput.id))
            assert not await db.scalar(select(Message.id))
            assert not await db.scalar(select(Turn.id))
            events = [event for event in await db.scalars(select(ConsoleEvent.payload))
                      if event.get("event_name") == "bound_group_intake_paused"]
        assert len(events) == 1
        assert server.status()["listener_history"]["last_recovery_reason"] == "bound_group_intake_paused"
        assert events[0]["level"] == "warning" and "群消息接收已暂停" in events[0]["message"]
        warnings = [r.getMessage() for r in caplog.records
                    if getattr(r, "event_name", None) == "bound_group_intake_paused"]
        assert len(warnings) == 1 and "群消息接收已暂停" in warnings[0]
        for value in ("private_text_not_for_logs", str(GROUP), str(SENDER), RECEIVER):
            assert value not in str(events) and value not in warnings[0]


async def test_overview_distinguishes_bound_pause_from_enabled_or_ordinary(logged_in: TestEnv) -> None:
    from ling.infra.models import ConnectorInstance

    env = logged_in

    async def paused() -> list[dict]:
        response = await env.client.get("/v1/maintenance/overview")
        assert response.status_code == 200
        return [item for item in response.json()["checks"] if item["id"] == "onebot_paused_default"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        assert await paused() == []
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset({"default"}))
        assert await _bind(env, 0) == 1
        assert await paused() == []
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset({"other"}))
        (check,) = await paused()
        assert check["status"] == "warning" and check["action"] is None
        assert check["href"] == "/extensions" and "default" in check["detail"]
        assert "LING_ONEBOT_RECOVERY_INSTANCES" in check["advice"]
        async with session_scope() as db:
            await db.merge(ConnectorInstance(
                scope="onebot", instance_id="default", display_name="已停用", enabled=False,
            ))
        assert await paused() == []
        async with session_scope() as db:
            await db.merge(ConnectorInstance(
                scope="onebot", instance_id="default", display_name="已启用", enabled=True,
            ))
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        assert await paused() == [check]
        env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset({"default"}))
        assert await paused() == []
