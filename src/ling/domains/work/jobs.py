"""Read an explicitly linked job in its original domain. No duplicate queue or receipt."""

from sqlalchemy import select

from ling.domains.media import jobs as media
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


def clips(actor, subject):
    now = utcnow()
    return select(MediaEvidenceRow).where(
        MediaEvidenceRow.actor_id == actor,
        MediaEvidenceRow.subject_id == subject,
        MediaEvidenceRow.kind == "video",
        MediaEvidenceRow.describe_failed_at.is_(None),
        readable_media_evidence(now=now),
        (MediaEvidenceRow.expires_at.is_(None)) | (MediaEvidenceRow.expires_at > now),
    )


async def video(db, actor, subject, window, key):
    if not window or not await private(db, actor, subject, window):
        return None
    return await db.scalar(
        clips(actor, subject)
        .where(
            MediaEvidenceRow.window_id == window,
            MediaEvidenceRow.id == key,
        )
        .execution_options(populate_existing=True)
    )


def original(row):
    return (
        digest(
            [
                row.actor_id,
                row.subject_id,
                row.window_id,
                row.id,
                row.media_ref,
                row.source_event_id,
                row.consent_subject_id,
                row.consent_revision,
            ]
        )
        if row
        else None
    )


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
    if kind != "media" or not window:
        return
    job = await db.get(MediaReadJob, key, populate_existing=True)
    if not job or (job.actor_id, job.subject_id, job.window_id, job.mode) != (
        actor,
        subject,
        window,
        "video",
    ):
        return
    row = await video(db, actor, subject, window, job.evidence_id)
    if not row or job.authorization_ref != f"{subject}:{row.consent_revision}":
        return
    observation = {"kind": kind, "state": job.state}
    if job.state == "succeeded":
        if (
            job.result_ref != row.id
            or not row.description
            or job.cancel_requested_at
            or not job.completed_at
        ):
            return
        if job.result_digest:
            if media.video_digest(row) != job.result_digest:
                return
        elif key.startswith(media.WORK_VIDEO_PREFIX) or row.updated_at > job.completed_at:
            # Older manual reads have no content hash. A later edit invalidates even those.
            return
        observation.update(description=row.description, origin=row.description_origin)
    return (digest([key, row.id, job.authorization_ref]), observation)


async def inspect(db, w):
    if not w.source.get("job"):
        return None
    result = await read(db, w.actor_id, w.subject_id, w.window_id, w.source["job"])
    if not result or result[0] != w.source["grant"]:
        return None
    if w.source.get("input_job", "").startswith("video:"):
        row = await video(db, w.actor_id, w.subject_id, w.window_id, w.source["input_job"][6:])
        if original(row) != w.source["input_grant"]:
            return None
    return result[1]


async def menu(db, actor, subject, *, video_ready=False):
    options = []
    for model, column in (
        (MediaReadJob, MediaReadJob.requested_at),
        (DesktopTaskRow, DesktopTaskRow.created_at),
    ):
        q = select(model).where(model.actor_id == actor).order_by(column.desc()).limit(20)
        if model is MediaReadJob:
            q = q.where(MediaReadJob.subject_id == subject)
        for row in await db.scalars(q):
            is_video = isinstance(row, MediaReadJob)
            if is_video and row.call_id.startswith(media.WORK_VIDEO_PREFIX):
                continue
            ref = "media:" + row.call_id if is_video else "desktop:" + row.id
            window = row.window_id if is_video else None
            result = await read(db, actor, subject, window, ref)
            if result:
                options.append(
                    dict(
                        ref=ref,
                        window_id=window,
                        state=result[1]["state"],
                        at=row.requested_at if is_video else row.created_at,
                    )
                )
    from ling.domains.work.service import policy

    _, opt = await policy(db, actor)
    if opt.enabled and video_ready and "video" in opt.background_tools:
        q = clips(actor, subject).order_by(MediaEvidenceRow.created_at.desc()).limit(20)
        for clip in await db.scalars(q):
            win = await private(db, actor, subject, clip.window_id)
            if win and not win.external_tools_paused:
                options.append(
                    dict(
                        ref="video:" + clip.id,
                        window_id=clip.window_id,
                        state="available",
                        at=clip.created_at,
                    )
                )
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
    if ref.startswith("video:") and "video" in allowed:
        return original(await video(db, actor, subject, window, ref[6:]))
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

    if a.package.get("domain") == "video" and a.state == "waiting_job":
        from ling.domains.work.observations import received
        from ling.domains.work.service import update_progress

        job = await media.work_video(db, a.id, actor=w.actor_id, now=utcnow(), cancel=True)
        state = await collect_video(db, w, job, permitted=not forget)
        if state == "succeeded":
            await received(db, w, a, job.completed_at, state, {"verified": True})
            update_progress(w, observation={"tool_attempt": a.id})
        else:
            a.state = state or "unknown"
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


