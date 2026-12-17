"""Keep the platform-confirmed prefix readable while the original can still be retried."""

from __future__ import annotations

from hashlib import sha256

from cryptography.exceptions import InvalidTag

from ling.infra.models import Message, utcnow
from ling.infra.security import SecretBox


def _binding(row: Message, prefix: str) -> str:
    # The existing sealed-plan column also holds ordinary group plans. An
    # interrupted private send or worker retry must never open those envelopes.
    digest = sha256(prefix.encode()).hexdigest()
    return f"parts:{row.window_id}:{row.turn_id}:{row.id}:{row.attempt}:{digest}:"


def original_text(row: Message, box: SecretBox | None) -> str | None:
    if not row.pending_group_delivery:
        return row.text
    if box is None:
        return None
    try:
        value = box.decrypt(row.pending_group_delivery)
    except (ValueError, InvalidTag):
        return None
    binding = _binding(row, row.text)
    return value.removeprefix(binding) if value.startswith(binding) else None


def retain_text(
    row: Message, *, original: str, confirmed: str, complete: bool, box: SecretBox | None,
) -> None:
    """Caller holds the current attempt and message locks. A partial cannot shorten prior proof."""
    if (not confirmed or row.role != "actor" or row.state not in {"completed", "stopped"}
            or row.output_modality != "text" or row.retracted_at or row.recalled_at or row.memory_hidden_at
            or row.recovery_record_only or original_text(row, box) != original):
        return
    # Splitting paragraphs changes whitespace at the boundary of a part.
    received = "".join(confirmed.split())
    planned = "".join(original.split())
    if not received or not planned.startswith(received) or (complete and planned != received):
        return
    if not complete:
        if box is None:
            return
        if row.delivery_confirmed_at is not None and (
            not row.pending_group_delivery or not confirmed.startswith(row.text + "\n")
        ):
            return
        row.pending_group_delivery = box.encrypt(_binding(row, confirmed) + original)
        row.text = confirmed
    else:
        row.pending_group_delivery = None
        row.text = original
    if row.delivery_confirmed_at is None:
        row.delivery_confirmed_at = utcnow()
