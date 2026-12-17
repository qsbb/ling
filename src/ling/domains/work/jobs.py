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
    return options
