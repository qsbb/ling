"""A partial receipt must not expose a different version of a draft."""

from __future__ import annotations

import pytest

from ling.config import Settings
from ling.infra.models import Message
from ling.infra.reply_transcript import original_text, retain_text
from ling.infra.security import SecretBox

FIRST = "好呀。"
MORE = "再去选照片吧。"
BODY = f"{FIRST}\n\n{MORE}\n\n带上那盏小灯。"


def draft() -> Message:
    return Message(
        id="delivery_row", window_id="window", turn_id="turn", attempt=1, state="completed",
        role="actor", text=BODY, origin="model_inference", output_modality="text", sequence=1,
    )


@pytest.mark.parametrize("field", ["id", "window_id", "turn_id", "attempt", "text"])
def test_sealed_tail_is_bound_to_its_acknowledged_prefix_and_target(field: str) -> None:
    box = SecretBox(Settings(root_key="fixture-a"))
    row = draft()
    retain_text(row, original=BODY, confirmed=FIRST, complete=False, box=box)
    assert row.delivery_confirmed_at and row.text == FIRST
    assert row.pending_group_delivery and MORE not in row.pending_group_delivery
    assert original_text(row, box) == BODY
    assert original_text(row, None) is None
    assert original_text(row, SecretBox(Settings(root_key="fixture-b"))) is None
    setattr(row, field, 2 if field == "attempt" else "other")
    assert original_text(row, box) is None


def test_receipts_can_only_extend_the_same_prefix() -> None:
    row = draft()
    box = SecretBox(Settings(root_key="fixture-a"))
    retain_text(row, original=BODY, confirmed=FIRST, complete=False, box=None)
    retain_text(row, original=BODY, confirmed=MORE, complete=False, box=box)
    retain_text(row, original=BODY, confirmed=FIRST, complete=True, box=box)
    assert row.delivery_confirmed_at is None and row.text == BODY
    retain_text(row, original=BODY, confirmed=FIRST, complete=False, box=box)
    when = row.delivery_confirmed_at
    assert when and row.text == FIRST
    prefix = FIRST + "\n" + MORE
    retain_text(row, original=BODY, confirmed=prefix, complete=False, box=box)
    retain_text(row, original=BODY, confirmed=FIRST, complete=False, box=box)
    assert row.text == prefix and original_text(row, box) == BODY
    retain_text(row, original=BODY, confirmed=BODY, complete=True, box=box)
    retain_text(row, original=BODY, confirmed=FIRST, complete=False, box=box)
    assert row.text == BODY and row.delivery_confirmed_at == when and row.pending_group_delivery is None
