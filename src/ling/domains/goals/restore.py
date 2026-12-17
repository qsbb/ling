"""Reapply content-free owner decisions before making an older database visible."""

import asyncio
import json
import sys

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ling.domains.goals.service import direction_key, direction_revision
from ling.infra.models import GoalRow, IdempotencyKey
from ling.infra.security import new_id


async def replay(db, markers):
    updates = {}
    for scope, key, value in markers:
        if scope not in {"goal.create", "goal.revision"} or not key:
            raise ValueError("方向核对记录无效")
        # A lost receipt may refer to a creation after this snapshot. Keep its key
        # spent without copying the contents or rebuilding the missing direction.
        create = scope == "goal.create"
        if not create:
            updates[key] = value
        stmt = insert(IdempotencyKey).values(
            id=new_id("idem"),
            scope=scope,
            key=key,
            result_ref=None if create else value,
        )
        if create:
            stmt = stmt.on_conflict_do_nothing(index_elements=["scope", "key"])
        else:
            stmt = stmt.on_conflict_do_update(
                index_elements=["scope", "key"],
                set_={"result_ref": value},
                where=IdempotencyKey.result_ref != "forgotten",
            )
        await db.execute(stmt)
    if not updates:
        return
    # The newer title and note stay on the source. Only retain an identical
    # revision in the restored database. An independent commitment survives.
    for row in await db.scalars(select(GoalRow).with_for_update()):
        key = direction_key(row)
        if key in updates and updates[key] != direction_revision(row):
            await db.delete(row)


async def main(markers):
    from ling.config import Settings
    from ling.infra.db import dispose_engine, init_engine, session_scope

    init_engine(Settings())
    try:
        async with session_scope() as db:
            await replay(db, markers)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main(json.load(sys.stdin)))
