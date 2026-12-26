"""Disarm computer permissions on a restored database before starting either writer."""

from sqlalchemy import inspect, select

from ling.domains.desktop import computer_use as cu
from ling.infra.models import utcnow


async def quarantine(db) -> None:
    connection = await db.connection()
    if not await connection.run_sync(lambda c: inspect(c).has_table(cu.Grant.__tablename__)):
        return  # Older backups are replayed before migrations.

    now = utcnow()
    for device in await db.scalars(select(cu.Device).with_for_update()):
        if device.computer_link:
            device.computer_epoch += 1
            device.computer_link = None
        await cu.forget_readings(db, device.actor_id)
        for grant in await cu.grants(db, device):
            grant.revoked_at = now
            grant.revision += 1

        active = select(cu.Run).where(cu.Run.actor_id == device.actor_id, cu.Run.state != "ended")
        for run in await db.scalars(active):
            if run.reason == "backup_restored" and run.state == "stopping":
                continue
            # Even a queued operation might have run after the snapshot was taken.
            run.decision = None
            run.sealed = ""
            run.evidence = {**run.evidence, "uncertain": True}
            if cu.owns_input(device, run):
                # Keep the original operation queryable. The next connection must
                # wait for expiry and local handover before reporting its journal.
                cu.transition(run, "stopping", "backup_restored")
                continue
            if run.seq:
                step = await db.scalar(
                    select(cu.Step).where(cu.Step.run_id == run.id, cu.Step.seq == run.seq)
                )
                if step and step.phase != "settled":
                    cu.settle_step(step, "unknown", "unknown", now)
            cu.end(db, run, "backup_restored", "unresolved")
