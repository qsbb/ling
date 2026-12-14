"""Real loopback reverse WebSocket + PostgreSQL coverage for receiver-generation fencing."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
import websockets
from connectors.onebot import ws_server
from connectors.onebot.ws_server import OneBotWsServer
from sqlalchemy import func, select

from ling.infra.db import session_scope
from ling.infra.models import Message, Turn
from ling.kernel import onebot_recovery
from tests.integration.conftest import TestEnv
from tests.integration.test_onebot_recovery import (
    RECEIVER,
    STATUS,
    Probe,
    _bind,
    _connector,
    _message,
    _state,
)

pytestmark = pytest.mark.w0_web
_HEADERS = {"Authorization": "Bearer fixture-ws-token", "X-Self-ID": RECEIVER}
_HEARTBEAT = {
    "post_type": "meta_event", "meta_event_type": "heartbeat",
    "self_id": RECEIVER, "status": {"online": True},
}


@asynccontextmanager
async def _listener(env: TestEnv, monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True,
                    account: str = RECEIVER):
    monkeypatch.setattr(ws_server, "_GENERATION_CHECK_INTERVAL", 0.03, raising=False)
    probe = Probe(account)
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe.handler)) as adapter:
        connector = _connector(env, adapter, account=account)
        if not enabled:
            env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        server = OneBotWsServer(host="127.0.0.1", port=0, app=env.app, connector=connector,
                                token="fixture-ws-token", trusted_instance_key=("onebot", "default"))
        async def no_live_sender(_account: str) -> bool:
            # This suite exercises recovery transport and the failing-sender
            # fallback, not the ordinary group flow covered by its own tests.
            return False

        monkeypatch.setattr(server, "_live_receiver_matches", no_live_sender)
        env.app.state.onebot_ws_server = server
        await server.start()
        try:
            port = server._server.sockets[0].getsockname()[1]
            yield server, f"ws://127.0.0.1:{port}", probe
        finally:
            await server.stop()
            env.app.state.onebot_ws_server = None


async def _seen(server: OneBotWsServer, count: int) -> None:
    async with asyncio.timeout(3):
        while server.received < count:
            await asyncio.sleep(.01)


async def _has_recovery_events(env: TestEnv, count: int) -> dict:
    async with asyncio.timeout(3):
        while len((status := await _state(env))["events"]) < count:
            await asyncio.sleep(.01)
        return status


async def _confirmed_reconnect(socket) -> None:
    await asyncio.wait_for(socket.wait_closed(), timeout=1.2)
    assert socket.close_code == 1012
    assert socket.close_reason == "onebot receiver generation changed"


async def _ping(socket) -> None:
    await asyncio.wait_for(await socket.ping(), timeout=1)


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_open_before_binding_must_reconnect_not_stay_online_unread(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async with _listener(logged_in, monkeypatch) as (server, uri, probe):
        async with websockets.connect(uri, additional_headers=_HEADERS) as old:
            await old.send(json.dumps(_HEARTBEAT))
            await _seen(server, 1)
            await _ping(old)
            assert server.clients == 1
            await old.send(json.dumps(_message(81, "private sentinel not for transport logs")))
            await _seen(server, 2)
            status = await _state(logged_in)
            assert status["events"] == []
            evidence = status["reverse_ws"]
            assert evidence["clients"] == 1 and evidence["current_binding"]["clients"] == 0
            history = evidence["listener_history"]
            assert history["received"] == 2
            assert history["last_heartbeat_at"] and history["last_message_frame_at"]
            assert history["last_recovery_accepted_at"] is None
            assert history["last_recovery_rejection_at"]
            assert history["last_recovery_reason"] == "transport_unverified"
            assert "sentinel" not in json.dumps(evidence) and "token" not in evidence
            # An unbound connector doesn't flap while waiting for first owner binding.
            await asyncio.sleep(.12)
            await _ping(old)

            with caplog.at_level(logging.INFO, logger=ws_server.__name__):
                assert await _bind(logged_in, 0) == 1
                # No message/heartbeat needed to repair the stale connected state.
                await _confirmed_reconnect(old)
            assert "receiver_generation_changed" in caplog.text
            assert "private sentinel" not in caplog.text

        async with websockets.connect(uri, additional_headers=_HEADERS) as new:
            await new.send(json.dumps(_message(82, "new connection only")))
            assert len((await _has_recovery_events(logged_in, 1))["events"]) == 1
            assert await onebot_recovery.drain(logged_in.app) == 1
            await _ping(new)
            evidence = (await _state(logged_in))["reverse_ws"]
            assert evidence["generation_reconnects"] == 1
            assert evidence["normal_group_verified"] is False  # archive-only socket
            current = evidence["current_binding"]
            assert current["last_recovery_accepted_at"] > history["last_recovery_rejection_at"]
            assert current["last_recovery_rejection_at"] is None
        # Ordinary reconnect under the same binding must neither rotate the source
        # nor split this group's window. The new event still has its own message tag.
        async with websockets.connect(uri, additional_headers=_HEADERS) as same:
            await same.send(json.dumps(_message(87, "after ordinary reconnect")))
            await _has_recovery_events(logged_in, 2)
            assert await onebot_recovery.drain(logged_in.app) == 1
            new_event, prior = (await _state(logged_in))["events"]
            assert new_event["epoch"] == prior["epoch"] == 1
            assert new_event["window_id"] == prior["window_id"]
            assert all(new_event["source"][key] == prior["source"][key]
                       for key in ("connected_account", "sender", "room"))
            assert new_event["source"]["platform_message"] != prior["source"]["platform_message"]
        async with session_scope() as db:
            assert list(await db.scalars(select(Message.text).order_by(Message.sequence))) == [
                "new connection only", "after ordinary reconnect",
            ]
            assert await db.scalar(select(func.count(Turn.id))) == 0
        assert set(probe.actions) == {"/get_login_info"}


async def test_stale_only_reconnects_after_rotation_not_bad_events(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _listener(logged_in, monkeypatch) as (server, uri, _probe):
        assert await _bind(logged_in, 0) == 1
        async with (
            websockets.connect(uri, additional_headers=_HEADERS) as stale,
            websockets.connect(uri, additional_headers={**_HEADERS, "X-Self-ID": "999"}) as unmatched,
        ):
            await stale.send(json.dumps(_message(83, "valid generation one")))
            await _has_recovery_events(logged_in, 1)
            await unmatched.send(json.dumps(_HEARTBEAT))
            await _seen(server, 2)
            for bad in ("not json", json.dumps(_message(84, "wrong", account="999"))):
                await stale.send(bad)
            await _seen(server, 3)
            # Recovery still depends on correct sender/source; rejection is not
            # permission to drop a healthy connection or reconnect indefinitely.
            await asyncio.sleep(.12)
            await _ping(stale)
            assert len((await _state(logged_in))["events"]) == 1

            result = await logged_in.client.put(
                STATUS + "/binding", json={"expected_epoch": 1, "rotate_generation": True},
            )
            assert result.status_code == 200 and result.json()["epoch"] == 2
            await _confirmed_reconnect(stale)
            await _ping(unmatched)
            async with websockets.connect(uri, additional_headers=_HEADERS) as fresh:
                await fresh.send(json.dumps(_message(85, "valid generation two")))
                state = await _has_recovery_events(logged_in, 2)
                assert sorted(row["epoch"] for row in state["events"]) == [1, 2]
                newest, oldest = [event["source"] for event in state["events"]]
                assert all(newest[key] == oldest[key] for key in ("connected_account", "sender", "room"))
                assert newest["platform_message"] != oldest["platform_message"]
                await _ping(fresh)
            # There was no account/credential bypass and no model call.
            async with session_scope() as db:
                assert await db.scalar(select(func.count(Turn.id))) == 0


async def test_nonrecovery_reverse_socket_remains_connected(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        _listener(logged_in, monkeypatch, enabled=False) as (server, uri, _probe),
        websockets.connect(uri, additional_headers=_HEADERS) as socket,
    ):
        await socket.send(json.dumps(_HEARTBEAT))
        await _seen(server, 1)
        await asyncio.sleep(.12)
        await _ping(socket)
        assert server.clients == 1
        initial = (await _state(logged_in))["reverse_ws"]
        assert initial["current_binding"]["clients"] == 0
        assert initial["listener_history"]["last_heartbeat_reported_online"] is True
        await socket.send(json.dumps({**_HEARTBEAT, "status": {"online": False}}))
        await _seen(server, 2)
        offline = (await _state(logged_in))["reverse_ws"]
        assert offline["listener_history"]["last_heartbeat_reported_online"] is False
        assert offline["generation_reconnects"] == 0
        await _ping(socket)  # provider reports account offline but its transport is alive


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_pong_does_not_hide_serial_intake_stall_or_force_reconnect(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bounded fixture models a stalled handler, not observed production history."""
    from ling.kernel import inbound_intake

    entered = asyncio.Event()
    release = asyncio.Event()
    intake = inbound_intake.process_inbound_payload

    async def pause_first(*args, **kwargs):
        if args[2].get("message_id") == 86:
            entered.set()
            await release.wait()
        return await intake(*args, **kwargs)

    monkeypatch.setattr(inbound_intake, "process_inbound_payload", pause_first)
    async with _listener(logged_in, monkeypatch) as (server, uri, _probe):
        assert await _bind(logged_in, 0) == 1
        async with websockets.connect(uri, additional_headers=_HEADERS) as socket:
            try:
                await socket.send(json.dumps(_message(86, "temporarily blocked synthetic event")))
                await asyncio.wait_for(entered.wait(), timeout=1)
                await socket.send(json.dumps(_HEARTBEAT))
                await _ping(socket)
                await asyncio.sleep(.12)
                snapshot = (await _state(logged_in))["reverse_ws"]
                evidence = snapshot["current_binding"]
                assert evidence["last_message_frame_at"] and evidence["processing_frames"] == 1
                assert evidence["last_processing_completed_at"] is None
                assert evidence["last_heartbeat_at"] is None  # app JSON is queued, Pong wasn't
                assert snapshot["generation_reconnects"] == 0 and server.clients == 1
                assert (await _state(logged_in))["events"] == []
            finally:
                release.set()
            await _seen(server, 2)
            assert await onebot_recovery.drain(logged_in.app) == 1
            assert server.status()["listener_history"]["processing_frames"] == 0


