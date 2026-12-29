"""The signed OneBot webhook must carry three independent addressing facts to diagnostics."""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from connectors.onebot.connector import OneBotV11Connector
from fastapi import FastAPI

from ling.ports.model import ModelError, ModelErrorKind
from tests.integration.conftest import publish_group_reply_delivery
from tests.integration.test_autonomy_choice import _Router
from tests.integration.test_reply_failure_diagnosis import (
    CFG,
    GROUP,
    _allow_immediate_group_decision,
    _DecisionRouter,
    _event_body,
    _FailingGenerationRouter,
    _FakeOneBot,
    _install,
    _post,
)

if TYPE_CHECKING:
    from tests.integration.conftest import TestEnv

pytestmark = pytest.mark.w0_web


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from ling import inbound_diagnostics

    recorded: list[dict[str, Any]] = []

    async def capture(**values: Any) -> None:
        recorded.append(values)

    monkeypatch.setattr(inbound_diagnostics, "publish_inbound", capture)
    return recorded


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize(
    ("message", "self_id", "expect"),
    [
        ("[CQ:at,qq=10001]你好", 10001, (True, True, True, True, "delivered")),
        ("[CQ:at,qq=10002]你好", 10001, (False, True, False, False, "waiting")),
        ("有人在吗", 10001, (False, False, False, False, "waiting")),
        ("[CQ:at,qq=10001]", 10001, (True, True, True, True, "waiting")),
        ("你好", None, (None, False, False, False, "waiting")),
        ("[CQ:at,qq=all]你好", 10001, (False, True, False, False, "waiting")),
    ],
)
async def test_signed_group_ingress_records_addressing_and_final_outcome(
    logged_in: TestEnv,
    captured: list[dict[str, Any]],
    message: str,
    self_id: int | None,
    expect: tuple[bool | None, bool, bool, bool, str],
) -> None:
    fake = _FakeOneBot()
    _install(logged_in, fake)
    body = _event_body(
        message_type="group", group_id=int(GROUP), self_id=self_id, message=message, raw_message=message,
    )
    response = await _post(logged_in, body)
    assert response.status_code == 200
    assert response.json()["accepted"] is True
    assert len(captured) == 2, captured
    assert captured[0]["status"] == "processing"
    result = captured[-1]
    assert tuple(result[k] for k in (
        "platform_at_self", "platform_has_at", "mentions_actor", "directed", "status",
    )) == expect
    assert result["message_ids"] and result["message_ids"][0].startswith("msg_")
    if expect[-1] == "delivered":
        assert result["reason"] == "delivery_confirmed"
        sent = [record for record in fake.sent if record["action"] == "send_group_msg"]
        assert sent
        assert result["parts_sent"] == result["parts_total"] == len(sent)
        assert result["turn_id"]
    elif message == "[CQ:at,qq=10001]":
        assert result["reason"] == "awaiting_mention_text"
        assert result["next_check_at"] is not None
    else:
        assert result["reason"] == "group_attention_wait"
        assert result["settings"] == [{"key": "dialogue.group_attention_deferred", "source": "global", "value": True}]


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize(("target", "event_at", "normalized_at"), [
    ("10002", True, False), ("10001", False, True),
])
async def test_signed_wrong_receiver_preserves_flags_without_accepting_or_stealing_delivery(
    logged_in: TestEnv, captured, target, event_at, normalized_at,
) -> None:
    from sqlalchemy import select

    from ling.infra.db import session_scope
    from ling.infra.models import Window

    fake = _FakeOneBot()
    _install(logged_in, fake)

    async def send(bot, at):
        text = f"[CQ:at,qq={at}]你好"
        return await _post(logged_in, _event_body(
            message_type="group", group_id=int(GROUP), self_id=bot, message=text, raw_message=text,
        ))

    bad = await send(10002, target)
    assert bad.status_code == 200 and not bad.json()["accepted"]
    assert not fake.sent and len(captured) == 1
    row = captured[0]
    assert row["status"] == "rule_skip" and row["reason"] == "receiver_mismatch"
    assert row["platform_at_self"] is event_at and row["platform_has_at"] is True
    assert row["mentions_actor"] is normalized_at and row.get("directed") is None
    assert not row.get("message_ids") and not row.get("turn_id")
    async with session_scope() as db:
        assert not await db.scalar(select(Window.id).where(Window.channel == "onebot"))
    valid = await send(10001, "10001")
    assert valid.status_code == 200 and valid.json()["accepted"]
    assert captured[-1]["scope"] != row["scope"]
    assert captured[-1]["status"] == "delivered" and captured[-1]["reason"] == "delivery_confirmed"
    assert len([part for part in fake.sent if part["action"] == "send_group_msg"]) == captured[-1]["parts_sent"] > 0


