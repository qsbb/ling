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
_HEARTBEAT = {"post_type": "meta_event", "meta_event_type": "heartbeat", "status": {"online": True}}


@asynccontextmanager
async def _listener(env: TestEnv, monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True):
    monkeypatch.setattr(ws_server, "_GENERATION_CHECK_INTERVAL", 0.03, raising=False)
    probe = Probe()
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe.handler)) as adapter:
        connector = _connector(env, adapter)
        if not enabled:
            env.app.state.settings = replace(env.app.state.settings, onebot_recovery_instances=frozenset())
        server = OneBotWsServer(host="127.0.0.1", port=0, app=env.app, connector=connector,
                                token="fixture-ws-token", trusted_instance_key=("onebot", "default"))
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
            assert evidence["clients"] == 1 and evidence["received"] == 2
            assert evidence["last_heartbeat_at"] and evidence["last_message_frame_at"]
            assert evidence["last_recovery_accepted_at"] is None
            assert evidence["last_recovery_rejection_at"]
            assert evidence["last_recovery_reason"] == "transport_unverified"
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
            assert evidence["last_recovery_accepted_at"] > evidence["last_recovery_rejection_at"]
        async with session_scope() as db:
            assert list(await db.scalars(select(Message.text))) == ["new connection only"]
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
        assert initial["last_heartbeat_reported_online"] is True
        await socket.send(json.dumps({**_HEARTBEAT, "status": {"online": False}}))
        await _seen(server, 2)
        offline = (await _state(logged_in))["reverse_ws"]
        assert offline["last_heartbeat_reported_online"] is False
        assert offline["generation_reconnects"] == 0
        await _ping(socket)  # provider reports account offline but its transport is alive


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
                evidence = server.status()["inbound"]
                assert evidence["last_message_frame_at"] and evidence["processing_frames"] == 1
                assert evidence["last_processing_completed_at"] is None
                assert evidence["last_heartbeat_at"] is None  # app JSON is queued, Pong wasn't
                assert evidence["generation_reconnects"] == 0 and server.clients == 1
                assert (await _state(logged_in))["events"] == []
            finally:
                release.set()
            await _seen(server, 2)
            assert await onebot_recovery.drain(logged_in.app) == 1
            assert server.status()["inbound"]["processing_frames"] == 0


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
                    while not server.status()["inbound"]["generation_lookup_failed"]:
                        await asyncio.sleep(.01)
                result = await logged_in.client.put(
                    STATUS + "/binding", json={"expected_epoch": 1, "rotate_generation": True},
                )
                assert result.status_code == 200 and result.json()["epoch"] == 2
                await asyncio.sleep(.12)
                await _ping(socket)
                assert server.status()["inbound"]["generation_reconnects"] == 0
            await _confirmed_reconnect(socket)
        assert "opaque credential sentinel" not in caplog.text
        assert server.status()["inbound"]["generation_lookup_failed"] is False
