"""Read an explicitly linked job in its original domain. No duplicate queue or receipt."""

from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.desktop.service import work_field_result, work_fields, work_task
from ling.domains.media.service import (
    cancel_work_video,
    is_work_video,
    readable_media_evidence,
    video_result_matches,
)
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
        if not video_result_matches(job, row):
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


async def menu(db, actor, subject, *, video_ready=False, owner=None):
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
            if is_video and is_work_video(row.call_id):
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
    if opt.enabled and "computer" in opt.background_tools and owner and subject:
        for field in (await work_fields(db, actor, subject, owner=owner)).values():
            if field.ready:
                options.append(
                    dict(
                        ref="computer:" + field.id,
                        revision=field.revision,
                        name=field.label,
                        window_id=None,
                        state="available",
                        at=field.seen,
                        **field.requirements(),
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


async def select_input(db, actor, subject, window, ref, allowed, *, revision=None, owner=None):
    if ref.startswith("computer:") and "computer" in allowed and subject and owner:
        field = (await work_fields(db, actor, subject, owner=owner)).get(ref[9:])
        if field and field.ready and revision == field.revision:
            return field.stamp
    if ref.startswith("video:") and "video" in allowed:
        return original(await video(db, actor, subject, window, ref[6:]))
    if ref == "notepad:paired" and "desktop" in allowed:
        return pairing(await db.get(DesktopDeviceRow, actor))
    return None


def field_binding(w, a) -> dict:
    """Only references and a fingerprint cross to the desktop. Never copy the commission."""
    p = a.package
    return {
        "work_id": w.id,
        "attempt_id": a.id,
        "window_id": w.window_id,
        "kind": w.source["kind"],
        **({"check": p["computer"]["check"]} if "check" in p["computer"] else {}),
        "source_key": digest(
            [
                w.actor_id,
                w.subject_id,
                w.window_id,
                w.source.get("route"),
                w.request_key,
                w.revision,
                a.epoch,
                a.id,
                p["request"],
                p["args"],
                p["input_digest"],
                p["computer"],
            ]
        ),
    }


async def selected_field(db, w, a):
    item = a.package.get("computer")
    if not item or w.progress.get("external_blocked") or "inspiration" in w.source:
        return None
    field = (await work_fields(db, w.actor_id, w.subject_id)).get(item["id"])
    if not field or item != field.binding():
        return None
    if field.check == "value":
        if a.package.get("tool") != "computer.write":
            return None
    elif a.package.get("tool") != "computer.perform" or w.source.get("kind") not in {
        "chat",
        "owner",
    }:
        return None
    if w.source.get("kind") == "life":
        if (
            w.subject_id
            or w.window_id
            or not w.source.get("segment")
            or a.package["args"].get("scope_ref") != field.id
        ):
            return None
    elif not (
        w.subject_id
        and w.source.get("input_job") == "computer:" + field.id
        and w.source.get("input_grant") == field.stamp
        and w.source.get("input_owner") == field.owner
        and w.source.get("input_revision") == field.revision
    ):
        return None
    return field


async def field_result(db, w, a, *, cancel=False, forget=False):
    item = a.package["computer"]
    return await work_field_result(
        db,
        w.actor_id,
        a.package["run_id"],
        field_binding(w, a),
        item["id"],
        item["revision"],
        cancel=cancel,
        forget=forget,
    )


def verified(task):
    return (
        task
        and task.state == "succeeded"
        and task.step == "verified"
        and task.finished_at is not None
    )


class CompletedActivityHandler(Protocol):
    async def __call__(
        self,
        session: AsyncSession,
        *,
        actor_id: str,
        activity_id: str,
    ) -> bool: ...


async def retire(db, w, a, *, on_completed: CompletedActivityHandler | None, forget=False):
    """Stop only jobs created by this work. An independently linked job remains independent."""
    from ling.domains.work.observations import record_tool_result
    from ling.domains.work.service import interrupt, update_progress

    async def verified_result(at, **evidence):
        # Settle before the caller replaces the revision or clears the receipt.
        activity_id = await record_tool_result(
            db, w, a, at, "succeeded", {"verified": True, **evidence}
        )
        if activity_id is None or on_completed is None:
            raise RuntimeError("已验证的工作缺少活动或接收方")
        await on_completed(db, actor_id=w.actor_id, activity_id=activity_id)
        update_progress(w, observation={"tool_attempt": a.id})

    if a.package.get("domain") == "video" and a.state == "waiting_job":
        job = await cancel_work_video(db, a.id, actor=w.actor_id, now=utcnow())
        state = await collect_video(db, w, job, permitted=not forget)
        if job is not None and state == "succeeded":
            await verified_result(job.completed_at)
        else:
            a.state = state or "unknown"
    if a.package.get("domain") == "computer" and a.state == "waiting_job":
        result = await field_result(db, w, a, cancel=True, forget=forget)
        if result.state == "succeeded":
            if not forget and await selected_field(db, w, a):
                await verified_result(result.at, **result.receipt())
            else:
                a.state = "discarded"
        else:
            a.state = result.state
    if a.package.get("domain") == "desktop" and (a.state == "waiting_job" or forget):
        task = await work_task(db, w.actor_id, a.id, utcnow(), cancel=True, forget=forget)
        if a.state == "waiting_job":
            if not forget and task is not None and verified(task):
                await verified_result(task.finished_at)
            else:
                a.state = "unknown" if not task or task.started_at else "cancelled"
    interrupt(a)


async def collect_video(db, w, job, *, permitted):
    """Keep a reference to the verified result in the media domain, never a copy."""
    from ling.domains.work.service import update_progress

    if not job or job.state == "unknown":
        return "unknown"
    if job.state in PENDING:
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


def _approved_input(call, ev, tool):
    package = call.package
    if tool == "computer.perform":
        args = package.get("args") or {}
        if set(args) != {"goal"} or not isinstance(args["goal"], str) or not args["goal"].strip():
            return False
        refs, drafts = [], {}
    elif ev and package.get("args") == {"ref": ev.seq}:
        refs, drafts = [ev.seq], {ev.seq: ev.data["body"]}
    else:
        return False
    return (
        call.receipt.get("refs") == refs
        and package.get("refs") == refs
        and package.get("input_digest") == digest(drafts)
    )


async def proof(db, w, ev):
    """Bind a field write to its exact text, or a local review to its approved attempt."""
    computer = w.source.get("input_job", "").startswith("computer:")
    if computer or w.source.get("input_job") == "notepad:paired":
        domain = "computer" if computer else "desktop"
        from ling.infra.models import WorkAttempt, WorkEvent

        calls = select(WorkAttempt).where(
            WorkAttempt.work_id == w.id,
            WorkAttempt.revision == w.revision,
            WorkAttempt.runner == "tool",
            WorkAttempt.state == "succeeded",
        )
        for call in await db.scalars(calls):
            receipt = call.receipt
            tool = call.package.get("tool")
            if tool not in (
                {"computer.write", "computer.perform"} if computer else {"desktop.write"}
            ):
                continue
            if (
                call.package.get("domain") != domain
                or call.package.get("superseded")
                or not call.package.get("request")
                or call.package.get("approved") != call.package["request"]
                or not _approved_input(call, ev, tool)
                or receipt.get("call") != call.id
                or receipt.get("tool") != tool
                or receipt.get("verified") is not True
                or receipt.get("outcome") != "succeeded"
            ):
                continue
            if computer:
                if not call.package.get("run_id") or not await selected_field(db, w, call):
                    continue
                result = await field_result(db, w, call)
                if result.state != "succeeded" or any(
                    receipt.get(key) != value for key, value in result.receipt().items()
                ):
                    continue
            else:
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
                if tool == "computer.perform":
                    return {"kind": "computer", "ref": call.id, **result.receipt()}
                return {"kind": "computer" if computer else "notepad", "ref": call.id}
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


def local_only(w):
    """A text or delivery obligation can never be discharged by accepting a screen."""
    return bool(
        w.source.get("input_job", "").startswith("computer:")
        and not w.source.get("checks")
        and not w.progress.get("latest")
        and not w.progress.get("discrepancies")
        and not w.source.get("interval")
        and w.delivery["mode"] == "none"
    )


async def check(db, w, ev):
    ref = w.source.get("input_job") or w.source.get("job")
    if not ref:
        return None
    return {
        "kind": ref.partition(":")[0],
        "required": w.source.get("require_job", False),
        "passed": bool(await proof(db, w, ev)),
    }
