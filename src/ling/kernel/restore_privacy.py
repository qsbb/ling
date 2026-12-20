"""Replay content-free forgetting state against an offline restored database."""

import asyncio
import sys

from sqlalchemy.ext.asyncio import AsyncSession

from ling.config import Settings
from ling.domains.memory.gist_decisions import restore_decision
from ling.domains.memory.restore_privacy import ForgetState, needs_withdrawal, restore_generations
from ling.infra.db import dispose_engine, init_engine, session_scope
from ling.kernel.forget_source import apply_import_forget, apply_source_forget


async def replay_forgetting(session: AsyncSession, state: ForgetState) -> None:
    """Apply the same invalidations as live requests before restoring summary decisions."""
    await restore_generations(session, state)
    for marker in state.sources:
        if await needs_withdrawal(session, marker):
            await apply_source_forget(session, **marker.model_dump())
    for imported in state.imports:
        await apply_import_forget(session, **imported.model_dump())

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
