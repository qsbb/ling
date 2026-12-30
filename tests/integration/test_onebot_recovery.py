from __future__ import annotations

import asyncio
import hmac
import json
import socket
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
import uvicorn
import websockets
from connectors.onebot.connector import OneBotV11Connector
from connectors.onebot.settings import OneBotConfig
from connectors.onebot.ws_server import OneBotWsServer
from sqlalchemy import func, select, text

from ling.domains.conversation.service import ConversationService
from ling.infra.db import session_scope
from ling.infra.models import Message, OneBotRecoveryInput, OneBotRecoveryRoute, Turn, Window
from ling.kernel import onebot_recovery
from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web
SECRET = "synthetic-adapter-signing-secret"
RECEIVER = "9011001"
SENDER = 9012011
GROUP = 9013011
EVENTS = "/v1/onebot/events"
STATUS = "/v1/onebot/instances/default/recovery"


class Probe:
    def __init__(self, account: str = RECEIVER) -> None:
        self.account = account
        self.actions: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.actions.append(request.url.path)
        assert request.url.host == "loopback-fixture.test"
        assert request.url.path == "/get_login_info", "receive-only must never act on platform"
        return httpx.Response(200, json={"status": "ok", "retcode": 0,
                                         "data": {"user_id": self.account}})


def _connector(env: TestEnv, client: httpx.AsyncClient, account=RECEIVER):
    connector = OneBotV11Connector(OneBotConfig(
        api_base="http://loopback-fixture.test", secret=SECRET, self_id=account,
        instance_id="onebot-synthetic",
    ), http=client)
    env.app.state.onebot_connector = connector
    env.app.state.settings = replace(env.app.state.settings,
                                     onebot_recovery_instances=frozenset({"default"}))
    return connector


async def _bind(env: TestEnv, epoch: int) -> int:
    response = await env.client.put(STATUS + "/binding", json={"expected_epoch": epoch})
    assert response.status_code == 200, response.text
    assert response.json()["replies_enabled"] is False
    return response.json()["epoch"]


def _message(mid: int | None, words: str, *, account=RECEIVER, group=GROUP) -> dict:
    return {"post_type": "message", "message_type": "group", "self_id": account,
            "user_id": SENDER, "group_id": group, "message_id": mid,
            "time": 1_750_000_000, "message": words, "raw_message": words}


def _recall(mid: int) -> dict:
    return {"post_type": "notice", "notice_type": "group_recall", "self_id": RECEIVER,
            "user_id": SENDER, "operator_id": SENDER, "group_id": GROUP,
            "message_id": mid, "time": 1_750_000_001}


async def _send(client: httpx.AsyncClient, payload: dict, *, account=RECEIVER,
                valid=True) -> httpx.Response:
    body = json.dumps(payload).encode()
    sig = hmac.digest(SECRET.encode(), body, "sha1").hex() if valid else "0" * 40
    return await client.post(EVENTS, content=body, headers={
        "content-type": "application/json", "x-self-id": account, "x-signature": f"sha1={sig}",
    })


async def _state(env: TestEnv) -> dict:
    response = await env.client.get(STATUS)
    assert response.status_code == 200, response.text
    return response.json()


