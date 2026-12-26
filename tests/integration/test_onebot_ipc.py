"""Real local IPC, independent workers and a loopback OneBot peer, no external services."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from dataclasses import asdict, replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
import websockets
from pydantic import TypeAdapter
from sqlalchemy import select

from ling.capabilities.onebot_ipc_effects import Source, once
from ling.contracts.v1 import DeliveryReceipt, DeliveryState
from ling.domains.goals.service import GoalsService
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import OneBotEffectAttempt, Window, utcnow
from ling.kernel import onebot_ipc as ipc
from ling.ports.channel import ChannelError, ChannelErrorKind, OutboundMessage

pytestmark = pytest.mark.w0_web
ACCOUNT = "100200300"
TARGET = "200300400"
INSTANCE = "ipcworker"
SETTINGS = "/v1/settings/connectors/onebot"


@contextlib.asynccontextmanager
async def _live(env, port, *, token=None):
    api = env.client
    resp = await api.post(
        SETTINGS + "/instances",
        json={
            "instance_id": INSTANCE,
            "display_name": "日常",
            "enabled": True,
        },
    )
    assert resp.status_code == 201, resp.text
    saved = await api.put(
        SETTINGS + "?instance_id=" + INSTANCE,
        headers={"If-Match": "0"},
        json={
            "set": {
                "LING_ONEBOT_TRANSPORT": "reverse_ws",
                "LING_ONEBOT_WS_LISTENER": "dedicated",
                "LING_ONEBOT_SELF_ID": ACCOUNT,
                "LING_ONEBOT_WS_HOST": "127.0.0.1",
                "LING_ONEBOT_WS_PORT": str(port),
                **({"LING_ONEBOT_WS_TOKEN": token} if token else {}),
                "LING_ONEBOT_PROACTIVE": True,
            }
        },
    )
    assert saved.status_code == 202 and saved.json()["state"] == "active", saved.text
    connector = env.app.state.connector_runtime.connector("onebot", INSTANCE)
    async with _peer(connector, port, token=token) as (_, frames):
        yield connector, frames


@contextlib.asynccontextmanager
async def _peer(connector, port, *, token=None):
    frames = []
    headers = {"X-Client-Role": "Universal", "X-Self-ID": ACCOUNT}
    if token:
        headers["Authorization"] = "Bearer " + token
    async with websockets.connect(
        f"ws://127.0.0.1:{port}",
        proxy=None,
        additional_headers=headers,
    ) as peer:

        async def respond():
            async for raw in peer:
                frame = json.loads(raw)
                frames.append(frame)
                await peer.send(
                    json.dumps(
                        {
                            "echo": frame["echo"],
                            "retcode": 0,
                            "status": "ok",
                            "data": {"message_id": 42}
                            if frame["action"] in ("send_private_msg", "send_group_msg")
                            else {"user_id": int(ACCOUNT)},
                        }
                    )
                )

        task = asyncio.create_task(respond())
        try:
            async with asyncio.timeout(3):
                while not connector.ws_transport.ready:
                    await asyncio.sleep(0.01)
            yield peer, frames
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def _due(env, connector):
    ref = f"{connector.instance_id}:private:{TARGET}"
    async with session_scope() as db:
        await IdentityService(db).bind_account(
            subject_id=env.subject_id,
            connector_instance=connector.instance_id,
            external_account_id=TARGET,
            proof="proven",
        )
        db.add(
            Window(
                id="w_ipc",
                actor_id=env.settings.actor_id,
                persona_id=env.settings.persona_id,
                subject_id=env.subject_id,
                channel="onebot",
                visibility="subject_private",
                title="自定义标题",
                connector_window_ref=ref,
                platform_account_ref=ACCOUNT,
                origin_status="known",
                origin_scope="onebot",
                origin_instance_id=INSTANCE,
            )
        )
        await db.flush()
        view = await GoalsService(db).create_commitment(
            subject_id=env.subject_id,
            text="该出发了",
            due_at=utcnow() - timedelta(minutes=1),
            window_id="w_ipc",
        )
        return view.commitment_id, ref


async def _dispatch(env):
    code = """
