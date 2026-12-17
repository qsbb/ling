"""Read an explicitly linked job in its original domain. No duplicate queue or receipt."""

from sqlalchemy import select

from ling.domains.media.service import readable_media_evidence
from ling.domains.work.service import digest, private
from ling.infra.models import (
    DesktopDeviceRow,
    DesktopTaskRow,
    MediaEvidenceRow,
    MediaReadJob,
    utcnow,
)

PENDING = {"pending", "queued", "running"}


async def read(db, actor, subject, window, ref):
    kind, _, key = ref.partition(":")
    if kind == "desktop":
        # A status grant is bound to this pairing. Never copy the Notepad text.
        device = await db.get(DesktopDeviceRow, actor, populate_existing=True)
        task = await db.get(DesktopTaskRow, (actor, key), populate_existing=True)
        if (
            not device
            or not device.token_hash
            or device.paused
            or not task
            or task.source != "manual"
        ):
            return
        verified = (
            task.state == "succeeded" and task.step == "verified" and task.finished_at is not None
        )
        return (
            digest([key, device.token_hash]),
            {"kind": kind, "state": task.state, "verified": verified},
        )
    if kind != "media" or not window or not await private(db, actor, subject, window):
        return
    job = await db.get(MediaReadJob, key, populate_existing=True)
    if not job or (job.actor_id, job.subject_id, job.window_id, job.mode) != (
        actor,
        subject,
        window,
        "video",
    ):
        return
    now = utcnow()
    row = await db.scalar(
        select(MediaEvidenceRow)
        .where(
            MediaEvidenceRow.id == job.evidence_id,
            MediaEvidenceRow.kind == "video",
            MediaEvidenceRow.actor_id == actor,
            MediaEvidenceRow.subject_id == subject,
            MediaEvidenceRow.window_id == window,
            readable_media_evidence(now=now),
            (MediaEvidenceRow.expires_at.is_(None)) | (MediaEvidenceRow.expires_at > now),
        )
        .execution_options(populate_existing=True)
    )
    if not row or job.authorization_ref != f"{subject}:{row.consent_revision}":
        return
    observation = {"kind": kind, "state": job.state}
    if job.state == "succeeded":
        if job.result_ref != row.id or not row.description or job.cancel_requested_at:
            return
        observation.update(description=row.description, origin=row.description_origin)
    return (digest([key, row.id, job.authorization_ref]), observation)


async def inspect(db, w):
    if not w.source.get("job"):
        return None
    result = await read(db, w.actor_id, w.subject_id, w.window_id, w.source["job"])
    if not result or result[0] != w.source["grant"]:
        return None
    return result[1]


async def menu(db, actor, subject):
    options = []
    for model, column in (
        (MediaReadJob, MediaReadJob.requested_at),
        (DesktopTaskRow, DesktopTaskRow.created_at),
    ):
        q = select(model).where(model.actor_id == actor).order_by(column.desc()).limit(20)
        if model is MediaReadJob:
            q = q.where(MediaReadJob.subject_id == subject)
        for row in await db.scalars(q):
            media = isinstance(row, MediaReadJob)
            ref = "media:" + row.call_id if media else "desktop:" + row.id
            window = row.window_id if media else None
            result = await read(db, actor, subject, window, ref)
            if result:
                options.append(
                    dict(
                        ref=ref,
                        window_id=window,
                        state=result[1]["state"],
                        at=row.requested_at if media else row.created_at,
                    )
                )
    from ling.domains.work.service import policy

    _, opt = await policy(db, actor)
    if opt.enabled and "desktop" in opt.background_tools:
        device = await db.get(DesktopDeviceRow, actor)
        if pairing(device):
            options.append(
                dict(
                    ref="notepad:paired",
                    name=device.name,
                    state="available",
                    at=device.last_seen_at,
                    window_id=None,
                )
            )
    return options


def pairing(device):
    if not device or device.paused or not device.token_hash:
        return None
    return digest([device.actor_id, device.token_hash, device.name])


async def select_input(db, actor, subject, window, ref, allowed):
    if ref == "notepad:paired" and "desktop" in allowed:
        return pairing(await db.get(DesktopDeviceRow, actor))
    return None


def verified(task):
    return (
        task
        and task.state == "succeeded"
        and task.step == "verified"
        and task.finished_at is not None
    )


async def retire(db, w, a, *, forget=False):
    """Stop only jobs created by this work. An independently linked job remains independent."""
    from ling.domains.desktop import service as desktop
    from ling.domains.work.service import interrupt

    if a.package.get("domain") == "desktop" and (a.state == "waiting_job" or forget):
        task = await desktop.work_task(db, w.actor_id, a.id, utcnow(), cancel=True)
        if a.state == "waiting_job":
            if not forget and verified(task):
                from ling.domains.work.observations import received
                from ling.domains.work.service import update_progress

                await received(db, w, a, task.finished_at, "succeeded", {"verified": True})
                update_progress(w, observation={"tool_attempt": a.id})
            else:
                a.state = "unknown" if not task or task.started_at else "cancelled"
        if task and forget:
            task.text = ""
    interrupt(a)
