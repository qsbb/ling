"""Assemble recovery services in the backup image, before either writer starts."""

import asyncio
import json
import sys

from sqlalchemy import select

from ling.domains.desktop import recovery as desktop_recovery
from ling.domains.memory.service import remember_completed_activity
from ling.domains.work import restore
from ling.infra.models import WorkRow, utcnow
from ling.kernel.private_practice import quarantine_studies
from ling.kernel.work import invitation


async def quarantine(db, markers):
    await quarantine_studies(db, utcnow())
    await desktop_recovery.quarantine(db)
    # These grants live on completed private works, separate from delivery.
    # A reader may have withdrawn after the snapshot without changing revision.
    pending = select(WorkRow).where(WorkRow.source["invitation"].astext.is_not(None))
    for work in await db.scalars(pending.with_for_update()):
        await invitation.withdraw(db, work, work.source["invitation"]["opportunity"])
    await restore.quarantine(db, markers, on_completed=remember_completed_activity)


async def main(markers):
    from ling.config import Settings
    from ling.infra.db import dispose_engine, init_engine, session_scope

    init_engine(Settings())
    try:
        async with session_scope() as db:
            await quarantine(db, markers)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main(json.load(sys.stdin)))