@asynccontextmanager
async def _real_http(app):
    """An actual TCP listener, bound only to an OS-assigned loopback port."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", lifespan="off", log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                yield client
        finally:
            server.should_exit = True
            await task


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_http_ws_archive_fallback_projects_once_without_importing_history(logged_in: TestEnv, monkeypatch) -> None:
    env = logged_in
    probe = Probe()
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe.handler)) as adapter:
        connector = _connector(env, adapter)
        assert await _bind(env, 0) == 1
        async with session_scope() as db:
            for n in (1, 2):
                window = Window(id=f"win_history_{n}", actor_id=env.settings.actor_id,
                                subject_id=env.subject_id, persona_id=env.settings.persona_id,
                                channel="onebot", origin_status="unknown", visibility="group_scope",
                                title=f"{connector.instance_id}:group:{GROUP}")
                db.add(window)
                await db.flush()
                db.add(Message(id=f"msg_history_{n}", window_id=window.id,
                               role="user", text=f"forbidden-history-{n}", sequence=1))
        original_receiver = connector.verified_recovery_receiver

        async def cached_receiver(*, refresh=False):
            # The previous archive receiver still resolves, but this socket
            # cannot prove that the live HTTP sender is the same account.
            return None if refresh else await original_receiver()

        monkeypatch.setattr(connector, "verified_recovery_receiver", cached_receiver)
        server = OneBotWsServer(host="127.0.0.1", port=0, app=env.app, connector=connector,
                                token="synthetic-ws-token", trusted_instance_key=("onebot", "default"))
        await server.start()
        try:
            port = server._server.sockets[0].getsockname()[1]
            headers = {"Authorization": "Bearer synthetic-ws-token", "X-Self-ID": RECEIVER}
            async with _real_http(env.app) as http, websockets.connect(
                f"ws://127.0.0.1:{port}", additional_headers=headers,
            ) as websocket:
                message = _message(71, "ordinary durable body")
                # WS-only positive control: the dedup check cannot pass if WS is unwired.
                await websocket.send(json.dumps(_message(70, "socket-only marker")))
                async with asyncio.timeout(5):
                    while len((await _state(env))["events"]) != 1:
                        await asyncio.sleep(.02)
                await websocket.send(json.dumps(message))
                response = await _send(http, message)
                assert response.status_code == 200, response.text
                assert response.json()["status"] == "saved"
                async with asyncio.timeout(5):
                    while len((await _state(env))["events"]) != 2:
                        await asyncio.sleep(.02)
            assert await asyncio.gather(onebot_recovery.drain(env.app), onebot_recovery.drain(env.app)) in (
                [0, 2], [1, 1], [2, 0]
            )
        finally:
            await server.stop()
        result = await _state(env)
        assert result["mode"] == "receive_only" and result["replies_enabled"] is None
        assert "ordinary durable body" not in json.dumps(result)
        async with session_scope() as db:
            rows = list(await db.scalars(select(Message).where(Message.recovery_record_only.is_(True))
                                         .order_by(Message.sequence)))
            assert [row.text for row in rows] == ["socket-only marker", "ordinary durable body"]
            assert [row.sequence for row in rows] == [1, 2]
            assert rows[0].window_id == rows[1].window_id
            assert (await db.scalar(select(func.count(Turn.id)))) == 0
            assert await ConversationService(db).messages_for_prompt(rows[0].window_id) == []
            window_id = rows[0].window_id
            assert (await db.get(Message, "msg_history_1")).text == "forbidden-history-1"
            assert (await db.get(Message, "msg_history_2")).text == "forbidden-history-2"
        resp = await env.client.get(f"/v1/sessions/{window_id}/messages")
        assert resp.status_code == 200 and "ordinary durable body" in resp.text
        resp = await env.client.post(f"/v1/sessions/{window_id}/turns",
                                     json={"client_turn_id": "fake", "text": "reject manual send"})
        assert resp.status_code == 409
        assert probe.actions and set(probe.actions) == {"/get_login_info"}


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_tombstone_before_admission_and_atomic_projection_retry(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        assert (await _send(env.client, _recall(201))).json()["status"] == "withdrawn"
        assert (await _send(env.client, _message(201, "never show"))).json()["status"] == "withdrawn"
        assert (await _state(env))["events"][0]["source"]["sender"] is None  # recall operator is not the author
        assert (await _send(env.client, _message(202, "resume body"))).json()["status"] == "saved"
        async with session_scope() as db:
            queued = await db.scalar(select(OneBotRecoveryInput).where(
                OneBotRecoveryInput.platform_id == "202"))
            assert queued.ciphertext and "resume body" not in queued.ciphertext
            assert (await db.scalar(select(func.count(Message.id)))) == 0

        attach = onebot_recovery._attach_projection

        async def die_after_row_before_commit(*args, **kwargs):
            await attach(*args, **kwargs)
            raise RuntimeError("isolated failure between attach and commit")

        with monkeypatch.context() as m:
            m.setattr(onebot_recovery, "_attach_projection", die_after_row_before_commit)
            with pytest.raises(RuntimeError):
                await onebot_recovery.drain(env.app)
        async with session_scope() as db:
            assert (await db.scalar(select(func.count(Message.id)))) == 0
            assert (await db.scalar(select(func.count(OneBotRecoveryInput.id))
                                   .where(OneBotRecoveryInput.status == "saved"))) == 1
        assert await onebot_recovery.drain(env.app) == 1
        assert await onebot_recovery.drain(env.app) == 0
        assert (await _send(env.client, _recall(202))).json()["status"] == "withdrawn"
        async with session_scope() as db:
            msg = await db.scalar(select(Message))
            assert msg.text == "" and msg.retracted_at is not None and not msg.retracted_after_seen
            assert not (await db.scalar(select(func.count(OneBotRecoveryInput.id))
                                        .where(OneBotRecoveryInput.ciphertext.is_not(None))))


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_one_unreadable_head_only_pauses_its_group(logged_in: TestEnv) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        epoch = await _bind(env, 0)
        for mid, group in [(801, GROUP), (802, GROUP), (803, GROUP + 1), (804, GROUP + 1)]:
            assert (await _send(env.client, _message(mid, f"body {mid}", group=group))).json()["status"] == "saved"
        async with session_scope() as db:
            first = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.platform_id == "801"))
            original = first.ciphertext
            first.ciphertext = "temporarily unreadable"

        response = await env.client.post(STATUS + "/replay", json={"expected_epoch": epoch})
        assert response.is_success and response.json()["handled"] == 2
        async with session_scope() as db:
            rows = list(await db.scalars(select(OneBotRecoveryInput).order_by(OneBotRecoveryInput.ordinal)))
            assert [r.status for r in rows] == ["saved", "saved", "projected", "projected"]
            assert [r.reason for r in rows] == ["payload_unavailable", None, None, None]
            assert rows[0].ciphertext and rows[1].ciphertext
            assert list(await db.scalars(select(Message.text).order_by(Message.sequence))) == ["body 803", "body 804"]
            rows[0].ciphertext = original

        assert sum(await asyncio.gather(onebot_recovery.drain(env.app), onebot_recovery.drain(env.app))) == 2
        async with session_scope() as db:
            pairs = list((await db.execute(select(OneBotRecoveryInput, Message)
                .join(Message, Message.id == OneBotRecoveryInput.message_id)
                .order_by(OneBotRecoveryInput.ordinal))).all())
            assert [m.sequence for _, m in pairs] == [1, 2, 1, 2]
            assert [m.text for _, m in pairs] == [f"body {mid}" for mid in range(801, 805)]
            assert len({m.window_id for _, m in pairs}) == 2
            assert all(r.status == "projected" and r.reason is None and not r.ciphertext for r, _ in pairs)
            assert all(m.recovery_record_only for _, m in pairs)
            assert await db.scalar(select(func.count(Turn.id))) == 0
        assert await onebot_recovery.drain(env.app) == 0


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_repeated_small_replay_batches_pass_multiple_blocked_groups(logged_in: TestEnv) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        for mid, group in [(810, GROUP), (811, GROUP), (812, GROUP + 1), (813, GROUP + 2)]:
            assert (await _send(env.client, _message(mid, str(mid), group=group))).json()["status"] == "saved"
        async with session_scope() as db:
            for row in await db.scalars(select(OneBotRecoveryInput).where(
                OneBotRecoveryInput.platform_id.in_(["810", "812"]),
            )):
                row.ciphertext = "temporarily unreadable"

        assert [await onebot_recovery.drain(env.app, max_per_instance=1) for _ in range(3)] == [0, 0, 1]
        async with session_scope() as db:
            assert list(await db.scalars(select(Message.text))) == ["813"]
            expired = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.platform_id == "812"))
            expired.received_at -= timedelta(hours=25)
        assert (await _send(env.client, _recall(810))).json()["status"] == "withdrawn"
        assert await onebot_recovery.drain(env.app) == 2
        async with session_scope() as db:
            rows = list(await db.scalars(select(OneBotRecoveryInput).order_by(OneBotRecoveryInput.ordinal)))
            assert [(r.status, r.reason) for r in rows] == [
                ("withdrawn", "platform_recall"), ("projected", None),
                ("discarded", "retention_elapsed"), ("projected", None),
            ]
            assert not any(r.ciphertext for r in rows)
            assert sorted(await db.scalars(select(Message.text))) == ["811", "813"]


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_projection_does_not_attach_to_unrelated_window_or_block_neighbor(logged_in: TestEnv) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        epoch = await _bind(env, 0)
        for mid, group in [(820, GROUP), (821, GROUP + 1)]:
            assert (await _send(env.client, _message(mid, str(mid), group=group))).json()["status"] == "saved"
        async with session_scope() as db:
            window = Window(id="win_unrelated", actor_id=env.settings.actor_id, subject_id=env.subject_id,
                            persona_id=env.settings.persona_id, channel="onebot", origin_status="unknown",
                            visibility="group_scope", title="ordinary group")
            db.add(window)
            await db.flush()
            route = await db.scalar(select(OneBotRecoveryRoute).where(OneBotRecoveryRoute.group_id == str(GROUP)))
            route.window_id = window.id

        assert await onebot_recovery.drain(env.app) == 1
        async with session_scope() as db:
            first = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.platform_id == "820"))
            assert (first.status, first.reason, first.message_id) == ("saved", "window_mismatch", None)
            assert first.ciphertext
            assert list(await db.scalars(select(Message.text))) == ["821"]
        assert await onebot_recovery.drain(env.app, max_per_instance=1) == 0
        async with session_scope() as db:
            route = await db.scalar(select(OneBotRecoveryRoute).where(OneBotRecoveryRoute.group_id == str(GROUP)))
            route.window_id = None
        assert await onebot_recovery.drain(env.app, only_epoch=epoch + 1) == 0
        assert await onebot_recovery.drain(env.app, only_epoch=epoch) == 1
        async with session_scope() as db:
            assert not await db.scalar(select(Message).where(Message.window_id == "win_unrelated"))
            assert sorted(await db.scalars(select(Message.text))) == ["820", "821"]
            assert not await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.reason.is_not(None)))


@pytest.mark.usefixtures("manual_onebot_projection")
@pytest.mark.parametrize(("mid", "note"), [(830, "fresh_accepted"), (831, "model_silence"), (None, "missing_platform_id")])
async def test_projection_keeps_the_delivery_or_identity_note_on_retry(logged_in: TestEnv, mid, note) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        assert (await _send(env.client, _message(mid, "one record"))).json()["status"] == "saved"
        async with session_scope() as db:
            first = await db.scalar(select(OneBotRecoveryInput))
            if mid is not None:
                first.reason = note
            original = first.ciphertext
            first.ciphertext = "temporarily unreadable"
        assert await onebot_recovery.drain(env.app) == 0
        async with session_scope() as db:
            first = await db.scalar(select(OneBotRecoveryInput))
            if mid is not None:
                assert first.reason == note
            first.ciphertext = original
        assert await onebot_recovery.drain(env.app) == 1
        async with session_scope() as db:
            first = await db.scalar(select(OneBotRecoveryInput))
            assert (first.status, first.reason, first.ciphertext) == ("projected", note, None)


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_rebind_owner_gate_transport_claim_and_missing_id(logged_in: TestEnv) -> None:
    env = logged_in
    probe = Probe()
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe.handler)) as adapter:
        _connector(env, adapter)
        assert (await _send(env.client, _message(150, "not yet enabled"))).json()["accepted"] is False
        assert await _bind(env, 0) == 1
        assert (await _send(env.client, _message(151, "bad signature"), valid=False)).status_code == 403
        assert (await _send(env.client, _message(151, "bad body account", account="9011002"))).json()["accepted"] is False
        assert (await _send(env.client, _message(151, "rebind must discard"))).json()["accepted"]
        original = (await _state(env))["events"][0]["source"]
        assert original["platform"] == "onebot" and original["instance"] == "default"
        assert len({original[k] for k in ("connected_account", "sender", "room", "platform_message")}) == 4
        assert not any(value in json.dumps(original) for value in (RECEIVER, str(SENDER), str(GROUP)))
        probe.account = "9011002"
        _connector(env, adapter, account=probe.account)
        response = await _send(env.client, _message(151, "pre-confirmation", account=probe.account), account=probe.account)
        assert not response.json()["accepted"]
        assert await onebot_recovery.drain(env.app) == 0
        assert await _bind(env, 1) == 2
        for _ in range(2):
            response = await _send(env.client, _message(None, "identical without platform ID", account=probe.account),
                                   account=probe.account)
            assert response.json()["status"] == "saved" and not response.json()["stable_id"]
        assert await onebot_recovery.drain(env.app) == 2
        result = await _state(env)
        assert [evt["state"] for evt in result["events"]] == ["projected", "projected", "discarded"]
        assert {evt["epoch"] for evt in result["events"]} == {1, 2}
        new, other_new, old = [evt["source"] for evt in result["events"]]
        assert old == original  # never attach current receiver to old history
        assert new == other_new and new["platform_message"] is None
        assert all(new[k] != old[k] for k in ("connected_account", "sender", "room"))
        async with session_scope() as db:
            assert (await db.scalar(select(func.count(OneBotRecoveryRoute.id)))) == 2
            assert [m.text for m in await db.scalars(select(Message).order_by(Message.sequence))] == [
                "identical without platform ID", "identical without platform ID",
            ]


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_deny_at_admission_and_recheck_before_projection(logged_in: TestEnv) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        assert (await _send(env.client, _message(601, "was allowed when saved"))).json()["status"] == "saved"
        env.app.state.settings = replace(env.app.state.settings, access_mode="blacklist",
                                         access_list=frozenset({str(SENDER)}))
        denied = (await _send(env.client, _message(602, "new input rejected"))).json()
        assert denied["reason"] == "access_denied" and not denied["accepted"]
        assert await onebot_recovery.drain(env.app) == 1
        state = await _state(env)
        assert [row["reason"] for row in state["events"]] == ["access_revoked"]
        async with session_scope() as db:
            assert (await db.scalar(select(func.count(Message.id)))) == 0
            assert (await db.scalar(select(func.count(OneBotRecoveryInput.id))
                                   .where(OneBotRecoveryInput.ciphertext.is_not(None)))) == 0


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_http_ack_is_not_sent_on_failed_storage(logged_in: TestEnv,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        record = onebot_recovery._record

        async def fail_before_commit(*args, **kwargs):
            await record(*args, **kwargs)
            raise RuntimeError("isolated failure before commit")

        with monkeypatch.context() as m:
            m.setattr(onebot_recovery, "_record", fail_before_commit)
            response = await _send(env.client, _message(235, "never acknowledged"))
            assert response.status_code == 503
            assert response.json()["status"] == "not_saved" and not response.json()["accepted"]
        assert (await _state(env))["events"] == []
        assert (await _send(env.client, _message(235, "valid redelivery"))).json()["status"] == "saved"
        assert await onebot_recovery.drain(env.app) == 1


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_existing_socket_and_owner_guard_cannot_cross_receiver_epoch(
    logged_in: TestEnv, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.domains.identity.service import IdentityService

    env = logged_in
    probe = Probe()
    async with httpx.AsyncClient(transport=httpx.MockTransport(probe.handler)) as adapter:
        original = _connector(env, adapter)
        await _bind(env, 0)
        server = OneBotWsServer(host="127.0.0.1", port=0, app=env.app, connector=original,
                                token="synthetic-ws-token", trusted_instance_key=("onebot", "default"))
        # Exercise the interval before the next periodic check, then let the
        # real observer close the peer. A fast reconnect must not mask admission.
        check_generation = asyncio.Event()
        observe = server._watch_recovery_generation

        async def observe_after_frame() -> None:
            await check_generation.wait()
            await observe()

        monkeypatch.setattr(server, "_watch_recovery_generation", observe_after_frame)
        await server.start()
        try:
            port = server._server.sockets[0].getsockname()[1]
            headers = {"Authorization": "Bearer synthetic-ws-token", "X-Self-ID": RECEIVER}
            async with websockets.connect(f"ws://127.0.0.1:{port}", additional_headers=headers) as websocket:
                # The live socket has authority in epoch one. Wait for the ordinary
                # message, not just the claim that is committed before it is attached.
                await websocket.send(json.dumps({
                    **_message(403, "authenticated in epoch one"),
                    "sender": {"nickname": "fixture sender", "card": "", "role": "member"},
                }))
                async with asyncio.timeout(10):
                    events = (await _state(env))["events"]
                    while not events or not events[0]["message_id"]:
                        await asyncio.sleep(.02)
                        events = (await _state(env))["events"]
                first, = events
                assert (first["epoch"], first["state"]) == (1, "ordinary_claimed"), first
                probe.account = "9011002"
                _connector(env, adapter, account=probe.account)
                assert await _bind(env, 1) == 2
                probe.account = RECEIVER
                _connector(env, adapter)
                assert await _bind(env, 2) == 3
                await websocket.send(json.dumps(_message(404, "old socket must not regain access")))
                async with asyncio.timeout(5):
                    while not (history := server.status()["listener_history"])["last_recovery_rejection_at"]:
                        await asyncio.sleep(.02)
                assert history["last_recovery_reason"] == "receiver_not_bound"
                check_generation.set()
                async with asyncio.timeout(10):
                    await websocket.wait_closed()
                assert websocket.close_code == 1012
                assert websocket.close_reason == "onebot receiver generation changed"
            async with asyncio.timeout(5):
                while server.clients:
                    await asyncio.sleep(.02)
        finally:
            await server.stop()
        assert await onebot_recovery.drain(env.app) == 0
        state = await _state(env)
        assert state["epoch"] == 3
        assert [event["event_id"] for event in state["events"]] == [first["event_id"]]
        marker = "new session permitted"
        ack = (await _send(env.client, _message(405, marker))).json()
        assert ack["accepted"] and ack["status"] == "saved", ack
        assert await onebot_recovery.drain(env.app) == 1
        # The archive ACL applies to this projection; the earlier live message
        # is intentionally in an ordinary window and must not be selected.
        events_by_id = {event["event_id"]: event for event in (await _state(env))["events"]}
        archive = events_by_id[ack["event_id"]]
        assert (archive["epoch"], archive["state"]) == (3, "projected"), archive
        window_id = archive["window_id"]
        assert window_id and window_id != first["window_id"]
        async with session_scope() as db:
            live = await db.get(Message, first["message_id"])
            assert live is not None and not live.recovery_record_only
            projected = await db.get(Message, archive["message_id"])
            assert projected is not None and projected.window_id == window_id
            assert projected.recovery_record_only and projected.text == marker
            await IdentityService(db).create_user(username="recovery-member", password="fixture-member-pass",
                                                   role="member", subject_id=env.subject_id)
        owner_messages = await env.client.get(f"/v1/sessions/{window_id}/messages")
        assert owner_messages.status_code == 200 and marker in owner_messages.text
        transport = httpx.ASGITransport(app=env.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver", headers={"Origin": "http://testserver"}
        ) as outsider:
            login = await outsider.post("/v1/auth/login",
                                       json={"username": "recovery-member", "password": "fixture-member-pass"})
            assert login.status_code == 200
            assert (await outsider.get(STATUS)).status_code == 403
            assert (await outsider.put(STATUS + "/binding", json={"expected_epoch": 3})).status_code == 403
            assert (await outsider.get(f"/v1/sessions/{window_id}/messages")).status_code == 404
            assert (await outsider.get(f"/v1/sessions/{window_id}")).status_code == 404
            assert (await outsider.delete(f"/v1/sessions/{window_id}")).status_code == 404
            sessions = await outsider.get("/v1/sessions")
            assert sessions.status_code == 200 and window_id not in sessions.text


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_archive_and_owner_replay_do_not_merge_or_duplicate(logged_in: TestEnv) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        assert (await _send(env.client, _message(341, "before archive"))).json()["status"] == "saved"
        replay = await env.client.post(STATUS + "/replay", json={"expected_epoch": 1})
        assert replay.status_code == 200 and replay.json()["handled"] == 1
        first = (await _state(env))["events"][0]
        archived = await env.client.delete(f"/v1/sessions/{first['window_id']}")
        assert archived.status_code == 200
        repeat = (await _send(env.client, _message(341, "before archive"))).json()
        assert repeat["status"] == "projected" and repeat["duplicate"]
        assert (await _send(env.client, _message(342, "after archive"))).json()["status"] == "saved"
        assert await onebot_recovery.drain(env.app) == 1
        after, before = (await _state(env))["events"]
        assert before["window_id"] == first["window_id"] and after["window_id"] != before["window_id"]
        async with session_scope() as db:
            assert await db.scalar(select(func.count(OneBotRecoveryRoute.id))) == 1
            assert await db.scalar(select(func.count(Message.id))) == 2


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_sigkill_after_projection_flush_recovers_in_new_process(logged_in: TestEnv) -> None:
    import os
    import signal
    import sys

    if sys.platform == "win32":
        pytest.skip("POSIX SIGKILL fixture")
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        assert await _bind(env, 0) == 1
        ack = await _send(env.client, _message(800, "committed before the worker crash"))
        assert ack.json()["status"] == "saved"

    worker = r"""
