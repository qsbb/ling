"""Read-only predicates for the shared memory cleanup ledger."""

from __future__ import annotations

from sqlalchemy import ColumnElement, SQLColumnExpression, and_, select

from ling.infra.models import MemoryPurgeTombstone, Message

OPEN_PURGE_STATES = ("pending", "running", "failed")


def open_purge_exists(subject_id: str | SQLColumnExpression[str | None]) -> ColumnElement[bool]:
    return select(MemoryPurgeTombstone.id).where(
        MemoryPurgeTombstone.subject_id == subject_id,
        MemoryPurgeTombstone.state.in_(OPEN_PURGE_STATES),
    ).correlate_except(MemoryPurgeTombstone).exists()


def active_message(*, include_confirmed_stops: bool = False) -> ColumnElement[bool]:
    state = Message.state == "completed"
    if include_confirmed_stops:
        state = state | confirmed_stop()
    return and_(
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
        Message.recalled_at.is_(None), state, Message.text != "",
    )


def confirmed_stop() -> ColumnElement[bool]:
    """A timed-out generation can still have an independently acknowledged text prefix."""
    return and_(
        Message.role == "actor", Message.state == "stopped", Message.output_modality == "text",
        Message.turn_id.is_not(None), Message.delivery_confirmed_at.is_not(None),
    )
