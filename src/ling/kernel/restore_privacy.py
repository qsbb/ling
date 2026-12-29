"""Replay content-free forgetting state against an offline restored database."""

import asyncio
import sys

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.memory.gist_decisions import restore_decision
from ling.domains.memory.restore_privacy import ForgetState, needs_withdrawal, restore_generations
from ling.infra.db import dispose_engine, init_engine, session_scope
from ling.infra.models import (
    MemoryImportAlias,
    MemoryImportForgetMarker,
    MemoryRow,
    MemorySourceForgetMarker,
    Message,
)
from ling.kernel.forget_source import apply_import_forget, apply_source_forget
from ling.kernel.restore_routes import restore_routes


async def _reapply_imports(session: AsyncSession, state: ForgetState) -> None:
    # A single group erasure may already have cleared tens of thousands of
    # originals. Only surviving rows or aliases need the full family lookup.
    for offset in range(0, len(state.imports), 2000):
        page = state.imports[offset:offset + 2000]
        keys = {item.source_key for item in page}
        active = set(await session.scalars(select(MemoryRow.import_key).where(MemoryRow.import_key.in_(keys))))
        for root, alias in await session.execute(select(
            MemoryImportAlias.source_key, MemoryImportAlias.alias_key,
        ).where(or_(MemoryImportAlias.source_key.in_(keys), MemoryImportAlias.alias_key.in_(keys)))):
            active.update((root, alias))
        missing = [mark.model_dump() for mark in page if mark.source_key not in active]
        if missing:
            await session.execute(insert(MemoryImportForgetMarker).on_conflict_do_nothing(), missing)
        for item in page:
            if item.source_key in active:
                await apply_import_forget(session, **item.model_dump())


async def _reapply_messages(session: AsyncSession, state: ForgetState) -> None:
    for offset in range(0, len(state.sources), 2000):
        page = state.sources[offset:offset + 2000]
        marker = MemorySourceForgetMarker
        processed = {tuple(row) for row in await session.execute(
            select(marker.message_id, marker.window_id, marker.turn_id, marker.subject_id)
            .join(Message, Message.id == marker.message_id)
            .where(marker.message_id.in_([item.message_id for item in page]),
                   Message.memory_hidden_at.is_not(None), Message.window_id == marker.window_id,
                   or_(Message.turn_id == marker.turn_id,
                       Message.turn_id.is_(None) & (Message.id == marker.turn_id)))
        )}
        for item in page:
            if (item.message_id, item.window_id, item.turn_id, item.subject_id) in processed:
                continue
            if await needs_withdrawal(session, item):
                await apply_source_forget(session, **item.model_dump())


async def replay_forgetting(session: AsyncSession, state: ForgetState) -> None:
    """Apply the same invalidations as live requests before restoring summary decisions."""
    if state.routes is not None:
        await restore_routes(session, state.routes)
    await restore_generations(session, state)
    await _reapply_messages(session, state)
    await _reapply_imports(session, state)

    versions: dict[str, int] = {}
    for decision in sorted(state.decisions, key=lambda d: d.through):
        await restore_decision(session, decision, versions=versions)


async def _run(state: ForgetState) -> None:
    init_engine(Settings())
    try:
        async with session_scope() as session:
            await replay_forgetting(session, state)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(_run(ForgetState.model_validate_json(sys.stdin.buffer.read())))