import asyncio
import json
import os
import signal
import sys
from types import SimpleNamespace

from ling.config import Settings
from ling.infra.db import dispose_engine, init_engine
from ling.infra.security import SecretBox
from ling.kernel import onebot_recovery

class VerifiedFixture:
    async def verified_recovery_receiver(self):
        return '9011001'

async def main():
    cfg = json.load(sys.stdin)
    crash = cfg.pop('crash')
    settings = Settings(**cfg, onebot_recovery_instances=frozenset({'default'}), access_mode='off')
    init_engine(settings)
    app = SimpleNamespace(state=SimpleNamespace(settings=settings, secret_box=SecretBox(settings),
                                                onebot_connector=VerifiedFixture()))
    if crash:
        attach = onebot_recovery._attach_projection
        async def interrupted(*args, **kwargs):
            await attach(*args, **kwargs)
            print('message_flushed_before_commit', flush=True)
            os.kill(os.getpid(), signal.SIGKILL)
        onebot_recovery._attach_projection = interrupted
    count = await onebot_recovery.drain(app)
    print(f'projected={count}', flush=True)
    await dispose_engine()

asyncio.run(main())
"""

    async def isolated_worker(*, crash: bool):
        cfg = {k: getattr(env.settings, k) for k in
               ("database_url", "db_search_path", "root_key", "actor_id", "persona_id")}
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", worker, env={"PATH": os.defpath, "PYTHONPATH": os.pathsep.join(sys.path)},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(10):
            out, errors = await child.communicate(json.dumps({**cfg, "crash": crash}).encode())
        return child.returncode, out, errors

    code, out, errors = await isolated_worker(crash=True)
    assert code == -signal.SIGKILL and b"message_flushed_before_commit" in out, errors
    async with session_scope() as db:
        assert await db.scalar(select(func.count(Message.id))) == 0
        saved = await db.scalar(select(OneBotRecoveryInput).where(OneBotRecoveryInput.id == ack.json()["event_id"]))
        assert saved.status == "saved" and saved.ciphertext
    code, out, errors = await isolated_worker(crash=False)
    assert code == 0 and out == b"projected=1\n", errors
    code, out, errors = await isolated_worker(crash=False)
    assert code == 0 and out == b"projected=0\n", errors
    async with session_scope() as db:
        projected = await db.scalar(select(Message))
        assert projected.text == "committed before the worker crash"
        assert projected.recovery_record_only
        assert await db.scalar(select(func.count(Turn.id))) == 0


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_detached_archive_requires_current_actor_and_owner_even_with_switch_off(logged_in: TestEnv) -> None:
    from types import SimpleNamespace
    from typing import cast

    from fastapi import Request

    from ling.api.deps import AuthContext
    from ling.api.routes.chat import SendTurnBody, send_transcribed_turn
    from ling.contracts.errors import LingError
    from ling.domains.identity.service import IdentityService
    from ling.infra.models import User
    from ling.settings.service import ConfigService

    env = logged_in
    marker = "sealed synthetic archive marker 714"
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        assert (await _send(env.client, _message(714, marker))).json()["accepted"]
        assert await onebot_recovery.drain(env.app) == 1
        event = (await _state(env))["events"][0]
        assert (await _send(env.client, _message(715, "stays pending"))).json()["accepted"]
        async with session_scope() as db:
            archive = await db.get(Window, event["window_id"])
            assert archive is not None and archive.subject_id == f"qrecwin:{archive.id}"
            assert archive.recovery_owner_subject_id == env.subject_id
            assert not await db.scalar(select(User.id).where(User.subject_id == archive.subject_id))
            identities = IdentityService(db)
            await identities.create_user(username="same-subject-admin", password="synthetic-password",
                                         subject_id=env.subject_id, role="admin")
            await identities.create_user(username="other-subject-owner", password="synthetic-password",
                                         role="owner")

        window = f"/v1/sessions/{event['window_id']}"
        app_settings = env.app.state.settings
        env.app.state.settings = replace(app_settings, onebot_recovery_instances=frozenset())
        info = (await env.client.get(window)).json()
        assert info["receive_only"] and info["subject_id"] == env.subject_id
        assert (await env.client.get("/v1/sessions")).is_success
        assert event["window_id"] in (await env.client.get("/v1/sessions")).text
        shown = await env.client.get(window + "/messages")
        assert shown.status_code == 200 and marker in shown.text and event["message_id"] in shown.text
        assert (await env.client.post(window + "/pin", json={"pinned": True})).status_code == 200
        assert (await env.client.patch(window, json={"title": "local archive label"})).status_code == 200
        assert (await env.client.post(window + "/turns",
                                      json={"text": "no", "client_turn_id": "no"})).status_code == 409
        # The stock Web transcription worker supplies this exact subject-only
        # context. It has no owner role even when the subject is the bound owner.
        async with session_scope() as db:
            request = Request({"type": "http", "app": env.app, "path": "/v1/asr/internal", "headers": []})
            auth = cast(AuthContext, SimpleNamespace(user=SimpleNamespace(subject_id=env.subject_id)))
            with pytest.raises(LingError) as blocked:
                await send_transcribed_turn(
                    event["window_id"], SendTurnBody(client_turn_id="asr:fixture", text="no archive write"),
                    request, auth, ConversationService(db, actor_id=env.settings.actor_id),
                    env.app.state.router, ConfigService(db, env.app.state.secret_box), env.settings,
                )
            assert blocked.value.status_code == 404
            assert not await db.scalar(select(Turn.id).where(Turn.window_id == event["window_id"]))
        assert (await env.client.post(f"/v1/turns/{event['message_id']}/retry")).status_code == 404
        for memory in ("/v1/memory", "/v1/memory/graph"):
            response = await env.client.get(memory)
            assert response.status_code == 200 and marker not in response.text
        replay = await env.client.post(STATUS + "/replay", json={"expected_epoch": 1})
        assert replay.status_code == 200 and replay.json()["handled"] == 0
        assert (await _state(env))["enabled"] is False

        for username, expected_diagnostic in (
            ("same-subject-admin", 403), ("other-subject-owner", 404),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=env.app), base_url="http://testserver",
                headers={"Origin": "http://testserver"},
            ) as outsider:
                assert (await outsider.post("/v1/auth/login", json={
                    "username": username, "password": "synthetic-password",
                })).status_code == 200
                assert (await outsider.get(window)).status_code == 404
                assert (await outsider.get(window + "/messages")).status_code == 404
                assert (await outsider.get(STATUS)).status_code == expected_diagnostic
                assert event["window_id"] not in (await outsider.get("/v1/sessions")).text
        env.app.state.settings = replace(env.app.state.settings, actor_id="other-test-actor")
        assert (await env.client.get(window)).status_code == 404
        assert (await env.client.get(window + "/messages")).status_code == 404
        assert event["window_id"] not in (await env.client.get("/v1/sessions")).text
        env.app.state.settings = app_settings
        # Real recall still hits the exact projected row, no body or reappearance.
        assert (await _send(env.client, _recall(714))).json()["status"] == "withdrawn"
        assert marker not in (await env.client.get(window + "/messages")).text
        assert (await _send(env.client, _message(714, marker))).json()["status"] == "withdrawn"


async def test_database_reserves_archive_identity_and_rejects_old_unsafe_write(logged_in: TestEnv) -> None:
    from sqlalchemy.exc import IntegrityError

    from ling.infra.models import Subject, User

    env = logged_in
    rows = (
        (Subject(id="qrecwin:existing-archive", display_name="reserved"), "ck_subjects_no_archive_subject"),
        (User(id="bad_user", username="bad-user", password_hash="fixture", role="owner",
              subject_id="qrecwin:existing-archive"), "ck_users_no_archive_subject"),
        (Window(id="win_unsafe_legacy_write", subject_id=env.subject_id, actor_id=env.settings.actor_id,
                persona_id=env.settings.persona_id, channel="onebot", visibility="admin_only",
                origin_status="unknown", connector_window_ref="recovery/fake-source/fake-input"),
         "ck_windows_recovery_acl"),
    )
    for row, constraint in rows:
        with pytest.raises(IntegrityError, match=constraint):
            async with session_scope() as db:
                db.add(row)
                await db.flush()


async def test_archive_acl_schema_guard_refuses_unprotected_database(logged_in: TestEnv) -> None:
    async with session_scope() as db:
        conn = await db.connection()
        await onebot_recovery.require_archive_acl_schema(conn)
        tx = await conn.begin_nested()
        try:
            await conn.execute(text("ALTER TABLE users DROP CONSTRAINT ck_users_no_archive_subject"))
            with pytest.raises(RuntimeError, match="0115_recovery_archive_acl"):
                await onebot_recovery.require_archive_acl_schema(conn)
        finally:
            await tx.rollback()
        await onebot_recovery.require_archive_acl_schema(conn)


@pytest.mark.usefixtures("manual_onebot_projection")
async def test_source_ids_only_describe_the_admitted_sender_group_and_message(logged_in: TestEnv) -> None:
    env = logged_in
    async with httpx.AsyncClient(transport=httpx.MockTransport(Probe().handler)) as adapter:
        _connector(env, adapter)
        await _bind(env, 0)
        async def admit(payload: dict) -> dict:
            response = await _send(env.client, payload)
            assert response.json()["accepted"], response.text
            return (await _state(env))["events"][0]["source"]

        original = await admit(_message(701, "first synthetic message"))
        other_author = await admit({**_message(702, "second synthetic message"), "user_id": SENDER + 1})
        other_group = await admit(_message(701, "same numeric message id in another group", group=GROUP + 1))
        assert original["connected_account"] == other_author["connected_account"] == other_group["connected_account"]
        assert other_author["sender"] != original["sender"] == other_group["sender"]
        assert other_group["room"] != original["room"] == other_author["room"]
        assert len({r["platform_message"] for r in (original, other_author, other_group)}) == 3

        # Schema rollback removes labels only, even with nonempty real receipts, windows
        # and projections. Re-upgrade may not infer historical tags from this binding.
        import runpy
        from pathlib import Path

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        assert await onebot_recovery.drain(env.app) == 3
        before = (await _state(env))["events"]
        migration = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                                   "migrations/versions/0116_onebot_source_labels.py"))

        def downgrade_and_upgrade(conn):
            with Operations.context(MigrationContext.configure(conn)):
                migration["downgrade"]()
                assert conn.scalar(text("SELECT count(*) FROM onebot_recovery_inputs")) == 3
                assert conn.scalar(text("SELECT count(*) FROM messages WHERE recovery_record_only")) == 3
                assert conn.scalar(text("SELECT count(*) FROM windows WHERE recovery_owner_subject_id IS NOT NULL")) == 2
                migration["upgrade"]()

        async with session_scope() as db:
            await (await db.connection()).run_sync(downgrade_and_upgrade)
        after = (await _state(env))["events"]
        assert after == [{**evt, "source": None} for evt in before]
        duplicate = await _send(env.client, _message(701, "duplicate", group=GROUP + 1))
        assert duplicate.json()["duplicate"] and (await _state(env))["events"][0]["source"] is None
