"""Assemble recovery services in the backup image, before either writer starts."""

import asyncio
import json
import sys

from ling.domains.desktop import recovery as desktop_recovery
from ling.domains.memory.service import remember_completed_activity
from ling.domains.work import restore


async def quarantine(db, markers):
    await desktop_recovery.quarantine(db)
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
