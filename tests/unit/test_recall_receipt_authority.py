"""撤回执行只接受原渠道、原目标的有效回执。用替身核对调用和本地标记。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from connectors.onebot.connector import OneBotV11Connector
from connectors.qqbot.connector import QQBotConnector

from ling.contracts.v1 import OutboundRecallState, RecallReceipt
from ling.domains.conversation.recall import RecallTarget, perform_recall
from ling.infra.models import Message
from ling.ports.channel import ChannelError, ChannelErrorKind, RecallRequest

NOW = datetime(2026, 12, 12, tzinfo=UTC)
TARGET = RecallTarget(
    message_id="local_msg", window_id="local_window", window_ref="bot:group:100200300",
    is_group=True, platform_message_id="777", sent_at=NOW, operation_id="op", receipt_id="sent",
)


def _case(channel: str = "onebot", *, supported: bool = True):
    row = Message(
        id=TARGET.message_id, window_id=TARGET.window_id,
        role="actor", text="她说的话", origin="model_inference",
    )
    db = SimpleNamespace(get=AsyncMock(return_value=row), flush=AsyncMock())
    connector = SimpleNamespace(
        connector_id=channel,
        capabilities=lambda: SimpleNamespace(supports_recall=supported),
        recall=AsyncMock(return_value=RecallReceipt(
            receipt_id="deleted", channel=channel, state=OutboundRecallState.recalled,
            platform_message_id=TARGET.platform_message_id, observed_at=NOW,
        )),
    )
    return db, row, connector


@pytest.mark.parametrize("channel", [OneBotV11Connector.connector_id, QQBotConnector.connector_id])
async def test_matching_receipt_marks_once_even_for_a_previously_resolved_target(channel: str):
    db, row, connector = _case(channel)
    first = await perform_recall(db, connector=connector, target=TARGET, now=NOW)
    db.get.assert_awaited_once_with(
        Message, TARGET.message_id, populate_existing=True, with_for_update=True,
    )
    assert first.succeeded and first.receipt == connector.recall.return_value
    assert row.recalled_at == first.recalled_at == NOW
    assert row.recall_receipt_id == "deleted"
    second = await perform_recall(db, connector=connector, target=TARGET, now=NOW)
    assert second.attempts == 0 and not second.succeeded and second.receipt is None
    assert row.recall_state == "recalled" and row.recall_receipt_id == "deleted"
    connector.recall.assert_awaited_once_with(RecallRequest(
        platform_message_id="777", window_ref=TARGET.window_ref, is_group=True,
    ))


async def test_unsupported_does_not_issue_a_request_or_invent_a_receipt():
    db, row, connector = _case(supported=False)
    result = await perform_recall(db, connector=connector, target=TARGET, now=NOW)
    assert result.state is OutboundRecallState.unsupported
    assert result.receipt is None and result.attempts == 0
    assert row.recall_attempted_at is None and row.recall_receipt_id is None
    connector.recall.assert_not_awaited()


@pytest.mark.parametrize("change", [
    {"platform_message_id": " "}, {"window_id": "other_window"},
])
async def test_missing_platform_id_or_changed_window_cannot_delete(change: dict):
    db, row, connector = _case()
    result = await perform_recall(db, connector=connector, target=replace(TARGET, **change))
    assert not result.succeeded and result.attempts == 0 and result.receipt is None
    assert row.recalled_at is None
    connector.recall.assert_not_awaited()


@pytest.mark.parametrize("invalid", [
    {"platform_message_id": "888"}, {"platform_message_id": None}, {"channel": "qqbot"},
    {"receipt_id": ""}, {"receipt_id": " "}, {"receipt_id": "a" * 65},
    {"state": "recalled"}, None, object(),
    TimeoutError(), ChannelError(ChannelErrorKind.unreachable, "测试异常"),
])
async def test_untrusted_receipt_or_exception_is_uncertain_without_a_receipt(invalid: object):
    db, row, connector = _case()
    if isinstance(invalid, Exception):
        connector.recall.side_effect = invalid
    elif isinstance(invalid, dict):
        connector.recall.return_value = connector.recall.return_value.model_copy(update=invalid)
    else:
        connector.recall.return_value = invalid
    result = await perform_recall(db, connector=connector, target=TARGET, now=NOW)
    connector.recall.assert_awaited_once()
    assert result.state is OutboundRecallState.uncertain and result.receipt is None
    assert row.recall_state == "uncertain" and row.recall_attempted_at == NOW
    assert row.recall_receipt_id is None and row.recalled_at is None


@pytest.mark.parametrize("state", [
    OutboundRecallState.not_found, OutboundRecallState.unsupported,
    OutboundRecallState.expired, OutboundRecallState.uncertain,
])
async def test_matching_non_success_receipt_preserves_platform_state(state: OutboundRecallState):
    db, row, connector = _case()
    receipt = connector.recall.return_value.model_copy(update={"state": state})
    connector.recall.return_value = receipt
    result = await perform_recall(db, connector=connector, target=TARGET, now=NOW)
    assert result.state is state and result.receipt == receipt and not result.succeeded
    assert row.recall_state == state.value and row.recall_receipt_id == receipt.receipt_id
    assert row.recalled_at is None
    assert row.recall_attempted_at == (NOW if state is OutboundRecallState.uncertain else None)


async def test_explicit_retry_after_uncertain_still_observes_the_second_receipt():
    db, row, connector = _case()
    connector.recall.side_effect = [TimeoutError(), connector.recall.return_value]
    first = await perform_recall(db, connector=connector, target=TARGET, now=NOW)
    assert first.state is OutboundRecallState.uncertain and row.recalled_at is None
    second = await perform_recall(db, connector=connector, target=TARGET, now=NOW)
    assert connector.recall.await_count == 2
    assert second.succeeded and row.recalled_at == NOW and row.recall_receipt_id == "deleted"