import asyncio
from ling.config import get_settings
from ling.infra.db import init_engine, dispose_engine
from ling.worker import handle_commitment_dispatch

async def main():
    settings = get_settings()
    assert settings.db_search_path and settings.db_search_path.startswith('t_')
    assert settings.database_url.endswith('/ling_test')
    init_engine(settings)
    try:
        await handle_commitment_dispatch({})
    finally:
        await dispose_engine()

asyncio.run(main())
"""
    # Avoid inherited OneBot credentials or unrelated database overrides.
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("LING_")}
    child_env.update(
        LING_ROOT_KEY=env.settings.root_key,
        LING_DATA_DIR=str(env.settings.data_dir),
        LING_DB_SEARCH_PATH=env.schema,
        LING_DATABASE_URL=env.settings.database_url,
        LING_TEST_DATABASE_URL=env.settings.database_url,
        LING_ACCESS_MODE="off",
        LING_ENV="test",
        LING_TEST_MODE="1",
        PYTHONPATH="src:.",
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        env=child_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async with asyncio.timeout(30):
            output, _ = await child.communicate()
            assert child.returncode == 0, output.decode()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_worker_uses_single_live_connection_without_http(logged_in, unused_tcp_port):
    env = logged_in
    async with _live(env, unused_tcp_port) as (connector, frames):
        key, ref = await _due(env, connector)
        before = connector.ws_transport.connection_id
        await asyncio.gather(_dispatch(env), _dispatch(env))
        async with session_scope() as db:
            view = await GoalsService(db).current_commitment(key)
            attempts = list(await db.scalars(select(OneBotEffectAttempt)))
        assert view.state == "delivered", (view, frames)
        assert len(attempts) == 1 and attempts[0].state == "confirmed"
        assert attempts[0].evidence and "该出发了" not in attempts[0].evidence
        assert connector.ws_transport.connection_id == before
        sent = [f["params"] for f in frames if f["action"] == "send_private_msg"]
        assert len(sent) == 1 and str(sent[0]["user_id"]) == TARGET
        assert "该出发了" in str(sent[0]["message"])


async def test_a_rescheduled_reminder_has_its_own_delivery_evidence(logged_in, unused_tcp_port):
    """同一承诺明确改期后需要一份新回执。重复领取不能制造第三份发送记录。"""
    env = logged_in
    async with _live(env, unused_tcp_port) as (connector, frames):
        key, _ = await _due(env, connector)
        await _dispatch(env)
        async with session_scope() as db:
            service = GoalsService(db)
            initial = await service.current_commitment(key)
            assert initial.state == "delivered"
            await service.reschedule(key, utcnow() - timedelta(seconds=1))
        await asyncio.gather(_dispatch(env), _dispatch(env))
        async with session_scope() as db:
            current = await GoalsService(db).current_commitment(key)
            assert current.state == "delivered"
            attempts = list(await db.scalars(select(OneBotEffectAttempt)))
            assert len(attempts) == 2 and all(r.state == "confirmed" for r in attempts)
            assert {r.operation_id for r in attempts} == {
                initial.delivery_operation_id, current.delivery_operation_id,
            }
        sent = [f["params"] for f in frames if f["action"] == "send_private_msg"]
        assert len(sent) == 2 and all(str(item["user_id"]) == TARGET for item in sent)


async def test_heartbeat_requires_current_route_and_live_session(
    logged_in, unused_tcp_port, monkeypatch
):
    env = logged_in
    async with _live(env, unused_tcp_port) as (connector, frames):
        bridge = env.app.state.onebot_ipc
        assert ipc.worker_status(env.app, INSTANCE) == "unconfirmed"
        another = ipc.ApiBridge(env.app)
        await another.start()
        assert not another.server and bridge.server
        before = len(frames)
        monkeypatch.setattr(ipc, "REPORT_EVERY", 0.5)
        task = asyncio.create_task(ipc.report_worker(env.settings))
        try:
            assert await ipc.check_worker(env.app, INSTANCE)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        assert ipc.worker_status(env.app, INSTANCE) == "ready"
        assert [f["action"] for f in frames[before:]] == ["get_login_info"]
        route = next(r for r in await ipc._routes(env.settings) if r["instance"] == INSTANCE)
        transport = ipc.WorkerTransport(env.settings, route)
        transport.connection_id = (await transport.request("inspect", {}))["session"]
        assert transport.connection_id == connector.ws_transport.connection_id
        for invalid in (
            {"actor": "else"},
            {"instance": "else"},
            {"revision": 99},
            {"fingerprint": "wrong"},
            {"account": "1"},
        ):
            with pytest.raises(ChannelError):
                await ipc.WorkerTransport(env.settings, route | invalid).request("inspect", {})
        wrong = replace(env.settings, root_key="different")
        with pytest.raises(ChannelError):
            await ipc.WorkerTransport(wrong, route).request("inspect", {})
        with pytest.raises(ChannelError):
            await transport.call("send_private_msg", {}, timeout=1)
        with pytest.raises(ChannelError):
            await transport.request("send", {"action": "send_private_msg"})
        key, ref = await _due(env, connector)
        msg = OutboundMessage(
            operation_id="op_new", window_ref=ref, text="不同的内容", is_group=False
        )
        origin = Source(env.settings.actor_id, env.subject_id, "commitment", key, 0)
        with pytest.raises(ChannelError):
            await transport.request(
                "send",
                {
                    "message": TypeAdapter(OutboundMessage).dump_python(msg, mode="json"),
                    "source": asdict(origin),
                },
            )
        transport.connection_id = "expired"
        with pytest.raises(ChannelError):
            await transport.call("get_login_info", {}, timeout=1)
        assert [f["action"] for f in frames[before:]] == ["get_login_info"]
        monkeypatch.setattr(ipc, "REPORT_TTL", 0)
        assert ipc.worker_status(env.app, INSTANCE) == "disconnected"


async def test_effect_claim_survives_lost_receipt_and_rebinding(logged_in):
    env = logged_in
    calls = []
    started, finish = asyncio.Event(), asyncio.Event()

    async def send(message):
        calls.append(message.operation_id)
        if message.operation_id == "missing":
            raise ChannelError(ChannelErrorKind.uncertain, "未获确认")
        started.set()
        await finish.wait()
        return DeliveryReceipt(
            receipt_id="r1",
            operation_id=message.operation_id,
            channel="onebot",
            state=DeliveryState.sent,
            observed_at=utcnow(),
            platform_message_id="100",
        )

    connector = SimpleNamespace(
        instance_id="daily",
        configured_account_id=ACCOUNT,
        send=send,
        _ling_instance_key=("onebot", INSTANCE),
    )
    origin = Source(env.settings.actor_id, env.subject_id, "onebot.deferred_reply", "def1", 1)
    msg = OutboundMessage(
        operation_id="first", window_ref=f"daily:private:{TARGET}", text="你好", is_group=False
    )

    async def run(operation_id, kind=origin):
        return await once(
            connector, replace(msg, operation_id=operation_id), kind, settings=env.settings
        )

    first = asyncio.create_task(run("first"))
    try:
        async with asyncio.timeout(3):
            await started.wait()
        with pytest.raises(ChannelError) as error:
            await run("parallel", replace(origin, generation=2))
        assert error.value.kind == ChannelErrorKind.uncertain
    finally:
        finish.set()
        await first
    replay = await run("replayed")
    assert replay.operation_id == "replayed" and replay.platform_message_id == "100"
    connector.configured_account_id = "300400500"
    with pytest.raises(ChannelError):
        await run("rebound")
    for operation in ("missing", "retry"):
        with pytest.raises(ChannelError) as error:
            await run(operation, replace(origin, key="def2"))
        assert error.value.kind == ChannelErrorKind.uncertain
    assert calls == ["first", "missing"]


async def test_reconcile_rejects_ambiguous_consumed_or_rebound_evidence(logged_in):
    from connectors.onebot.connector import (
        HISTORY_MATCH_AFTER_SECONDS,
        HISTORY_MATCH_BEFORE_SECONDS,
    )

    from ling.capabilities.delivery import DeliveryService
    from ling.infra.models import Operation
    from ling.infra.onebot_identity import account_digest as _account_digest

    env = logged_in
    stamp = utcnow()
    span = timedelta(seconds=HISTORY_MATCH_BEFORE_SECONDS + HISTORY_MATCH_AFTER_SECONDS)
    used = []
    results = {
        "old": "1",
        "overlap": "1",
        "outside": "2",
        "collision": "2",
        "other_window": "2",
        "race_a": "3",
        "race_b": "3",
    }

    async def query(q):
        used.append(q.operation_id)
        return DeliveryReceipt(
            operation_id=q.operation_id,
            receipt_id="r1",
            channel="onebot",
            state=DeliveryState.delivered,
            platform_message_id=results[q.operation_id],
            observed_at=utcnow(),
        )

    connector = SimpleNamespace(
        instance_id="daily",
        configured_account_id=ACCOUNT,
        connector_id="onebot",
        _ling_instance_key=("onebot", INSTANCE),
        query_receipt=query,
    )
    p = dict(
        channel="onebot",
        instance="daily",
        target_instance_id=INSTANCE,
        is_group=False,
        onebot_account=_account_digest(ACCOUNT),
        window_ref=f"daily:private:{TARGET}",
        text_digest="same",
    )
    async with session_scope() as db:
        for item, age, digest in (
            ("old", span, "same"),
            ("overlap", timedelta(), "same"),
            ("outside", -span - timedelta(seconds=1), "same"),
            ("collision", timedelta(), "different"),
            ("other_window", timedelta(), "same"),
            ("race_a", timedelta(), "alpha"),
            ("race_b", timedelta(), "beta"),
        ):
            payload = p | {"text_digest": digest}
            if item == "other_window":
                payload["window_ref"] = "daily:private:400500600"
            db.add(
                Operation(
                    id=item,
                    actor_id=env.settings.actor_id,
                    subject_id=env.subject_id,
                    kind="delivery",
                    state="uncertain",
                    payload=payload,
                    created_at=stamp - age,
                )
            )

    async def settle(item):
        async with session_scope() as db:
            result = await DeliveryService(db).reconcile(connector, item)
            return result.state.value

    connector.configured_account_id = "500600700"
    assert await settle("outside") == "uncertain"
    assert not used
    connector.configured_account_id = ACCOUNT
    assert await settle("old") == "uncertain"
    assert await settle("overlap") == "uncertain"
    assert await settle("outside") == "succeeded"
    assert await settle("collision") == "uncertain"
    assert await settle("other_window") == "succeeded"
    race = await asyncio.gather(settle("race_a"), settle("race_b"))
    assert sorted(race) == ["succeeded", "uncertain"]


async def test_blocked_before_send_releases_only_its_own_claim(logged_in):
    from ling.kernel.proactive.dispatch import _SendProbe, _ShareBlocked

    env = logged_in
    sent = []

    async def send(msg):
        sent.append(msg.text)
        if msg.operation_id == "lost":
            raise RuntimeError("missing reply")
        return DeliveryReceipt(
            receipt_id="r4",
            operation_id=msg.operation_id,
            channel="onebot",
            state=DeliveryState.sent,
            observed_at=utcnow(),
            platform_message_id="52",
        )

    async def revoked():
        raise _ShareBlocked(reason="暂停")

    connector = SimpleNamespace(
        instance_id="daily",
        configured_account_id=ACCOUNT,
        send=send,
        _ling_instance_key=("onebot", INSTANCE),
    )
    origin = Source(env.settings.actor_id, env.subject_id, "proactive", "opportunity", 0)
    msg = OutboundMessage(
        operation_id="original", window_ref=f"daily:private:{TARGET}", text="原稿", is_group=False
    )
    blocked = _SendProbe(connector, before_send=revoked)
    with pytest.raises(_ShareBlocked):
        await once(blocked, msg, origin, settings=env.settings)
    assert not blocked.send_attempted and not sent
    revised = replace(msg, operation_id="revised", text="重新决策后的草稿")
    receipt = await once(_SendProbe(connector), revised, origin, settings=env.settings)
    assert receipt.state == DeliveryState.sent
    other = replace(origin, key="second")
    for attempt in (replace(msg, operation_id="lost"), revised):
        with pytest.raises(ChannelError) as exc:
            await once(_SendProbe(connector), attempt, other, settings=env.settings)
        assert exc.value.kind == ChannelErrorKind.uncertain
    assert sent == ["重新决策后的草稿", "原稿"]


async def test_archived_window_receipt_error_is_bounded(logged_in, unused_tcp_port, monkeypatch):
    from ling.capabilities.channels import load_window_connector
    from ling.capabilities.delivery import (
        RECONCILE_MAX_AGE_SECONDS,
        RECONCILE_MAX_ATTEMPTS,
        reconcile_due,
    )
    from ling.domains.goals.delivery_reconcile import reconcile_deliveries
    from ling.infra.models import DeliveryReceiptRow, Operation
    from ling.infra.onebot_identity import account_digest

    env = logged_in
    monkeypatch.setattr("ling.config.get_settings", lambda: env.settings)
    async with _live(env, unused_tcp_port) as (conn, frames):
        _, ref = await _due(env, conn)
        connector = await load_window_connector("onebot", ref, instance_key=("onebot", INSTANCE))

        def operation(key, age=0, attempts=0):
            return Operation(
                id=key, actor_id=env.settings.actor_id, subject_id=env.subject_id,
                kind="delivery", state="uncertain", created_at=utcnow() - timedelta(seconds=age),
                payload=dict(channel="onebot", instance=conn.instance_id, window_ref=ref,
                             target_instance_id=INSTANCE, is_group=False, onebot_account=account_digest(ACCOUNT),
                             text_digest="test", reconcile_attempts=attempts),
            )

        async def run():
            return await reconcile_deliveries(connector_for=lambda _: connector, pause=lambda _: asyncio.sleep(0))

        async with session_scope() as db:
            window = await db.get(Window, "w_ipc")
            window.archived = True
            db.add_all([operation("fresh"), operation("old", RECONCILE_MAX_AGE_SECONDS + 1),
                        operation("last", attempts=RECONCILE_MAX_ATTEMPTS - 1)])

        first = await run()
        assert first.scanned == first.still_uncertain == 3
        assert first.query_errors == 3
        assert first.delivered == first.failed == 0
        assert not (await run()).scanned
        assert not any(f["action"] == "get_friend_msg_history" for f in frames)
        async with session_scope() as db:
            assert not await db.scalar(select(DeliveryReceiptRow))
            for key in ("fresh", "old", "last"):
                op = await db.get(Operation, key)
                assert op.state == "uncertain" and not reconcile_due(op.payload)
                assert op.payload["reconcile_error"] == "unauthorized"
                assert op.payload["reconcile_attempts"] == (RECONCILE_MAX_ATTEMPTS if key == "last" else 1)
                assert bool(op.payload.get("reconcile_expired")) == (key != "fresh")
            window = await db.get(Window, "w_ipc")
            window.archived = False
            op = await db.get(Operation, "fresh")
            op.payload = dict(op.payload, reconcile_next_at=utcnow().isoformat())
        again = await run()
        assert again.scanned == again.still_uncertain == 1 and again.query_errors == 0
        assert [f["action"] for f in frames].count("get_friend_msg_history") == 1
        assert not any(f["action"].startswith("send") for f in frames)
        async with session_scope() as db:
            fresh = await db.get(Operation, "fresh")
            assert "reconcile_error" not in fresh.payload and fresh.payload["reconcile_attempts"] == 2


async def test_receipt_error_respects_concurrent_confirmation_and_survives_rollback(logged_in):
    from ling.domains.goals.delivery_reconcile import reconcile_deliveries
    from ling.infra.models import Operation

    async def resolve(channel, ref, instance):
        if ref == "bad-route":
            raise ChannelError(ChannelErrorKind.unreachable, "private exception detail")
        return SimpleNamespace(connector_id="test", query_receipt=query)

    async def query(request):
        async with session_scope() as db:
            op = await db.get(Operation, request.operation_id)
            op.state = "succeeded"
        raise ChannelError(ChannelErrorKind.uncertain, "private exception detail")

    async with session_scope() as db:
        for ref in ("bad-route", "confirmed"):
            db.add(Operation(id=ref, actor_id=logged_in.settings.actor_id, kind="delivery", state="uncertain",
                             payload={"channel": "test", "target_instance_id": INSTANCE, "window_ref": ref}))

    report = await reconcile_deliveries(connector_for=lambda _: None, connector_for_target=resolve,
                                        pause=lambda _: asyncio.sleep(0))
    assert report.scanned == report.query_errors == 2
    assert report.still_uncertain == report.delivered == 1
    assert "private exception detail" not in str(report.details)
    async with session_scope() as db:
        op = await db.get(Operation, "confirmed")
        assert op.state == "succeeded" and "reconcile_attempts" not in op.payload
        blocked = await db.get(Operation, "bad-route")
        assert blocked.payload["reconcile_attempts"] == 1
        assert blocked.payload["reconcile_error"] == "provider_unavailable"


async def test_receipt_settlement_rollback_does_not_consume_query_budget(logged_in):
    from ling.capabilities.delivery import RECONCILE_MAX_ATTEMPTS, reconcile_due
    from ling.domains.goals.delivery_reconcile import reconcile_deliveries
    from ling.infra.models import DeliveryReceiptRow, Operation

    key = "retry_after_settlement_rollback"
    prior = RECONCILE_MAX_ATTEMPTS - 1
    async with session_scope() as db:
        db.add(Operation(
            id=key, actor_id=logged_in.settings.actor_id, kind="delivery", state="uncertain",
            payload=dict(channel="test", window_ref="fixture", reconcile_attempts=prior),
        ))

    async def query(request):
        return DeliveryReceipt(
            operation_id=request.operation_id, receipt_id="receipt", channel="test",
            state=DeliveryState.delivered, platform_message_id="42", observed_at=utcnow(),
        )

    async def fail_settlement(session, operation, receipt):
        assert operation.state == "succeeded"
        raise RuntimeError("fixture settlement unavailable")

    connector = SimpleNamespace(connector_id="test", query_receipt=query)

    async def run(settle=None):
        return await reconcile_deliveries(
            connector_for=lambda _: connector, pause=lambda _: asyncio.sleep(0), settle_outcome=settle,
        )

    first = await run(fail_settlement)
    assert first.scanned == first.still_uncertain == 1 and first.query_errors == 0
    assert first.settlement_errors == 1
    async with session_scope() as db:
        op = await db.get(Operation, key)
        assert op.state == "uncertain" and reconcile_due(op.payload)
        assert op.payload["reconcile_attempts"] == prior
        assert not await db.scalar(select(DeliveryReceiptRow))
    retry = await run()
    assert retry.delivered == 1 and retry.settlement_errors == 0


async def test_unverifiable_onebot_backlog_does_not_starve_new_receipts(logged_in):
    from ling.capabilities.delivery import RECONCILE_MAX_ATTEMPTS, reconcile_due
    from ling.domains.goals.delivery_reconcile import RECONCILE_BATCH, reconcile_deliveries
    from ling.infra.models import DeliveryReceiptRow, Operation
    from ling.infra.onebot_identity import account_digest

    now = utcnow()
    base = dict(
        channel="onebot", instance="daily", window_ref=f"daily:private:{TARGET}",
        target_instance_id=INSTANCE, is_group=False, text_digest="old",
    )
    queried = []

    async def query(q):
        queried.append(q.operation_id)
        return DeliveryReceipt(
            operation_id=q.operation_id, receipt_id="r1", channel="onebot",
            state=DeliveryState.delivered, platform_message_id="42", observed_at=utcnow(),
        )

    connector = SimpleNamespace(
        instance_id="daily", configured_account_id=ACCOUNT, connector_id="onebot",
        _ling_instance_key=("onebot", INSTANCE), query_receipt=query,
    )

    async def run():
        return await reconcile_deliveries(
            connector_for=lambda _: connector, pause=lambda _: asyncio.sleep(0)
        )

    def operation(key, age, **extra):
        return Operation(
            id=key, actor_id=logged_in.settings.actor_id, subject_id=logged_in.subject_id,
            kind="delivery", state="uncertain", payload=base | extra,
            created_at=now - timedelta(seconds=age),
        )

    async with session_scope() as db:
        # 升级前的记录没有账号摘要，换号也不能向新账号查旧消息。
        db.add_all(operation(f"legacy{i}", 10) for i in range(RECONCILE_BATCH - 1))
        db.add(operation("switched", 10, onebot_account=account_digest("500600700"),
                         reconcile_attempts=RECONCILE_MAX_ATTEMPTS - 1))
        db.add(operation("recent", 0, onebot_account=account_digest(ACCOUNT), text_digest="new"))

    assert (await run()).still_uncertain == RECONCILE_BATCH
    assert not queried
    assert (await run()).delivered == 1
    assert queried == ["recent"]
    async with session_scope() as db:
        legacy = await db.get(Operation, "legacy0")
        switched = await db.get(Operation, "switched")
        assert legacy.state == switched.state == "uncertain"
        assert legacy.payload["reconcile_attempts"] == 1
        assert "reconcile_next_at" in legacy.payload and not reconcile_due(legacy.payload)
        assert switched.payload["reconcile_expired"] and "reconcile_next_at" not in switched.payload
        assert list(await db.scalars(select(DeliveryReceiptRow.operation_id))) == ["recent"]
        # 原扫描只读前五批。队头已有大量过期记录时仍需查到后面的有效投递。
        db.add_all(operation(f"expired{i}", 20, reconcile_expired=True)
                   for i in range(RECONCILE_BATCH * 5))
        db.add_all(operation(f"later{i}", 15, reconcile_next_at=(now + timedelta(hours=1)).isoformat())
                   for i in range(RECONCILE_BATCH * 5))
        db.add(operation("next", 0, onebot_account=account_digest(ACCOUNT),
                         window_ref="daily:private:400500600", text_digest="other"))

    assert (await run()).delivered == 1
    assert queried == ["recent", "next"]


@pytest.mark.parametrize("allowed", [True, False])
async def test_worker_rechecks_access_after_waiting_for_ws_writer(
    logged_in, unused_tcp_port, allowed
):
    """同一笔承诺排队后更新白名单，只有收件人仍获准时才写出。"""
    env = logged_in
    async with _live(env, unused_tcp_port) as (connector, frames):
        key, ref = await _due(env, connector)
        route = next(r for r in await ipc._routes(env.settings) if r["instance"] == INSTANCE)
        transport = ipc.WorkerTransport(env.settings, route)
        transport.connection_id = (await transport.request("inspect", {}))["session"]
        msg = OutboundMessage(
            operation_id="op_queued", window_ref=ref, text="该出发了", is_group=False
        )
        origin = Source(env.settings.actor_id, env.subject_id, "commitment", key, 0)
        payload = {
            "message": TypeAdapter(OutboundMessage).dump_python(msg, mode="json"),
            "source": asdict(origin),
        }
        session = connector.ws_transport.current
        async with session.writer:
            pending = asyncio.create_task(transport.request("send", payload))
            async with asyncio.timeout(5):
                while not any(c.action == "send_private_msg" for c in session.pending.values()):
                    if pending.done():
                        pytest.fail(f"发送没有进入等待队列 {pending.result()}")
                    await asyncio.sleep(0.01)
            saved = await env.client.put(
                "/v1/settings/connectors/access",
                json={"set": {"LING_ACCESS_MODE": "whitelist",
                              "LING_ACCESS_LIST": [TARGET if allowed else "400500600"]}},
            )
            assert saved.status_code == 202 and saved.json()["state"] == "active", saved.text
        if allowed:
            assert (await pending)["state"] == "delivered"
        else:
            with pytest.raises(ChannelError) as failure:
                await pending
            assert failure.value.kind is ChannelErrorKind.unauthorized
        sent = [f for f in frames if f["action"] == "send_private_msg"]
        assert len(sent) == int(allowed)
        async with session_scope() as db:
            attempt = (await db.scalars(select(OneBotEffectAttempt))).one()
            assert attempt.state == ("confirmed" if allowed else "not_written")


@pytest.mark.parametrize("lost", ["ipc", "platform", "wrong_operation", "wrong_binding", "wrong_source"])
async def test_onebot_reconcile_matches_only_the_original_attempt(logged_in, monkeypatch, lost):
    """分别丢掉进程间响应或平台回执，不允许拿另一操作的证据结算。"""
    from ling.capabilities import onebot_ipc_effects as effects
    from ling.capabilities.delivery import DeliveryService
    from ling.infra.models import Operation

    env = logged_in
    monkeypatch.setattr(effects, "get_settings", lambda: env.settings)
    writes, queries = [], []

    def receipt(operation_id, confirmed):
        return DeliveryReceipt(
            operation_id=operation_id, receipt_id="r1", channel="onebot",
            state=DeliveryState.delivered if confirmed else DeliveryState.uncertain,
            observed_at=utcnow(), platform_message_id="42" if confirmed else None,
        )

    async def send(msg):
        writes.append(msg.operation_id)
        if lost == "platform":
            raise ChannelError(ChannelErrorKind.uncertain, "平台未返回回执")
        return receipt(msg.operation_id, True)

    async def query(q):
        queries.append(q.operation_id)
        return receipt(q.operation_id, lost == "platform")

    api = SimpleNamespace(
        instance_id="daily", configured_account_id=ACCOUNT, connector_id="onebot",
        _ling_instance_key=("onebot", "default"), send=send,
    )

    async def forward(msg):
        await once(api, msg, effects.source.get(), settings=env.settings)
        raise ChannelError(ChannelErrorKind.uncertain, "进程间响应丢失")

    worker = SimpleNamespace(
        **(vars(api) | {"send": forward}), _onebot_worker=True, query_receipt=query,
        capabilities=lambda: SimpleNamespace(enabled=True, supports_private=True, max_text_length=200),
    )
    msg = OutboundMessage(operation_id="tmp", window_ref=f"daily:private:{TARGET}",
                          text="约定" if lost == "platform" else "", is_group=False)
    async with session_scope() as db:
        result = await DeliveryService(db).deliver(
            connector=worker, message=msg, actor_id=env.settings.actor_id, subject_id=env.subject_id,
            payload_extra={"source": "commitment", "commitment_id": "reminder"},
        )
        assert result.state.value == "uncertain"
        op_id = result.operation_id
        op = await db.get(Operation, op_id)
        attempt = (await db.scalars(select(OneBotEffectAttempt))).one()
        if lost == "wrong_operation":
            attempt.operation_id = "different"
        if lost == "wrong_binding":
            attempt.binding = "different"
        if lost == "wrong_source":
            op.payload = {**op.payload, "commitment_id": "different"}

    async with session_scope() as db:
        outcome = await DeliveryService(db).reconcile(worker, op_id)
    assert queries == ([] if lost == "ipc" else [op_id])
    if lost in {"ipc", "platform"}:
        assert outcome.delivered and outcome.receipt.platform_message_id == "42"
        async with session_scope() as db:
            assert (await db.scalars(select(OneBotEffectAttempt))).one().state == "confirmed"
        origin = Source(env.settings.actor_id, env.subject_id, "commitment", "reminder", 0)
        replay = await once(api, replace(msg, operation_id="retry"), origin, settings=env.settings)
        assert replay.platform_message_id == "42" and replay.operation_id == "retry"
    else:
        assert outcome.state.value == "uncertain"
    assert writes == [op_id]