async def test_failed_generation_probe_waits_for_positive_db_evidence(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async with _listener(logged_in, monkeypatch) as (server, uri, _probe):
        assert await _bind(logged_in, 0) == 1
        async with websockets.connect(uri, additional_headers=_HEADERS) as socket:
            await socket.send(json.dumps(_HEARTBEAT))
            await _seen(server, 1)
            with monkeypatch.context() as patch:
                async def failing_probe(*args):
                    raise RuntimeError("opaque credential sentinel")

                patch.setattr(onebot_recovery, "capture_receiver_epoch", failing_probe)
                async with asyncio.timeout(1):
                    while not server.status()["generation_lookup_failed"]:
                        await asyncio.sleep(.01)
                result = await logged_in.client.put(
                    STATUS + "/binding", json={"expected_epoch": 1, "rotate_generation": True},
                )
                assert result.status_code == 200 and result.json()["epoch"] == 2
                await asyncio.sleep(.12)
                await _ping(socket)
                assert server.status()["generation_reconnects"] == 0
            await _confirmed_reconnect(socket)
        assert "opaque credential sentinel" not in caplog.text
        assert server.status()["generation_lookup_failed"] is False


async def _scope_with_clients(env: TestEnv, count: int) -> dict:
    async with asyncio.timeout(2):
        while (diagnostics := (await _state(env))["reverse_ws"])["current_binding"]["clients"] != count:
            await asyncio.sleep(.01)
        return diagnostics


async def test_current_status_ignores_old_and_unmatched_heartbeats(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _listener(logged_in, monkeypatch) as (server, uri, _probe):
        assert await _bind(logged_in, 0) == 1
        async with websockets.connect(uri, additional_headers=_HEADERS) as old:
            await old.send(json.dumps(_HEARTBEAT))
            await _seen(server, 1)
            first = (await _scope_with_clients(logged_in, 1))["current_binding"]
            assert first["last_heartbeat_reported_online"] is True
            response = await logged_in.client.put(
                STATUS + "/binding", json={"expected_epoch": 1, "rotate_generation": True},
            )
            assert response.status_code == 200
            # Must immediately use the queried DB epoch, even before the observer closes the peer.
            stale = (await _state(logged_in))["reverse_ws"]
            assert stale["current_binding"]["clients"] == 0
            assert stale["current_binding"]["last_heartbeat_reported_online"] is None
            await _confirmed_reconnect(old)

        async with (
            websockets.connect(uri, additional_headers=_HEADERS) as fresh,
            websockets.connect(uri, additional_headers={**_HEADERS, "X-Self-ID": "123"}) as other,
        ):
            await other.send(json.dumps(_HEARTBEAT))  # correct-looking body cannot prove socket identity
            await fresh.send(json.dumps({**_HEARTBEAT, "self_id": 123}))
            await _seen(server, 3)
            fresh_state = await _scope_with_clients(logged_in, 1)
            assert fresh_state["current_binding"]["received"] == 0
            assert fresh_state["current_binding"]["last_heartbeat_at"] is None
            assert fresh_state["current_binding"]["last_heartbeat_reported_online"] is None
            assert fresh_state["listener_history"]["last_heartbeat_reported_online"] is True

            await fresh.send(json.dumps({**_HEARTBEAT, "status": {"online": False}}))
            await _seen(server, 4)
            primary = (await _scope_with_clients(logged_in, 1))["current_binding"]
            assert primary["last_heartbeat_reported_online"] is False
            async with websockets.connect(uri, additional_headers=_HEADERS) as secondary:
                assert (await _scope_with_clients(logged_in, 2))["current_binding"] == {**primary, "clients": 2}
                await secondary.send(json.dumps(_HEARTBEAT))
                await _seen(server, 5)
                updated = (await _scope_with_clients(logged_in, 2))["current_binding"]
                assert updated["last_heartbeat_reported_online"] is True
                assert updated["last_heartbeat_at"] > primary["last_heartbeat_at"]
            assert (await _scope_with_clients(logged_in, 1))["current_binding"] == primary


async def test_unknown_handshake_epoch_is_not_misreported_or_reconnect_loop(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _listener(logged_in, monkeypatch) as (server, uri, _probe):
        assert await _bind(logged_in, 0) == 1
        real_epoch = onebot_recovery.capture_receiver_epoch

        async def fail_handshake_only(*args):
            task = asyncio.current_task()
            if task and task.get_name() != "onebot-reverse-generation":
                await asyncio.sleep(1)  # actual transport timeout, not DB confirmed absent
            return await real_epoch(*args)

        with monkeypatch.context() as patch:
            patch.setattr(ws_server, "_GENERATION_LOOKUP_TIMEOUT", .03)
            patch.setattr(onebot_recovery, "capture_receiver_epoch", fail_handshake_only)
            for n in range(2):
                async with websockets.connect(uri, additional_headers=_HEADERS) as unproved:
                    await unproved.send(json.dumps(_HEARTBEAT))
                    await _seen(server, n + 1)
                    await asyncio.sleep(.13)
                    await _ping(unproved)
                    evidence = (await _state(logged_in))["reverse_ws"]
                    assert evidence["unproven_clients"] == 1 and evidence["generation_reconnects"] == 0
                    assert evidence["current_binding"]["clients"] == 0
                    assert evidence["current_binding"]["last_heartbeat_at"] is None
        async with websockets.connect(uri, additional_headers=_HEADERS) as fresh:
            await fresh.send(json.dumps(_message(89, "known handshake still works")))
            assert len((await _has_recovery_events(logged_in, 1))["events"]) == 1
            assert (await _scope_with_clients(logged_in, 1))["current_binding"]["last_recovery_accepted_at"]


async def test_account_digest_has_to_match_even_at_same_db_epoch(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_account = "9011002"
    async with _listener(logged_in, monkeypatch):
        assert await _bind(logged_in, 0) == 1

    async with _listener(logged_in, monkeypatch, account=other_account) as (server, uri, _probe):
        headers = {**_HEADERS, "X-Self-ID": other_account}
        async with websockets.connect(uri, additional_headers=headers) as socket:
            await socket.send(json.dumps({**_HEARTBEAT, "self_id": other_account}))
            await _seen(server, 1)
            state = await _state(logged_in)
            assert state["epoch"] == 1
            assert state["reverse_ws"]["listener_history"]["last_heartbeat_reported_online"] is True
            assert state["reverse_ws"]["current_binding"]["clients"] == 0
            assert state["reverse_ws"]["current_binding"]["last_heartbeat_at"] is None
            assert await _bind(logged_in, 1) == 2
            await _confirmed_reconnect(socket)
        async with websockets.connect(uri, additional_headers=headers) as new:
            await new.send(json.dumps({**_HEARTBEAT, "self_id": other_account}))
            await _seen(server, 2)
            current = (await _scope_with_clients(logged_in, 1))["current_binding"]
            assert current["last_heartbeat_reported_online"] is True
