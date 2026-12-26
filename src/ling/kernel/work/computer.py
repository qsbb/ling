"""Keep exact field replacements separate from reviewed, multi-step tasks."""

from pydantic import TypeAdapter

from ling.contracts.computer_use import Goal, Text
from ling.contracts.errors import LingError
from ling.domains.agenda.observation_sources import autonomous_life_epoch
from ling.domains.desktop import computer_use as cu
from ling.domains.desktop import service as desktop
from ling.domains.work import jobs, service
from ling.infra.models import WorkAttempt, WorkRow, utcnow
from ling.infra.security import SecretBox
from ling.kernel.solitude import config
from ling.kernel.work import boundaries, external
from ling.ports.computer_use import ComputerRequest

WRITE = "computer.write"
PERFORM = "computer.perform"
TASK = TypeAdapter(Goal)
BODY = TypeAdapter(Text)
GOAL = "用本人确认的这一稿替换选定编辑区的内容，逐字回读。"


async def choices(db, w):
    if (
        w.progress.get("external_blocked")
        or "inspiration" in w.source
        or w.source.get("interval")
        or w.source.get("job")
    ):
        return {}, None
    if w.source.get("kind") == "life":
        if w.subject_id or w.window_id or not w.source.get("segment") or w.source.get("input_job"):
            return {}, None
        epoch = await autonomous_life_epoch(db, w.actor_id)
        if epoch is None:
            return {}, None
        return await desktop.work_fields(db, w.actor_id, None), epoch
    if w.source.get("kind") not in {"owner", "chat"} or not w.subject_id:
        return {}, None
    key = w.source.get("input_job", "")
    if not key.startswith("computer:") or not w.source.get("input_owner"):
        return {}, None
    fields = await desktop.work_fields(db, w.actor_id, w.subject_id, owner=w.source["input_owner"])
    field = fields.get(key[9:])
    if (
        not field
        or field.stamp != w.source.get("input_grant")
        or field.revision != w.source.get("input_revision")
    ):
        return {}, None
    return {field.id: field}, None


async def offer(db, w):
    last = w.progress.get("latest")
    rev, options = await service.policy(db, w.actor_id)
    if not options.enabled or "computer" not in options.background_tools:
        return None
    fields, epoch = await choices(db, w)
    if w.state != "tool":
        fields = {key: value for key, value in fields.items() if value.ready}
    if not fields or not (scope := await external.scope(db, w)):
        return None
    selected = next(iter(fields.values()))
    if selected.check != "value":
        if epoch is not None or len(fields) != 1:
            return None
        properties = {"goal": {"type": "string", "minLength": 1, "maxLength": 1024}}
        action = "只读查看" if selected.mode == "read" else "操作"
        target = f"核对原件和导出 {selected.output} 后" if selected.output else ""
        purpose = (
            f"{action}本人选定的电脑范围。goal 写一项完整目标，仅该段文字交给电脑模型。"
            f"本人批准后才能开始，{target}由本人验收本机结果。无需稿号，不会发送文件。"
        )
        tool = PERFORM
    else:
        doc = await service.artifact(db, w, last) if last else None
        if not doc:
            return None
        try:
            BODY.validate_python(doc.data["body"])
        except ValueError:
            return None
        properties = {"ref": {"type": "integer", "const": last}}
        purpose = (
            "用最新稿原样替换本人选定的编辑区并回读，ref 填最新稿号。等本人确认后执行，不发送。"
        )
        tool = WRITE
    if epoch is not None:
        properties["scope_ref"] = {
            "type": "string",
            "oneOf": [{"const": f.id, "title": f.label} for f in fields.values()],
        }
        purpose += "只可用角色自用范围，scope_ref 填选定编号。"
    return {
        "id": tool,
        "kind": "computer",
        "approval": True,
        "version": service.digest(
            [
                rev,
                scope,
                epoch,
                w.id,
                w.revision,
                w.objective,
                w.requirements,
                w.source,
                [f.stamp for f in fields.values()],
            ]
        ),
        "purpose": purpose,
        "schema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
    }


