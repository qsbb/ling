"""Reconcile a restored work queue offline, before starting either writer."""

import asyncio
import json
import sys

from sqlalchemy import inspect, select, update

from ling.domains.knowledge.service import KnowledgeService
from ling.domains.work import grants
from ling.domains.work.jobs import retire
from ling.domains.work.service import attempts, erase, record, update_progress
from ling.infra.models import WorkPolicy, WorkRow, WorkRunnerProbe


async def quarantine(db, markers):
    # Old snapshots cannot prove that an effect has not occurred in the meantime.
    # Keep the budget spent, invalidate capabilities and require an explicit restart.
    await KnowledgeService(db).suspend_restored_work_grants()
    connection = await db.connection()
    if await connection.run_sync(
        lambda conn: inspect(conn).has_table(WorkRunnerProbe.__tablename__)
    ):
        # No pending job, old success or failure is portable to a restored host.
        # Keep only the fact that this binding requires a fresh worker check.
        await db.execute(
            update(WorkRunnerProbe).values(revision=-1, state="expired", result={}, checked_at=None)
        )
    for policy in await db.scalars(select(WorkPolicy).with_for_update()):
        policy.revision += 1
        policy.options = {
            **policy.options,
            "internal": False,
            "runners": [],
            "background_tools": [],
        }

    for w in await db.scalars(
        select(WorkRow).where(WorkRow.state != "forgotten").with_for_update()
    ):
        current = markers.get(w.id)
        if current and (
            current["actor"] != w.actor_id
            or current["state"] == "forgotten"
            or current["revision"] > w.revision
        ):
            await erase(db, w)
            continue
        grants.withdraw(w)
        w.epoch += 1
        w.wake_at = None
        update_progress(w, external_blocked=True)
        for a in await attempts(db, w):
            await retire(db, w, a)
            if a.state == "stopping":
                a.state = "unknown"
            if a.runner not in {"delivery", "self"}:
                a.package = {}
                a.receipt = {}
        if w.delivery["state"] in {"queued", "sending", "sent", "unknown"}:
            w.delivery = {**w.delivery, "state": "unknown", "inspect": False}
        elif w.delivery["state"] == "pending":
            w.delivery = {"mode": w.delivery["mode"], "state": "permission"}
        if current and current["state"] == "cancelled":
            w.state = "cancelled"
        if w.state not in {"completed", "cancelled"}:
            w.state = "receipt" if w.delivery["state"] == "unknown" else "paused"
        record(db, w, "restore_review")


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
