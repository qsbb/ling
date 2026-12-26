"""Withdraw selected private observations with the device locked, including derived tasks."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_use as cu
from ling.infra.models import utcnow


def matching(grant: cu.Grant):
    return (
        cu.Run.actor_id == grant.actor_id,
        cu.Run.grant_id == grant.id,
        cu.Run.grant_revision == grant.revision,
        cu.Run.source == "life",
    )


async def retained(db: AsyncSession, grant: cu.Grant) -> list[c.ReadingView]:
    # Never read or decrypt the content for the management view.
    end = cu.Run.evidence["reading_until"].as_float()
    rows = await db.execute(
        select(cu.Run.id, cu.Run.updated_at, end)
        .where(
            *matching(grant),
            cu.Run.state == "ended",
            cu.Run.reason == "reflected",
            cu.Run.sealed != "",
            end > utcnow().timestamp(),
        )
        .order_by(cu.Run.updated_at.desc(), cu.Run.id)
    )
    return [
        c.ReadingView(id=key, recorded_at=when, expires_at=datetime.fromtimestamp(until, UTC))
        for key, when, until in rows
    ]


async def withdraw(
    db: AsyncSession,
    device: cu.Device,
    grant: cu.Grant,
    key: str,
) -> c.ReadingRemoval | None:
    root = await db.scalar(
        select(cu.Run).where(
            *matching(grant),
            cu.Run.id == key,
            cu.Run.state == "ended",
            cu.Run.reason == "reflected",
        )
    )
    if not root:
        return None

    # Only the original activity can start a child, with an increasing source_step.
    # A sibling without this specific dependency is independently authorized.
    rows = await db.scalars(
        select(cu.Run)
        .where(
            *matching(grant),
            cu.Run.binding["activity_id"].as_string() == root.binding["activity_id"],
            cu.Run.binding["source_step"].as_integer() > root.binding["source_step"],
        )
        .order_by(cu.Run.binding["source_step"].as_integer())
    )
    seen = {root.id}
    removed = int(bool(root.sealed))
    root.sealed = ""
    stopped = 0
    pending = False
    for run in rows:
        if run.binding.get("reading_id") not in seen:
            continue
        seen.add(run.id)
        if run.reason == "reflected" and run.sealed:
            removed += 1
        if not cu.terminal(run):
            await cu.interrupt(db, device, run, "source_changed")
            stopped += 1
        # Revocation never manufactures a "not called" receipt for issued input.
        pending |= cu.owns_input(device, run)
        run.sealed = ""
    return c.ReadingRemoval(removed=removed, stopped=stopped, awaiting_receipt=pending)
