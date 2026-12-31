"""Exercise the operator view through real inbound HTTP, ticket resume and a fresh GET."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select

from ling import inbound_diagnostics as diag
from ling.domains.identity.service import IdentityService
from ling.infra.db import session_scope
from ling.infra.models import AttentionTicketRow, InboundDiagnostic, Message, PromptSnapshot, utcnow
from ling.kernel.attention_tickets_runtime import process_due_tickets
from tests.integration.conftest import TestEnv
from tests.integration.test_attention_tickets import _say, _sends, _setup, _sleep
from tests.integration.test_logs_api import _login_as_member, _login_as_owner

URL = "/v1/logs/inbound"


async def _items(env: TestEnv) -> list[dict]:
    response = await env.client.get(URL)
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def test_sleep_burst_and_resumption_share_receipt(logged_in: TestEnv) -> None:
    fake = await _setup(logged_in)
    await _sleep(logged_in)
    for msg in (501, 502):
        assert (await _say(logged_in, "合成保密正文", msg))["accepted"]
    waiting = await _items(logged_in)
    assert len(waiting) == 2, waiting
    assert all(row["current"]["reason"] == "ticket_sleeping" for row in waiting)
    assert all(
        row["current"]["settings"]
        == [{"key": "dialogue.reply_when_available", "value": True, "source": "global"}]
        for row in waiting
    )
    now = utcnow()
    assert await process_due_tickets(logged_in.app, now=now + timedelta(minutes=20)) == [
        "postponed"
    ]
    async with session_scope() as session:
        due = await session.scalar(select(AttentionTicketRow.due_at))
    assert due is not None
    recheck = await _items(logged_in)
    assert all(r["current"]["reason"] == "ticket_sleeping" for r in recheck)
    assert all(not r["current"].get("next_check_at") for r in recheck)
    assert not _sends(fake)
    await _sleep(logged_in, awake=True)
    assert await process_due_tickets(logged_in.app, now=now + timedelta(minutes=50)) == ["done"]
    final = await _items(logged_in)
    assert _sends(fake)
    assert {r["id"] for r in final} == {r["id"] for r in waiting}
    assert all(r["current"]["status"] == "delivered" for r in final), final
    assert all(r["current"]["parts_sent"] == r["current"]["parts_total"] > 0 for r in final)
    assert len({r["current"]["turn_id"] for r in final}) == 1
    assert all(any(p["status"] == "waiting" for p in r["history"]) for r in final)
    assert "合成保密正文" not in str(final)
    turn = final[0]["current"]["turn_id"]
    async with session_scope() as session:
        incoming = await session.scalar(select(InboundDiagnostic.message_id).where(
            InboundDiagnostic.id == final[0]["id"]))
        reply = await session.scalar(select(Message.id).where(Message.turn_id == turn, Message.role == "actor"))
        snapshot = await session.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == turn))
        assert incoming and reply and snapshot
        snapshot.payload = {**snapshot.payload, "tool_evidence": {
            "eligible": ["web.search", "private-sentinel"],
            "requests": [{"query": "private-sentinel"}],
            "executed": [
                {"tool_id": "web.search", "source": "browser", "outcome": "failed", "args": "private-sentinel"},
                {"tool_id": "web.search", "source": "bilibili", "outcome": "succeeded"},
                {"tool_id": "private-sentinel", "outcome": "private-sentinel"},
            ],
        }}
    by_message = await logged_in.client.get(URL, params={"message_id": incoming})
    assert [r["id"] for r in by_message.json()["items"]] == [final[0]["id"]]
    assert "private-sentinel" not in by_message.text
    evidence = by_message.json()["items"][0]["tools"]
    assert evidence["offered"] == ["web.search"]
    assert evidence["executed"][:2] == [
        {"tool_id": "web.search", "source": "browser", "outcome": "failed"},
        {"tool_id": "web.search", "source": "bilibili", "outcome": "succeeded"},
    ]
    by_reply = await logged_in.client.get(URL, params={"message_id": reply})
    assert {r["id"] for r in by_reply.json()["items"]} == {r["id"] for r in final}
    missing = await logged_in.client.get(URL, params={"message_id": "msg_" + "f" * 24})
    assert missing.json()["items"] == []
    assert (await logged_in.client.get(URL, params={"message_id": "unknown"})).status_code == 422
    async with session_scope() as session:
        snapshot = await session.scalar(select(PromptSnapshot).where(PromptSnapshot.turn_id == turn))
        snapshot.created_at = utcnow() - timedelta(days=8)
        snapshot.expires_at = utcnow() - timedelta(days=1)
    assert all("tools" not in row for row in await _items(logged_in))
    focused = await logged_in.client.get(URL, params={"entry_id": final[0]["id"]})
    assert [r["id"] for r in focused.json()["items"]] == [final[0]["id"]]
    assert (await logged_in.client.get(URL, params={"entry_id": "in_" + "f" * 40})).json()[
        "items"
    ] == []


async def test_burst_is_not_busy_when_delay_disabled(logged_in: TestEnv) -> None:
    await _setup(logged_in)
    await _sleep(logged_in)
    draft = await logged_in.client.put(
        "/v1/settings/draft",
        json={"dialogue": {"reply_when_available": False, "inbound_merge_enabled": True}},
    )
    assert draft.status_code == 200
    assert (
        await logged_in.client.post(
            "/v1/settings/publish", json={"revision": draft.json()["revision"]}
        )
    ).status_code == 200
    assert (await _say(logged_in, "一条", 503))["accepted"]
    (row,) = await _items(logged_in)
    assert row["current"]["reason_label"] == "正在等待你说完"
    assert row["current"]["settings"] == [
        {"key": "dialogue.inbound_merge_enabled", "value": True, "source": "global"}
    ]


async def test_status_visibility_and_limit(web_env: TestEnv) -> None:
    assert (await web_env.client.get(URL)).status_code == 401
    await _login_as_owner(web_env)
    assert await _items(web_env) == []
    assert (await web_env.client.get(URL, params={"limit": 201})).status_code == 422
    await _login_as_member(web_env)
    for params in ({}, {"entry_id": "in_" + "a" * 40, "limit": 1}):
        res = await web_env.client.get(URL, params=params)
        assert res.status_code == 403 and "items" not in res.json()
    async with session_scope() as session:
        await IdentityService(session).create_user(
            username="logs-admin", password="tester-password", role="admin"
        )
    assert (
        await web_env.client.post(
            "/v1/auth/login", json={"username": "logs-admin", "password": "tester-password"}
        )
    ).status_code == 200
    assert await _items(web_env) == []


async def test_bounded_storage_isolation_privacy_and_late_observation(
    logged_in: TestEnv, monkeypatch
) -> None:
    monkeypatch.setattr(diag, "log_buffer_stats", lambda: SimpleNamespace(capacity=2))
    secret = "private://opaque-content-never-export"
    moment = utcnow()
    base = dict(event_id=secret, channel="onebot", is_group=True)
    for n in range(3):
        await diag.publish_inbound(
            **base,
            scope=f"scope{n}",
            status="waiting",
            reason=secret,
            next_check_at=moment,
            settings=[{"key": "dialogue.rest_may_skip", "source": secret, "value": True}],
            turn_id=secret,
            prompt=secret,
            platform_has_at=False,
        )
    rows = await _items(logged_in)
    assert len(rows) == len({r["id"] for r in rows}) == 2
    assert secret not in str(rows)
    for n in range(12):
        await diag.publish_inbound(
            **base,
            scope="scope2",
            status="processing" if n % 2 else "waiting",
            reason="inbound_processing",
            observed_at=moment + timedelta(seconds=n + 1),
        )
    await diag.publish_inbound(
        **base,
        scope="scope2",
        status="delivered",
        reason="delivery_confirmed",
        observed_at=moment + timedelta(seconds=14),
    )
    await diag.publish_inbound(
        **base,
        scope="scope2",
        status="waiting",
        reason="ticket_burst",
        observed_at=moment + timedelta(seconds=13),
    )
    row = (await _items(logged_in))[0]
    assert row["current"]["status"] == "delivered" and "next_check_at" not in row["current"]
    assert len(row["history"]) == diag.HISTORY_LIMIT
    assert row["current"]["platform_has_at"] is False


async def test_receipt_reconciliation_updates_only_exact_part_plan(logged_in: TestEnv) -> None:
    from ling.capabilities.delivery import DeliveryService
    from ling.contracts.v1 import DeliveryState
    from ling.infra.models import IdempotencyKey
    from ling.infra.security import new_id
    from tests.integration.test_outbound_delivery_hardening import (
        _FakeReconcileConnector,
        _uncertain_operation,
    )

    turn = new_id("turn")
    probe = _FakeReconcileConnector(DeliveryState.delivered)
    op = await _uncertain_operation(logged_in, probe)
    async with session_scope() as session:
        session.add(
            IdempotencyKey(
                id=new_id("idem"), scope="delivery_part", key=f"plan_{turn}:1", result_ref=op
            )
        )
    for tok in (turn, new_id("turn")):
        await diag.publish_inbound(
            scope="synthetic",
            event_id=tok,
            channel="onebot",
            is_group=False,
            turn_id=tok,
            status="delivery_unknown",
            reason="delivery_uncertain",
            parts_sent=0,
            parts_total=1,
        )
    assert all(r["current"]["status"] == "delivery_unknown" for r in await _items(logged_in))
    async with session_scope() as session:
        outcome = await DeliveryService(session).reconcile(probe, op)
        assert outcome.delivered
    by_turn = {r["current"]["turn_id"]: r for r in await _items(logged_in)}
    confirmed = by_turn.pop(turn)
    assert confirmed["current"]["status"] == "delivered" and confirmed["current"]["parts_sent"] == 1
    assert confirmed["history"][-1]["status"] == "delivery_unknown"
    assert next(iter(by_turn.values()))["current"]["status"] == "delivery_unknown"


async def test_asr_failure_reads_only_job_state_not_its_sensitive_payload(
    logged_in: TestEnv,
) -> None:
    from ling.infra.asr_jobs import AsrJob
    from ling.infra.security import new_id

    ident = new_id("asr")
    async with session_scope() as session:
        session.add(
            AsrJob(
                id=ident,
                window_id="fixture",
                subject_id=logged_in.subject_id,
                actor_id=logged_in.settings.actor_id,
                request_key="fixture",
                fingerprint="fixture",
                mode="send",
                state="running",
                payload={"unsafe": "DO-NOT-EXPORT"},
                error_message="DO-NOT-EXPORT",
            )
        )
    await diag.publish_inbound(
        scope="synthetic",
        event_id="asr",
        asr_id=ident,
        channel="onebot",
        is_group=False,
        status="waiting",
        reason="asr_queued",
    )
    (item,) = await _items(logged_in)
    assert item["current"]["status"] == "processing"
    async with session_scope() as session:
        job = await session.get(AsrJob, ident)
        assert job is not None
        job.state = "failed"
    (item,) = await _items(logged_in)
    assert (
        item["current"]["status"] == "processing_failed"
        and item["current"]["reason"] == "asr_failed"
    )
    assert "DO-NOT-EXPORT" not in str(item)


async def test_definitive_negative_receipt_does_not_remain_unknown(logged_in: TestEnv) -> None:
    from ling.capabilities.delivery import DeliveryService
    from ling.contracts.v1 import DeliveryState
    from ling.infra.models import IdempotencyKey
    from ling.infra.security import new_id
    from tests.integration.test_outbound_delivery_hardening import (
        _FakeReconcileConnector,
        _uncertain_operation,
    )

    turn = new_id("turn")
    negative = _FakeReconcileConnector(DeliveryState.failed)
    op = await _uncertain_operation(logged_in, negative)
    async with session_scope() as session:
        session.add(
            IdempotencyKey(
                id=new_id("idem"), scope="delivery_part", key=f"plan_{turn}:1", result_ref=op
            )
        )
    await diag.publish_inbound(
        scope="fixture",
        event_id="negative",
        channel="onebot",
        is_group=False,
        status="delivery_unknown",
        reason="delivery_uncertain",
        turn_id=turn,
        parts_total=2,
        parts_sent=0,
    )
    assert (await _items(logged_in))[0]["current"]["status"] == "delivery_unknown"
    async with session_scope() as session:
        await DeliveryService(session).reconcile(negative, op)
    current = (await _items(logged_in))[0]["current"]
    assert current["status"] == "send_failed" and current["parts_sent"] == 0


async def test_late_intake_promotes_completed_local_alias_and_preserves_exact_raw_link(
    logged_in: TestEnv,
) -> None:
    from sqlalchemy import delete

    from ling.infra.models import InboundDiagnostic, Message

    await _setup(logged_in)
    await _say(logged_in, "并发样本", 901)
    async with session_scope() as session:
        source = await session.scalar(select(Message.id).where(Message.role == "user"))
        assert source
        await session.execute(delete(InboundDiagnostic))
    now = utcnow()
    event = dict(
        scope="synthetic-scope", event_id="same-opaque-event", channel="onebot", is_group=False
    )
    other = dict(event, scope="separate-connector")
    # Same time / same external ID in another scope must *not* share the reply.
    await diag.publish_inbound(**other, status="waiting", reason="ticket_burst", observed_at=now)
    await diag.publish_inbound(
        **event, status="processing", reason="inbound_processing", observed_at=now
    )
    await diag.publish_inbound(
        channel="onebot",
        is_group=False,
        message_ids=(source,),
        status="delivered",
        reason="delivery_confirmed",
        observed_at=now + timedelta(seconds=2),
        parts_sent=1,
        parts_total=1,
    )
    await diag.publish_inbound(
        **event,
        message_ids=(source,),
        status="waiting",
        reason="ticket_burst",
        observed_at=now + timedelta(seconds=1),
    )
    canonical = diag.event_diagnostic_id(event["scope"], event["event_id"])
    found = (await logged_in.client.get(URL, params={"entry_id": canonical})).json()["items"]
    (row,) = found
    assert row["current"]["status"] == "delivered" and row["current"]["parts_sent"] == 1
    assert [phase["status"] for phase in row["history"]] == ["processing", "waiting"]
    all_rows = await _items(logged_in)
    assert len(all_rows) == 2
    assert [r["current"]["status"] for r in all_rows if r["id"] != canonical] == ["waiting"]
