"""投递核对的共享类型与原能力入口必须兼容。"""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from ling.capabilities import delivery
from ling.contracts.v1 import DeliveryReceipt, DeliveryState, OperationState
from ling.ports.channel import ReceiptQuery
from ling.ports.delivery import DeliveryOutcome, ReceiptClaim


def test_original_outcome_is_shared_and_requires_evidence() -> None:
    assert delivery.DeliveryOutcome is DeliveryOutcome
    outcome = delivery.DeliveryOutcome("op", OperationState.succeeded, object(), "")
    assert outcome.delivered and not outcome.skipped
    assert not replace(outcome, receipt=None).delivered
    assert not replace(outcome, state=OperationState.uncertain).delivered


async def test_original_lookup_preserves_claim_and_query_behavior() -> None:
    now = datetime.now(UTC)
    request = ReceiptQuery(operation_id="op", window_ref="private-ref", is_group=None)
    saved = DeliveryReceipt(
        receipt_id="saved-id", operation_id="op", channel="fake",
        state=DeliveryState.delivered, observed_at=now,
    )
    lookup = delivery.ReceiptLookup(request, now, None, saved, None)
    assert isinstance(lookup, ReceiptClaim)
    assert "private-ref" not in repr(lookup)
    assert "saved-id" not in repr(lookup)
    connector = AsyncMock()
    connector.query_receipt.return_value = saved
    assert await lookup.fetch(connector) is saved
    with pytest.raises(TimeoutError):
        await replace(lookup, saved=None, claim_until=now).fetch(connector)
    connector.query_receipt.assert_not_awaited()
    assert await replace(lookup, saved=None).fetch(connector) is saved
    connector.query_receipt.assert_awaited_once_with(request)
