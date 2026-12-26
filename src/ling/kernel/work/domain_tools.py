"""Issue an approved job to the owning service, then wait for that service's facts."""

from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import TypeAdapter
from sqlalchemy import select

from ling.contracts.desktop import NoteText
from ling.domains.desktop import service as desktop
from ling.domains.media import jobs as media
from ling.domains.media.describe import VIDEO_PROFILE
from ling.domains.work import jobs, service
from ling.domains.work.service import digest, ensure, record
from ling.infra.models import DesktopDeviceRow, WorkAttempt, WorkRow, utcnow
from ling.infra.security import new_id
from ling.kernel.solitude import config
from ling.kernel.work import computer, external

WATCH = "media.watch_video"
WRITE = "desktop.write"
FIELD = computer.WRITE
NOTE = TypeAdapter(NoteText)


async def video_route(db, settings):
    cfg = await config(db, settings)
    target = cfg.resolve_profile(VIDEO_PROFILE)
    if not target.usable or not target.provider_id or not target.model_id:
        return None
    provider = cfg.providers[target.provider_id]
    if provider.kind == "fake" and not cfg.test_mode:
        return None
    binding = cfg.routing_binding(VIDEO_PROFILE)
    name = f"{target.provider_id} / {target.model_id}"
    host = urlsplit(provider.base_url or "").hostname
    if host:
        name += f" · {host}"
    if binding and cfg.can_fallback(binding):
        name += f"（备用 {binding.fallback_provider_id} / {binding.fallback_model_id}）"
    return digest([cfg.revision, provider.kind, provider.base_url, name]), name


async def offer(db, w, settings):
    ref = w.source.get("input_job")
    if w.source["kind"] == "life" or (ref or "").startswith("computer:"):
        item = await computer.offer(db, w)
        if item and item["id"] == computer.PERFORM and w.state != "tool":
            # The whole effect is known before the model acts. Changing the
            # wording of a goal cannot authorize another run in this edition.
            try:
                await _effect(db, w, item, w.source["input_grant"], [], [])
            except service.Conflict:
                return None
        return item
    if not ref or w.source["kind"] != "owner" or w.progress.get("external_blocked"):
        return None
    revision, opt = await service.policy(db, w.actor_id)
    scope = await external.scope(db, w)
    if not opt.enabled or scope is None:
        return None
    grant = await jobs.select_input(
        db, w.actor_id, w.subject_id, w.window_id, ref, opt.background_tools
    )
    if not grant or grant != w.source["input_grant"]:
        return None
    version = digest([grant, scope, revision])
    if ref.startswith("video:") and not w.source.get("job"):
        route = await video_route(db, settings)
        if route:
            return {
                "id": WATCH,
                "kind": "video",
                "approval": True,
                "version": digest([version, route[0]]),
                "purpose": "读取委托人选定的原私聊视频，args 为空对象。描述来自视频取样或已有记录。",
                "schema": {"type": "object", "properties": {}, "additionalProperties": False},
            }
    if ref == "notepad:paired":
        last = w.progress.get("latest")
        doc = await service.artifact(db, w, last)
        if not doc:
            return None
        try:
            text = NOTE.validate_python(doc.data["body"])
        except ValueError:
            return None
        if text != doc.data["body"]:
            return None
        return {
            "id": WRITE,
            "kind": "desktop",
            "approval": True,
            "version": version,
            "purpose": "把最新稿完整写入已选电脑的记事本，等实际回读。ref 是稿号。",
            "schema": {
                "type": "object",
                "properties": {"ref": {"type": "integer", "const": last}},
                "required": ["ref"],
                "additionalProperties": False,
            },
        }
    return None


async def _effect(db, w, item, grant, bodies, refs):
    key = digest([item["kind"], grant, bodies])
    prior = select(WorkAttempt.state, WorkAttempt.revision, WorkAttempt.package["refs"]).where(
        WorkAttempt.work_id == w.id,
        WorkAttempt.runner == "tool",
        WorkAttempt.package["effect"].astext == key,
    )
    rewrite = False
    for state, revision, old_refs in await db.execute(prior):
        ensure(
            state not in service.UNKNOWN | service.RUNNING,
            "相同作业仍在执行或结果不明，不能重复登记",
        )
        if state == "succeeded":
            # An earlier success must not satisfy a new draft. Only an owner who
            # sees the duplicate warning can authorize one more effect.
            ensure(
                item["kind"] in {"desktop", "computer"}
                and (revision != w.revision or old_refs != refs),
                "本次委托已经验收，修改要求后才能再次委托"
                if item["id"] == computer.PERFORM
                else "该版本已核验写入，不能重复登记",
            )
            rewrite = True
    return key, rewrite


