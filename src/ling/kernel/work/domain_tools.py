"""Issue an approved job to the owning service, then wait for that service's facts."""

from datetime import timedelta
from uuid import uuid4

from pydantic import TypeAdapter

from ling.contracts.desktop import NoteText
from ling.domains.desktop import service as desktop
from ling.domains.work import jobs, service
from ling.domains.work.service import digest, ensure, record
from ling.infra.models import DesktopDeviceRow, WorkAttempt, WorkRow
from ling.kernel.work import external

WRITE = "desktop.write"
NOTE = TypeAdapter(NoteText)


async def offer(db, w):
    ref = w.source.get("input_job")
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


async def prepare(db, w, a, item, drafts):
    key = digest([item["kind"], w.source["input_grant"], list(drafts.values())])
    for row in await service.attempts(db, w):
        if row.runner == "tool" and row.package.get("effect") == key:
            ensure(
                row.state not in service.UNKNOWN | {"succeeded", "waiting_job"},
                "相同作业已执行或结果不明，不能重复登记",
            )
    a.id = str(uuid4())
    a.package = {**a.package, "domain": item["kind"], "effect": key}


async def proposal(db, w, a, drafts):
    device = await db.get(DesktopDeviceRow, w.actor_id)
    if not device or jobs.pairing(device) != w.source["input_grant"]:
        return None
    return dict(
        kind="desktop",
        name="写入记事本",
        destination=device.name,
        args={"text": drafts[a.package["args"]["ref"]]},
    )


async def enqueue(db, w, a, drafts, now):
    device = await desktop.lock_device(db, w.actor_id)
    if not device or jobs.pairing(device) != w.source["input_grant"]:
        return False
    until = min(a.expires_at, w.deadline) if w.deadline else a.expires_at
    if not await desktop.queue_work_write(
        db, device, task_id=a.id, text=drafts[a.package["args"]["ref"]], now=now, until=until
    ):
        return False
    a.state = "waiting_job"
    w.wake_at = now + timedelta(seconds=2)
    w.spent += 1
    record(db, w, "job_queued", {"target": a.id})
    return True


async def valid_job(db, settings, task_id, now):
    from ling.kernel.work.calls import available

    a = await db.get(WorkAttempt, task_id, populate_existing=True)
    if (
        not a
        or a.state != "waiting_job"
        or a.runner != "tool"
        or a.package.get("domain") != "desktop"
    ):
        return False
    w = await db.get(WorkRow, a.work_id, populate_existing=True)
    return w is not None and await available(db, w, a, settings, now) is not None


async def collect(db, w, a, now, *, permitted):
    from ling.kernel.work.calls import settle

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