async def test_invalid_signature_never_creates_diagnostic(
    logged_in: TestEnv, captured: list[dict[str, Any]],
) -> None:
    _install(logged_in, _FakeOneBot())
    body = _event_body(message_type="group", group_id=int(GROUP), message="[CQ:at,qq=10001]你好")
    wrong = hmac.new(b"not-the-signed-secret", body, hashlib.sha1).hexdigest()
    bad = await logged_in.client.post(
        "/v1/onebot/events", content=body, headers={"X-Self-ID": "10001", "X-Signature": f"sha1={wrong}"},
    )
    assert bad.status_code in {401, 403}
    assert captured == []


async def test_model_silence_is_not_hard_group_rule(
    logged_in: TestEnv, captured: list[dict[str, Any]],
) -> None:
    _install(logged_in, _FakeOneBot())
    await _allow_immediate_group_decision(logged_in)
    original = logged_in.app.state.router
    logged_in.app.state.router = _DecisionRouter(original, respond=False)
    try:
        body = _event_body(message_type="group", group_id=int(GROUP), message="今天好热", raw_message="今天好热")
        assert (await _post(logged_in, body)).json()["decision"] == "silence"
    finally:
        logged_in.app.state.router = original
    assert captured[-1]["status"] == "model_silence"
    assert captured[-1]["reason"] == "model_chose_silence"
    sessions = (await logged_in.client.get("/v1/sessions")).json()["sessions"]
    assert [s["unread_count"] for s in sessions if s["channel"] == "onebot"] == [0]


@pytest.mark.parametrize("kind", [ModelErrorKind.unsupported, ModelErrorKind.unavailable])
async def test_decision_fallback_does_not_read_an_incoming_message(
    logged_in: TestEnv, kind: ModelErrorKind, monkeypatch: pytest.MonkeyPatch, captured: list[dict[str, Any]],
) -> None:
    fake = _FakeOneBot()
    _install(logged_in, fake)
    await _allow_immediate_group_decision(logged_in)
    unavailable = _Router(error=ModelError(kind, "没有可用的决策模型"))
    monkeypatch.setattr(logged_in.app.state, "router", unavailable)
    body = _event_body(message_type="group", group_id=int(GROUP), message="今天好热", raw_message="今天好热")
    result = (await _post(logged_in, body)).json()
    assert result["decision"] is None and result["handled_as"] == "failed" and not result["accepted"]
    assert captured[-1]["status"] == "processing_failed" and captured[-1]["reason"] == "group_selection_failed"
    assert [call["profile"] for call in unavailable.calls] == ["dialogue.group"]
    sessions = (await logged_in.client.get("/v1/sessions")).json()["sessions"]
    assert [s["unread_count"] for s in sessions if s["channel"] == "onebot"] == [1]
    # 同一故障下点名也不能凭规则臆造“已选回复”。
    await publish_group_reply_delivery(logged_in, enabled=False)
    mention = "[CQ:at,qq=10001] 热吗"
    event = _event_body(message_type="group", group_id=int(GROUP), message_id=899,
                        message=mention, raw_message=mention)
    result = (await _post(logged_in, event)).json()
    assert result["decision"] is None and not result["delivered"]
    # 该模拟端也记录头像、群名等资料读取。不能把这些请求当作外发。
    assert {item["action"] for item in fake.sent} <= {"get_group_info", "get_group_member_info"}
    assert captured[-1]["status"] == "processing_failed" and captured[-1]["reason"] == "group_selection_failed"
    assert [call["profile"] for call in unavailable.calls] == ["dialogue.group"] * 2
    sessions = (await logged_in.client.get("/v1/sessions")).json()["sessions"]
    assert [s["unread_count"] for s in sessions if s["channel"] == "onebot"] == [2]


@pytest.mark.usefixtures("enabled_group_replies")
async def test_provider_error_classified_without_freeform_explanation(
    logged_in: TestEnv, captured: list[dict[str, Any]],
) -> None:
    _install(logged_in, _FakeOneBot())
    original = logged_in.app.state.router
    logged_in.app.state.router = _FailingGenerationRouter(
        original, kind=ModelErrorKind.quota_exhausted, message="PRIVATE-PROVIDER-DATA",
    )
    try:
        body = _event_body(message_type="group", group_id=int(GROUP), message="[CQ:at,qq=10001]你好")
        assert (await _post(logged_in, body)).json()["delivered"] is False
    finally:
        logged_in.app.state.router = original
    assert captured[-1]["status"] == "provider_failed"
    assert captured[-1]["reason"] == "quota_exhausted"
    assert "PRIVATE-PROVIDER-DATA" not in json.dumps(captured, default=str)