async def prepare(db, w, a, item, drafts):
    grant = (
        await computer.select_field(db, w, a, item)
        if item["kind"] == "computer"
        else w.source["input_grant"]
    )
    key, rewrite = await _effect(db, w, item, grant, list(drafts.values()), a.package["refs"])
    if rewrite:
        a.package = {**a.package, "rewrite": True}
    a.id = new_id("wvideo") if item["kind"] == "video" else str(uuid4())
    a.package = {**a.package, "domain": item["kind"], "effect": key}


async def proposal(db, w, a, drafts, settings):
    if a.package["domain"] == "video":
        route = await video_route(db, settings)
        if not route:
            return None
        return dict(
            kind="video",
            name="读取视频",
            destination=route[1],
            args={"evidence_id": w.source["input_job"][6:]},
        )
    if a.package["domain"] == "computer":
        field = await jobs.selected_field(db, w, a)
        if not field or not field.ready:
            return None
        if field.check != "value":
            return await computer.proposal(db, a, field, settings)
        ref = a.package["args"]["ref"]
        return dict(
            kind="computer",
            name="替换选定编辑区",
            destination=field.label,
            rewrite=a.package.get("rewrite", False),
            args={"text": drafts[ref], "ref": ref, "revision": field.revision},
        )
    device = await db.get(DesktopDeviceRow, w.actor_id)
    if not device or jobs.pairing(device) != w.source["input_grant"]:
        return None
    return dict(
        kind="desktop",
        name="写入记事本",
        rewrite=a.package.get("rewrite", False),
        destination=device.name,
        args={"text": drafts[a.package["args"]["ref"]]},
    )


async def enqueue(db, w, a, drafts, now, settings):
    until = min(a.expires_at, w.deadline) if w.deadline else a.expires_at
    if a.package["domain"] == "computer":
        if not await computer.enqueue(db, w, a, drafts, settings, until):
            return False
    elif a.package["domain"] == "video":
        clip = await jobs.video(
            db, w.actor_id, w.subject_id, w.window_id, w.source["input_job"][6:]
        )
        if not clip or jobs.original(clip) != w.source["input_grant"]:
            return False
        if not await media.queue_work_video(db, call_id=a.id, clip=clip, now=now, until=until):
            return False
    else:
        device = await desktop.lock_device(db, w.actor_id)
        if not device or jobs.pairing(device) != w.source["input_grant"]:
            return False
        if not await desktop.queue_work_write(
            db, device, task_id=a.id, text=drafts[a.package["args"]["ref"]], now=now, until=until
        ):
            return False
    a.state = "waiting_job"
    w.wake_at = now + timedelta(seconds=2)
    w.spent += 1
    record(db, w, "job_queued", {"target": a.id})
    return True


async def valid_video(db, settings, job):
    return await valid_job(db, settings, job.call_id, utcnow(), video=job)


async def valid_job(db, settings, task_id, now, *, video=None):
    from ling.kernel.work.calls import available

    a = await db.get(WorkAttempt, task_id, populate_existing=True)
    if (
        not a
        or a.state != "waiting_job"
        or a.runner != "tool"
        or a.package.get("domain") != ("video" if video else "desktop")
    ):
        return False
    w = await db.get(WorkRow, a.work_id, populate_existing=True)
    if not w or await available(db, w, a, settings, now) is None:
        return False
    return video is None or (
        (video.actor_id, video.window_id, video.subject_id, video.mode)
        == (w.actor_id, w.window_id, w.subject_id, "video")
        and w.source["input_job"] == "video:" + video.evidence_id
    )


async def collect(db, w, a, now, *, permitted):
    from ling.kernel.work.calls import settle

    if a.package["domain"] == "computer":
        result = await jobs.field_result(db, w, a, cancel=not permitted)
        if result.state == "waiting_job":
            w.wake_at = now + timedelta(seconds=2)
            return False
        state = result.state
        if state == "succeeded" and not permitted:
            state = "discarded"
        receipt = {"verified": state == "succeeded"}
        if state == "succeeded":
            receipt.update(result.receipt())
        await settle(db, w, a, now, state, receipt)
        if state in {"unknown", "already_satisfied"} and w.state == "ready":
            w.state, w.wake_at = "review", None
        return True
    if a.package["domain"] == "video":
        job = await media.work_video(db, a.id, actor=w.actor_id, now=now, cancel=not permitted)
        state = await jobs.collect_video(db, w, job, permitted=permitted)
        if state is None:
            w.wake_at = now + timedelta(seconds=2)
            return False
        await settle(db, w, a, now, state, {"verified": state == "succeeded"})
        return True
    task = await desktop.work_task(db, w.actor_id, a.id, now, cancel=not permitted)
    if task and task.state in desktop.ACTIVE:
        w.wake_at = now + timedelta(seconds=2)
        return False
    state = "unknown"
    if task:
        if jobs.verified(task):
            state = "succeeded" if permitted else "discarded"
        elif task.state == "cancelled" and not task.started_at:
            state = "cancelled"
        elif task.state == "failed":
            state = "failed"
    await settle(db, w, a, now, state, {"verified": state == "succeeded"})
    return True
