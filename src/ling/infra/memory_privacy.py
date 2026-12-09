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


def active_message() -> ColumnElement[bool]:
    return and_(
        Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
        Message.recalled_at.is_(None), Message.state == "completed", Message.text != "",
    )
