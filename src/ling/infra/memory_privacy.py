"""Read-only predicates for the shared memory cleanup ledger."""

from __future__ import annotations

from sqlalchemy import ColumnElement, SQLColumnExpression, and_, func, literal, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from ling.infra.models import (
    ActorAccount,
    MemoryImportForgetMarker,
    MemoryPurgeTombstone,
    MemoryRow,
    Message,
    Subject,
    User,
)

OPEN_PURGE_STATES = ("pending", "running", "failed")


def open_purge_exists(subject_id: str | SQLColumnExpression[str | None]) -> ColumnElement[bool]:
    return select(MemoryPurgeTombstone.id).where(
        MemoryPurgeTombstone.subject_id == subject_id,
        MemoryPurgeTombstone.state.in_(OPEN_PURGE_STATES),
    ).correlate_except(MemoryPurgeTombstone).exists()


async def has_open_purge(session: AsyncSession, *, subject_id: str) -> bool:
    """只在调用方的事务中查墓碑，未能确认时不能使用来源。"""
    pending = await session.scalar(select(open_purge_exists(subject_id)))
    if pending is None:
        raise RuntimeError("无法确认记忆清除状态")
    return pending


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


def verified_archive(scoped_subject_id: str | None = None) -> ColumnElement[bool]:
    """Use the same current login proof for the record and all of its projections."""
    forgotten_import = select(MemoryImportForgetMarker.source_key).where(
        MemoryImportForgetMarker.source_key == MemoryRow.import_key,
    ).exists()
    owner_has_login = select(User.id).where(User.subject_id == Subject.id).correlate(Subject).exists()
    account_key = func.concat(ActorAccount.connector_instance, ":", ActorAccount.external_account_id)
    owner_qq = MemoryRow.import_source["owner_qq"].as_string()
    target = MemoryRow.subject_id if scoped_subject_id is None else literal(scoped_subject_id)
    bindings = select(ActorAccount.external_account_id, account_key).join(
        Subject, Subject.id == ActorAccount.subject_id,
    ).where(
        ActorAccount.revoked_at.is_(None),
        ActorAccount.proof.in_(("proven", "admin")),
        or_(Subject.id == target, (Subject.merged_into == target) & ~owner_has_login),
    )
    verified_import: ColumnElement[bool]
    if scoped_subject_id is None:
        verified_import = bindings.where(
            ActorAccount.external_account_id == owner_qq, account_key == MemoryRow.source_account,
        ).correlate(MemoryRow).exists()
    else:
        # One subject's current account pairs can be hashed once in this
        # statement, not searched once per imported assertion. Never cache
        # authorization between queries.
        verified_import = (MemoryRow.subject_id == scoped_subject_id) & tuple_(owner_qq, MemoryRow.source_account).in_(bindings)
    return ~forgotten_import & verified_import & MemoryRow.archive_reason.is_distinct_from("source_restricted")
