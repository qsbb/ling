"""Checks on the actual authenticated routes with the PostgreSQL test fixture."""

import asyncio
import logging

from sqlalchemy import delete, literal, select

from ling.domains.identity.service import IdentityService
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import (
    AttentionCursorRow,
    ConnectorInstance,
    ConsoleEvent,
    InboundDiagnostic,
    Message,
    Window,
    utcnow,
)
from ling.kernel.visibility import GROUP_VISIBILITY
from ling.ops.event_archive import ArchiveHandler, archive_events
from ling.ops.turn_telemetry import TURN_TELEMETRY_FILENAME, TurnTelemetryStore
from tests.integration.conftest import TestEnv
from tests.integration.test_logs_api import _login_as_member

OPS = "/v1/maintenance"
EVENTS = "/v1/logs/events"


async def _group(env: TestEnv) -> None:
    async with session_scope() as session:
        session.add(
            Window(
                id="window_one",
                actor_id=env.settings.actor_id,
                persona_id="p",
                subject_id="group",
                visibility=GROUP_VISIBILITY,
            )
        )
        await session.flush()
        for index, sender in enumerate(("a", "b", "a"), 1):
            mid = f"msg_{index}"
            session.add(
                Message(
                    id=mid,
                    window_id="window_one",
                    role="user",
                    attention_state="unseen",
                    sender_subject_id=sender,
                    sequence=index,
                )
            )
            await session.flush()
            session.add(
                InboundDiagnostic(
                    id="in_" + str(index) * 40,
                    message_id=mid,
                    channel="onebot",
                    is_group=True,
                    phases=[
                        dict(
                            status="processing",
                            reason="inbound_processing",
                            at=utcnow().isoformat(),
                        )
                    ],
                    updated_at=utcnow(),
                )
            )


async def test_same_sender_only_even_on_entry_deep_link(logged_in: TestEnv) -> None:
    await _group(logged_in)
    url = "/v1/logs/inbound?entry_id=in_" + "3" * 40
    entry = (await logged_in.client.get(url)).json()["items"][0]
    assert entry["previous_id"] == "in_" + "1" * 40
    assert entry["next_id"] is None
    async with session_scope() as session:
        first = await session.get(Message, "msg_1")
        first.retracted_at = utcnow()
    assert (await logged_in.client.get(url)).json()["items"][0]["previous_id"] is None


async def test_trace_origin_cannot_match_unverified_or_other_account(logged_in: TestEnv) -> None:
    await _group(logged_in)
    url = "/v1/logs/inbound?onebot="
    client = logged_in.client
    assert (await client.get(url + "default")).json()["items"] == []
    async with session_scope() as db:
        await db.merge(ConnectorInstance(scope="onebot", instance_id="east", display_name="A", enabled=True))
        await db.flush()
        window = await db.get(Window, "window_one")
        window.channel, window.origin_status = "onebot", "known"
        window.origin_scope, window.origin_instance_id = "onebot", "east"
    assert (await client.get(url + "west")).json()["items"] == []
    result = (await client.get(url + "east")).json()
    assert len(result["items"]) == 3 and result["onebot"] == "east" and result["intake"] is None
    assert (await client.get(url + "west&entry_id=in_" + "1" * 40)).json()["items"] == []