async def collect_video(db, w, job, *, permitted):
    """Keep a reference to the verified result in the media domain, never a copy."""
    from ling.domains.work.service import update_progress

    if not job or job.state == "unknown":
        return "unknown"
    if job.state in media.ACTIVE_STATES:
        if not permitted:
            return "unknown" if job.model_started_at else "cancelled"
        return None
    if job.state != "succeeded":
        return job.state
    if not permitted or job.evidence_id != w.source["input_job"][6:] or not job.completed_at:
        return "discarded"
    clip = await video(db, w.actor_id, w.subject_id, w.window_id, job.evidence_id)
    if original(clip) != w.source["input_grant"]:
        return "discarded"
    ref = "media:" + job.call_id
    result = await read(db, w.actor_id, w.subject_id, w.window_id, ref)
    if not result or result[1]["state"] != "succeeded":
        return "discarded"
    w.source = {**w.source, "job": ref, "grant": result[0]}
    update_progress(w, job_digest=digest(result[1]))
    return "succeeded"


async def proof(db, w, ev):
    """The named job must support the exact claim being made about the submitted draft."""
    if w.source.get("input_job") == "notepad:paired":
        if not ev:
            return None
        from ling.infra.models import WorkAttempt, WorkEvent

        calls = select(WorkAttempt).where(
            WorkAttempt.work_id == w.id,
            WorkAttempt.revision == w.revision,
            WorkAttempt.runner == "tool",
            WorkAttempt.state == "succeeded",
        )
        for call in await db.scalars(calls):
            receipt = call.receipt
            if (
                call.package.get("domain") != "desktop"
                or call.package.get("superseded")
                or not call.package.get("request")
                or call.package.get("approved") != call.package["request"]
                or call.package.get("tool") != "desktop.write"
                or call.package.get("args") != {"ref": ev.seq}
                or receipt.get("refs") != [ev.seq]
                or call.package.get("refs") != [ev.seq]
                or call.package.get("input_digest") != digest({ev.seq: ev.data["body"]})
                or receipt.get("call") != call.id
                or receipt.get("tool") != "desktop.write"
                or receipt.get("verified") is not True
                or receipt.get("outcome") != "succeeded"
            ):
                continue
            task = await db.get(DesktopTaskRow, (w.actor_id, call.id), populate_existing=True)
            if not verified(task) or task.source != "work" or task.text != ev.data["body"]:
                continue
            accepted = await db.scalar(
                select(WorkEvent.seq)
                .where(
                    WorkEvent.work_id == w.id,
                    WorkEvent.revision == w.revision,
                    WorkEvent.kind == "tool_result",
                    WorkEvent.data["state"].astext == "succeeded",
                    WorkEvent.activity_id.is_not(None),
                    WorkEvent.data["target"].astext == call.id,
                    WorkEvent.data["digest"].astext == digest(receipt),
                )
                .limit(1)
            )
            if accepted is not None:
                return {"kind": "notepad", "ref": call.id}
        return None
    if ref := w.source.get("job"):
        result = await inspect(db, w)
        if (
            not result
            or result["state"] != "succeeded"
            or digest(result) != w.progress.get("job_digest")
        ):
            return None
        if result.get("verified") is True or result.get("description"):
            return {
                "kind": (w.source.get("input_job") or ref).partition(":")[0],
                "ref": ref.partition(":")[2],
            }
    return None


async def check(db, w, ev):
    ref = w.source.get("input_job") or w.source.get("job")
    if not ref:
        return None
    return {
        "kind": ref.partition(":")[0],
        "required": w.source.get("require_job", False),
        "passed": bool(await proof(db, w, ev)),
    }