@pytest.mark.usefixtures("enabled_group_replies")
async def test_send_rejection_is_not_a_reply_or_model_failure(
    logged_in: TestEnv, captured: list[dict[str, Any]],
) -> None:
    async def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "failed", "retcode": 100, "message": "PRIVATE-ERROR"})

    connector = OneBotV11Connector(CFG, http=httpx.AsyncClient(transport=httpx.MockTransport(rejected)))
    logged_in.app.state.onebot_connector = connector
    body = _event_body(message_type="group", group_id=int(GROUP), message="[CQ:at,qq=10001]你好")
    assert (await _post(logged_in, body)).json()["delivered"] is False
    assert captured[-1]["status"] == "send_failed"
    assert captured[-1]["reason"] == "delivery_not_confirmed"
    assert captured[-1]["parts_sent"] == 0
    assert captured[-1]["parts_total"] > 0
    assert "PRIVATE-ERROR" not in json.dumps(captured, default=str)


@pytest.mark.usefixtures("enabled_group_replies")
async def test_group_budget_is_a_rule_skip_with_config_source(
    logged_in: TestEnv, captured: list[dict[str, Any]],
) -> None:
    from ling.infra.db import session_scope
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService

    _install(logged_in, _FakeOneBot())
    async with session_scope() as session:
        svc = ConfigService(
            session, SecretBox(logged_in.settings), test_mode_default=logged_in.settings.test_mode,
            persona_id=logged_in.settings.persona_id,
        )
        draft = await svc.save_draft(dialogue={"group_attention_deferred": False, "group_turn_budget": 1})
        await svc.publish(draft.revision)

    first = _event_body(message_type="group", group_id=int(GROUP), message="[CQ:at,qq=10001]你好")
    assert (await _post(logged_in, first)).json()["delivered"] is True
    second = _event_body(message_type="group", group_id=int(GROUP), message_id=702, message="今天好热")
    assert (await _post(logged_in, second)).json()["decision"] in {"ignore", "silence"}
    assert captured[-1]["status"] == "rule_skip"
    assert captured[-1]["hard_rule"] is True
    assert captured[-1]["reason"] == "group_budget_exceeded"
    sessions = (await logged_in.client.get("/v1/sessions")).json()["sessions"]
    assert [s["unread_count"] for s in sessions if s["channel"] == "onebot"] == [1]
    assert captured[-1]["settings"] == [{"key": "dialogue.group_turn_budget", "source": "global", "value": 1}]


@pytest.mark.usefixtures("enabled_group_replies")
async def test_bare_at_reverse_wake_finalizes_both_events_without_copying_mention(
    logged_in: TestEnv,
) -> None:
    """No publisher double: the signed events are observable via the real owner logs API."""
    _install(logged_in, _FakeOneBot())
    original = _event_body(
        message_type="group", group_id=int(GROUP),
        message_id=702, message="EVIDENCE-PRIVATE-ORIGINAL", raw_message="EVIDENCE-PRIVATE-ORIGINAL",
    )
    assert (await _post(logged_in, original)).json()["decision"] == "deferred_attention"
    bare = _event_body(
        message_type="group", group_id=int(GROUP),
        message_id=703, message="[CQ:at,qq=10001]", raw_message="[CQ:at,qq=10001]",
    )
    response = await _post(logged_in, bare)
    assert response.json()["delivered"] is True, response.text
    logs = await logged_in.client.get("/v1/logs/inbound")
    assert logs.status_code == 200, logs.text
    items = logs.json()["items"]
    assert len(items) == 2, items
    prior, trigger = sorted(items, key=lambda i: i["current"]["platform_at_self"])
    assert prior["id"] != trigger["id"]
    for item, matches_self in ((prior, False), (trigger, True)):
        current = item["current"]
        assert current["status"] == "delivered"
        assert current["platform_at_self"] is matches_self
        assert current["mentions_actor"] is matches_self
        assert current["turn_id"] == response.json()["turn_id"]
        assert current["parts_sent"] == current["parts_total"] > 0
    assert [phase["reason"] for phase in prior["history"]][-1] == "group_attention_wait"
    assert "EVIDENCE-PRIVATE-ORIGINAL" not in logs.text
    assert ":702" not in logs.text and ":703" not in logs.text

    # Support can identify the separate status records from the familiar log rows.
    legacy = await logged_in.client.get("/v1/logs?kind=behavior")
    summaries = [i for i in legacy.json()["items"] if i["event_name"] == "inbound_received"]
    assert {i["attributes"]["attributes"].get("inbound_diagnostic_id") for i in summaries} >= {
        prior["id"], trigger["id"],
    }