async def test_exact_archive_cursor_redaction_and_roles(logged_in: TestEnv) -> None:
    client = logged_in.client
    handler = ArchiveHandler("worker")
    for trace in ("ab012345", "ab0123456", "ab012345", "excluded"):
        record = logging.makeLogRecord(
            dict(
                name="ling.worker",
                levelno=30,
                levelname="WARNING",
                msg="诊断 api_key=confidential",
                attributes={"password": "hidden", "count": 1},
                trace_id=trace,
                buffer_exclude=trace == "excluded",
            )
        )
        handler.handle(record)
    await handler.flush_batch()
    response = await client.get(EVENTS + "?logger=ling.worker&trace_id=ab012345&after=0&limit=1")
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["has_more"] and len(first["items"]) == 1
    assert first["items"][0]["process"] == "worker"
    assert "hidden" not in response.text and "confidential" not in response.text
    result = await client.get(EVENTS + "?trace_id=ab012345&after=" + str(first["cursor"]))
    assert [r["trace_id"] for r in result.json()["items"]] == ["ab012345"]
    assert not result.json()["has_more"]
    assert not (await client.get(EVENTS + "?trace_id=excluded")).json()["items"]
    async with session_scope() as session:
        await session.execute(delete(ConsoleEvent).where(ConsoleEvent.cursor <= first["cursor"]))
        await IdentityService(session).create_user(
            username="admin_ops", password="ops-password", role="admin"
        )
    assert (await client.get(EVENTS + "?after=0")).json()["gap"]
    await client.post("/v1/auth/login", json={"username": "admin_ops", "password": "ops-password"})
    for url in (EVENTS, "/v1/logs/performance"):
        assert (await client.get(url)).status_code == 200
    assert "database_timing" not in (await client.get("/v1/logs/performance")).json()
    assert (await client.get(OPS + "/overview")).status_code == 403
    assert (
        await client.post(OPS + "/preview", json={"action": "ensure_cursor", "target": "w"})
    ).status_code == 403
    store = TurnTelemetryStore(logged_in.settings.data_dir / TURN_TELEMETRY_FILENAME)
    store.record(turn_id="sample", attempt=1, channel="onebot", llm_ms=40)
    store.record_delivery(
        turn_id="sample", attempt=1, delivery_status="confirmed", parts_sent=1, parts_total=1,
        delivery_ms=10, first_delivery_ms=50, last_delivery_ms=50, total_ms=50, reply_wait_ms=123,
    )
    assert (await client.get("/v1/logs/performance")).json()["items"][0]["reply_wait_ms"] == 123
    await _login_as_member(logged_in)
    member_rows = (await client.get("/v1/telemetry/turns")).json()["recent"]
    assert member_rows[0]["llm_ms"] == 40 and "reply_wait_ms" not in member_rows[0]
    for url in (EVENTS, "/v1/logs/performance", OPS + "/overview", OPS + "/tasks"):
        assert (await client.get(url)).status_code == 403


async def test_cursor_recheck_concurrent_confirm_and_verify(logged_in: TestEnv) -> None:
    client = logged_in.client
    await _group(logged_in)
    checks = (await client.get(OPS + "/overview")).json()["checks"]
    plan = next(c for c in checks if c["action"])
    assert plan["target"] == "window_one"
    request = dict(action=plan["action"], target=plan["target"])
    stale = (await client.post(OPS + "/preview", json=request)).json()["token"]
    async with session_scope() as session:
        assert not await session.get(AttentionCursorRow, "window_one")
        message = await session.get(Message, "msg_1")
        message.attention_state = "seen"
    assert (await client.post(OPS + "/tasks", json=dict(token=stale))).status_code == 409
    preview = (await client.post(OPS + "/preview", json=request)).json()
    assert "2 条" in preview["impact"]
    body = dict(token=preview["token"])
    assert (
        await client.post(OPS + "/tasks", json=dict(**body, target="another"))
    ).status_code == 422
    responses = await asyncio.gather(*(client.post(OPS + "/tasks", json=body) for _ in range(2)))
    assert responses[0].json() == responses[1].json()
    assert responses[0].json()["status"] == "verified"
    assert (await client.get(OPS + "/tasks")).json()["items"] == [responses[0].json()]
    async with session_scope() as session:
        assert len(list(await session.scalars(select(AttentionCursorRow)))) == 1
        assert (await session.get(Message, "msg_2")).attention_state == "unseen"
        await session.execute(delete(AttentionCursorRow))
    verify = await client.post(OPS + f"/tasks/{body['token']}/verify", json={})
    assert verify.json()["status"] == "failed"


async def test_cursor_rechecks_visible_unread_sources(logged_in: TestEnv) -> None:
    from ling.domains.conversation.service import ConversationService

    await _group(logged_in)
    client = logged_in.client
    plan = {"action": "ensure_cursor", "target": "window_one"}
    async with session_scope() as session:
        (await session.get(Message, "msg_1")).memory_hidden_at = utcnow()
        (await session.get(Message, "msg_2")).recovery_record_only = True
    preview = (await client.post(OPS + "/preview", json=plan)).json()
    assert "1 条" in preview["impact"]
    async with session_scope() as session:
        (await session.get(Message, "msg_3")).handled_reason = "media_only_no_turn"
    async with session_scope() as session:
        assert await ConversationService(session).unseen_messages("window_one") == []
    checks = (await client.get(OPS + "/overview")).json()["checks"]
    assert not any(check["action"] for check in checks)
    assert (await client.post(OPS + "/preview", json=plan)).status_code == 409
    request = dict(token=preview["token"])
    assert (await client.post(OPS + "/tasks", json=request)).status_code == 409
    async with session_scope() as session:
        assert await session.get(AttentionCursorRow, "window_one") is None