async def select_field(db, w, a, item):
    service.ensure(item == await offer(db, w), "电脑授权已变动")
    fields, _ = await choices(db, w)
    key = a.package["args"].get("scope_ref", w.source.get("input_job", "")[9:])
    field = fields.get(key)
    service.ensure(field and field.ready, "选定的电脑范围已不可用")
    if field.check != "value":
        try:
            task = TASK.validate_python(a.package["args"]["goal"])
        except ValueError as exc:
            raise service.Conflict("电脑目标为空或过长") from exc
        a.package = {**a.package, "args": {"goal": task}}
    a.package = {**a.package, "computer": field.binding()}
    return field.stamp


async def proposal(db, a, field, settings):
    grant = await db.get(cu.Grant, field.id)
    device = await db.get(cu.Device, settings.actor_id)
    cfg = await config(db, settings)

    if (
        not grant
        or not device
        or grant.revision != field.revision
        or cu.grant_problem(device, grant, utcnow(), cfg)
    ):
        return None
    action = cu.destination(cfg, cu.ACTION)
    vision = cu.destination(cfg, cu.VISION) if grant.policy["vision_model"] else None
    return dict(
        kind="computer",
        name="查看选定范围" if field.mode == "read" else "操作选定范围",
        destination=field.label,
        rewrite=a.package.get("rewrite", False),
        args={
            "goal": a.package["args"]["goal"],
            "revision": field.revision,
            **field.requirements(),
            "action_model": action.label,
            "vision_model": vision.label if vision else None,
            "confirm_input": grant.policy["confirm_input"],
        },
    )


def inputs(field, a, drafts):
    if field.check != "value":
        return {"goal": a.package["args"]["goal"], "value": None}
    return {"goal": GOAL, "value": drafts[a.package["args"]["ref"]]}


async def enqueue(db, w, a, drafts, settings, until):
    device = await desktop.lock_device(db, w.actor_id)
    if not device:
        return False
    # May have waited for a concurrent change of scope. Use the locked versions.
    await db.refresh(device)
    await db.get(cu.Grant, a.package["computer"]["id"], populate_existing=True)
    field = await jobs.selected_field(db, w, a)
    if not field or not field.ready:
        return False
    request = ComputerRequest(
        source="work",
        request_id=a.id,
        grant_id=field.id,
        grant_revision=field.revision,
        check=field.check,
        **inputs(field, a, drafts),
        binding=jobs.field_binding(w, a),
        until=until,
    )
    try:
        run = await cu.start(
            db,
            device,
            SecretBox(settings),
            await config(db, settings),
            request,
            boundaries.permit(settings, w),
        )
    except LingError:
        return False
    a.package = {**a.package, "run_id": run.id}
    return True


async def authorized(db, settings, run, now):
    """Read the current work without taking its lock while holding the device lock."""
    from ling.kernel.work.calls import available

    a = await db.get(WorkAttempt, run.binding.get("attempt_id"), populate_existing=True)
    if (
        not a
        or a.state != "waiting_job"
        or a.runner != "tool"
        or a.package.get("run_id") != run.id
        or a.package.get("domain") != "computer"
        or a.package.get("tool") != (WRITE if run.check == "value" else PERFORM)
        or a.work_id != run.binding.get("work_id")
    ):
        return False
    w = await db.get(WorkRow, a.work_id, populate_existing=True)
    if not w or w.actor_id != run.actor_id or jobs.field_binding(w, a) != run.binding:
        return False
    field = await jobs.selected_field(db, w, a)
    if not field or (field.id, field.revision) != (run.grant_id, run.grant_revision):
        return False
    drafts = await available(db, w, a, settings, now)
    if drafts is None or not run.sealed:
        return False
    material = cu.unseal(SecretBox(settings), run)
    return field.check == run.check and material == inputs(field, a, drafts)