async def test_processing_exception_not_reported_as_generation_failure(
    logged_in: TestEnv, captured: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeOneBot()
    connector = _install(logged_in, fake)

    async def broke_before_generation(*_args: Any) -> None:
        raise RuntimeError("PRIVATE-INTERNAL-ERROR")

    monkeypatch.setattr(connector, "enrich_inbound_display", broke_before_generation)
    body = _event_body(message_type="group", group_id=int(GROUP), message="你好")
    assert (await _post(logged_in, body)).json()["accepted"] is False
    assert captured[-1]["status"] == "processing_failed"
    assert captured[-1]["reason"] == "inbound_processing_failed"
    assert "PRIVATE-INTERNAL-ERROR" not in json.dumps(captured, default=str)
    assert not fake.sent


async def test_group_interest_watch_reports_shared_cursor_due(
    logged_in: TestEnv, captured: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import select

    from ling.infra.db import session_scope
    from ling.infra.models import AttentionCursorRow
    from ling.kernel import inbound_intake
    from ling.kernel.cadence import GroupInterestPlan

    async def watch_topic(*_args: Any, **_kwargs: Any) -> GroupInterestPlan:
        return GroupInterestPlan("defer_and_watch", 0.6, "watch_topic", defer_seconds=5)

    monkeypatch.setattr(inbound_intake, "plan_group_interest", watch_topic)
    _install(logged_in, _FakeOneBot())
    for number in (702, 703):
        body = _event_body(
            message_type="group", group_id=int(GROUP), message_id=number, message="大家聊到了什么",
        )
        assert (await _post(logged_in, body)).json()["decision"] == "defer_and_watch"
    results = [phase for phase in captured if phase["status"] == "waiting"]
    assert [phase["reason"] for phase in results] == ["watch_topic", "join_watch"]
    async with session_scope() as session:
        actual_due = await session.scalar(select(AttentionCursorRow.next_due_at))
    assert actual_due is not None
    assert [phase["next_check_at"] for phase in results] == [actual_due, actual_due]


@pytest.mark.usefixtures("enabled_group_replies")
async def test_generation_timeout_remains_waiting_with_exact_reconciliation_operation(
    logged_in: TestEnv, captured: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ling.infra.db import session_scope
    from ling.infra.models import Operation
    from ling.kernel.bridge import InboundBridge, TurnResult

    async def timed_out(*_args: Any, **_kwargs: Any) -> TurnResult:
        return TurnResult(state="timeout", timed_out=True)

    monkeypatch.setattr(InboundBridge, "_run_turn", timed_out)
    fake = _FakeOneBot()
    _install(logged_in, fake)
    body = _event_body(message_type="group", group_id=int(GROUP), message="[CQ:at,qq=10001]你好")
    assert (await _post(logged_in, body)).json()["delivered"] is False
    result = captured[-1]
    assert result["status"] == "waiting"
    assert result["reason"] == "generation_timeout_pending_delivery"
    assert result["next_check_at"] is None  # the worker has not scheduled a precise instant
    assert result["pending_id"]
    assert not any(call["action"].startswith("send_") for call in fake.sent)
    async with session_scope() as session:
        operation = await session.get(Operation, result["pending_id"])
        assert operation is not None and operation.kind == "delivery.pending"
        assert operation.payload["turn_id"] == result["turn_id"]
        assert operation.payload["group_addressed"] is True


@pytest.mark.usefixtures("enabled_group_replies")
@pytest.mark.parametrize(("target", "should_reply"), [("10001", True), ("10002", False)])
async def test_direct_inbound_debug_respects_protocol_mention(
    logged_in: TestEnv, captured: list[dict[str, Any]], target: str, should_reply: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = await logged_in.client.put(
        "/v1/settings/draft",
        json={"dialogue": {"direct_inbound_debug": True, "group_mention_requires_reply": False}},
    )
    assert draft.status_code == 200, draft.text
    publish = await logged_in.client.post(
        "/v1/settings/publish", json={"revision": draft.json()["revision"]},
    )
    assert publish.status_code == 200, publish.text
    fake = _FakeOneBot()
    _install(logged_in, fake)
    assert isinstance(logged_in.app, FastAPI)
    monkeypatch.setattr(
        logged_in.app.state, "router", _DecisionRouter(logged_in.app.state.router, respond=should_reply),
    )
    message = f"[CQ:at,qq={target}]你说下午几点开会？"
    body = _event_body(
        message_type="group", group_id=int(GROUP), self_id=10001, message=message, raw_message=message,
    )
    result = await _post(logged_in, body)
    assert result.status_code == 200
    assert result.json()["delivered"] is should_reply
    sent = [record for record in fake.sent if record["action"] == "send_group_msg"]
    assert bool(sent) is should_reply
    assert captured[-1]["directed"] is should_reply
    assert captured[-1]["reason"] == ("delivery_confirmed" if should_reply else "model_chose_silence")