async def test_persisted_events_use_controlled_labels_only(logged_in: TestEnv) -> None:
    from ling.audit import behavior_event
    from ling.logging_setup import logging_context
    from ling.worker import _guarded

    turn_id, window_id = "turn_" + "1" * 24, "win_" + "2" * 24

    async def fail(_payload: dict) -> None:
        raise RuntimeError('response_body="private words_38" plain_fault_37')

    async with archive_events("worker"):
        with logging_context(trace_id="ba123456"):
            behavior_event(
                "inbound_received",
                "private_nickname private_paragraph",
                outcome="partial_delivery",
                attributes={"nested": {"password": "nested_credential"}},
            )
            await _guarded("attention.poll", fail, {})
            logging.getLogger("ling.kernel.bridge").info(
                "private_text",
                extra=dict(
                    event_name="turn_started",
                    attributes={
                        "window_id": window_id,
                        "turn_id": turn_id,
                        "count": 1,
                        "duration_ms": 0.5,
                        "client_secret": "custom_token",
                    },
                ),
            )
        logging.getLogger("ling.worker.dynamic_id").warning(
            "dynamic_text",
            extra=dict(
                event_name="dynamic_event",
                turn_id="dynamic_turn",
                session_id="dynamic_session",
                trace_id="dynamic_trace",
            ),
        )

    async with session_scope() as session:
        records = [
            row
            for row in await session.scalars(select(ConsoleEvent.payload))
            if row["process"] == "worker"
        ]
    assert any(
        r.get("event_name") == "inbound_received"
        and r["kind"] == "behavior"
        and "部分送达" in r["message"]
        for r in records
    )
    assert any(r["logger"] == "ling.worker" and r["level"] == "warning" for r in records)
    for secret in (
        "private_",
        "words_38",
        "plain_fault_",
        "nested_credential",
        "custom_token",
        "dynamic_",
    ):
        assert secret not in str(records)
    url = EVENTS + f"?turn_id={turn_id}&session_id={window_id}&trace_id=ba123456"
    records = (await logged_in.client.get(url)).json()["items"]
    row = next(r for r in records if r["process"] == "worker")
    assert row["message"] == "轮次开始"
    assert row["attributes"] == {"count": 1, "duration_ms": 0.5}


async def test_event_poll_does_not_feed_itself(logged_in: TestEnv) -> None:
    client = logged_in.client
    handler = next(
        h
        for h in logging.getLogger().handlers
        if isinstance(h, ArchiveHandler) and h.process == "api"
    )
    await handler.flush_batch()
    query = EVENTS + "?logger=ling.api.access"
    cursor = (await client.get(query)).json()["cursor"]
    await handler.flush_batch()
    assert not (await client.get(query + f"&after={cursor}")).json()["items"]
    assert (await client.get(EVENTS + "?limit=0")).status_code == 422
    await handler.flush_batch()
    failures = (await client.get(query + f"&after={cursor}")).json()["items"]
    assert any(row["attributes"]["status_code"] == 422 for row in failures)


async def test_filtered_cursor_reports_gap_once(logged_in: TestEnv) -> None:
    client = logged_in.client
    cursor = (await client.get(EVENTS)).json()["cursor"]
    handler = ArchiveHandler("worker")
    handler.lost = 3
    await handler.flush_batch()
    query = EVENTS + "?trace_id=cf123456&after="
    page = (await client.get(query + str(cursor))).json()
    assert page["gap"] and not page["items"]
    assert not (await client.get(query + str(page["cursor"]))).json()["gap"]

async def test_overview_reports_only_database_aggregates(logged_in: TestEnv) -> None:
    async with independent_session_scope() as session:
        await session.execute(select(literal("private-query-value")))
    response = await logged_in.client.get(OPS + "/overview")
    assert response.status_code == 200
    timing = response.json()["database_timing"]
    assert set(timing) == {"query", "acquire"}
    for operation in timing.values():
        assert set(operation) == {"count", "median_ms", "p95_ms", "trend_ms"}
        assert 0 < operation["count"] <= 200
        assert 0 <= operation["median_ms"] <= operation["p95_ms"]
        assert len(operation["trend_ms"]) <= 20
        assert all(value >= 0 for value in operation["trend_ms"])
    assert "private-query-value" not in response.text
