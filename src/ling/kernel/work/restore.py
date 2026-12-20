"""Assemble recovery services in the backup image, before either writer starts."""

import asyncio
import json
import sys

from ling.domains.work.restore import quarantine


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
