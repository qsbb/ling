"""Checks on the actual authenticated routes with the PostgreSQL test fixture."""

import asyncio
import logging

from sqlalchemy import delete, select

from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import (
    AttentionCursorRow,
    ConsoleEvent,
    InboundDiagnostic,
    Message,
    Window,
    utcnow,
)
from ling.kernel.visibility import GROUP_VISIBILITY
from ling.ops.event_archive import ArchiveHandler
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


async def test_exact_archive_cursor_redaction_and_roles(logged_in: TestEnv) -> None:
    client = logged_in.client
    handler = ArchiveHandler("worker")
    for trace in ("trace_123", "trace_1234", "trace_123", "excluded"):
        record = logging.makeLogRecord(
            dict(
                name="ling.test",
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
    response = await client.get(EVENTS + "?logger=ling.test&trace_id=trace_123&after=0&limit=1")
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["has_more"] and len(first["items"]) == 1
    assert first["items"][0]["process"] == "worker"
    assert "hidden" not in response.text and "confidential" not in response.text
    result = await client.get(EVENTS + "?trace_id=trace_123&after=" + str(first["cursor"]))
    assert [r["trace_id"] for r in result.json()["items"]] == ["trace_123"]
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
    assert (await client.get(OPS + "/overview")).status_code == 403
    assert (
        await client.post(OPS + "/preview", json={"action": "ensure_cursor", "target": "w"})
    ).status_code == 403
    await _login_as_member(logged_in)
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
