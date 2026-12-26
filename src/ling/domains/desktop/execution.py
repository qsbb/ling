"""Validate an observation, issue at most one live input and reconcile its evidence."""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import or_, select

from ling.contracts import computer_use as c
from ling.domains.desktop import computer_artifacts, computer_changes
from ling.domains.desktop import computer_use as cu
from ling.domains.desktop.service import HEARTBEAT_TTL
from ling.infra.models import DesktopTaskRow, utcnow
from ling.infra.security import new_id

PIXEL = {"click", "drag", "scroll"}


class Stale(ValueError):
    """A message no longer names the active operation."""


def require(condition: object) -> None:
    if not condition:
        raise Stale


def remaining(run: cu.Run, now: datetime) -> int:
    # No permit may outlive the current connection heartbeat or source.
    duration = min(HEARTBEAT_TTL, run.expires_at - now) if run.expires_at else HEARTBEAT_TTL
    return int(duration.total_seconds() * 1000)


def scope_actions(grant: cu.Grant) -> set[str]:
    policy = grant.policy
    if policy["mode"] == "read":
        return set()
    actions = set(policy["scope"]["actions"])
    if not policy["vision_model"]:
        actions -= PIXEL
    return actions


def target_of(obs: c.Observation, action: c.Action) -> c.Target | None:
    if isinstance(action, c.Click | c.Drag | c.Scroll):
        return None
    return next((t for t in obs.targets if t.target_ref == action.target_ref), None)


def validate_observation(watch: c.Watch, obs: c.Observation, grant: cu.Grant) -> None:
    require(
        (obs.epoch, obs.run_id, obs.run_revision, obs.watch_id, obs.scope_ref)
        == (watch.epoch, watch.run_id, watch.run_revision, watch.watch_id, watch.scope_ref)
    )
    require(not obs.frame or watch.pixels)
    require(not obs.output_ref or watch.check in {"copy", "artifact"})
    require(
        not obs.issue
        or not (obs.targets or obs.frame or obs.check_result or obs.artifact or obs.output_ref)
    )
    if watch.check == "artifact" and not obs.issue:
        require(
            watch.goal_rev
            and grant.policy["scope"].get("artifact")
            and obs.output_ref
            and obs.artifact
        )
        if obs.artifact:
            requires_region = (
                grant.policy["scope"].get("check_region")
                and obs.artifact.original == "same"
                and obs.artifact.output == "ready"
            )
            require(bool(obs.artifact.region) == bool(requires_region))
        if obs.artifact and obs.artifact.saved:
            project = grant.policy["scope"].get("project")
            require(
                project
                and watch.keep_version
                and watch.keep_version == obs.artifact.version_ref
                and obs.artifact.saved.project_ref == project["project_ref"]
                and obs.artifact.saved.base == project["base"]
            )
    else:
        require(not obs.artifact)
    require(
        not obs.check_result
        or (watch.check == "value" and obs.check_result == "value_matches")
        or (watch.check == "copy" and obs.check_result in {"copy_created", "copy_exists"})
    )
    allowed = scope_actions(grant)
    require(all(set(t.actions) <= allowed for t in obs.targets))
    if watch.mode == "field":
        require(len(obs.targets) <= 1 and not obs.frame)


def validate_action(obs: c.Observation, action: c.Action, allowed: set[str], check: str) -> None:
    require(action.kind in allowed and not obs.issue)
    if isinstance(action, c.Click | c.Scroll | c.Drag):
        points = action.points if isinstance(action, c.Drag) else [action.point]
        require(obs.frame and all(p.x < obs.frame.width and p.y < obs.frame.height for p in points))
    else:
        target = target_of(obs, action)
        require(target and action.kind in target.actions)
        if isinstance(action, c.Edit):
            require((check == "value") == (action.material == "selected"))
            require(check != "value" or action.kind == "set_value")


def field_stamp(box, run, target: c.Target) -> str:
    # Compare successive local versions without retaining a manuscript or its raw digest.
    return box.computer_label(f"field:{run.id}:{target.target_ref}:{target.state_ref}".encode())


def confirmation(obs: c.Observation, action: c.Action, dependency: str | None = None) -> dict:
    target = target_of(obs, action)
    # Stable identifiers belong to the selected local object. Never re-use an
    # observation ID or silently substitute another identically named field.
    result: dict = {
        "scene": None if target or dependency else obs.scene_ref,
        **({"dependency": dependency} if dependency else {}),
        "state": target.state_ref if target else None,
        "action": action.model_dump(exclude_none=True),
    }
    if not target and obs.frame and obs.frame.window:
        # Even a visually identical crop at a different location needs a new approval.
        result["projection"] = [obs.frame.width, obs.frame.height, obs.frame.window.model_dump()]
    return result


def pointer_preview(frame: c.Frame, action: c.Click | c.Scroll | c.Drag):
    points = action.points if isinstance(action, c.Drag) else [action.point]
    window = frame.window
    preview = None
    origin = f"图像 {frame.width} × {frame.height}"
    if window:
        points = [window.area.window_point(p, frame.width, frame.height) for p in points]
        preview = c.PointerPreview(width=window.width, height=window.height, points=points)
        origin = f"窗口 {window.width} × {window.height}"
    start = f"({points[0].x}, {points[0].y})"
    if isinstance(action, c.Click):
        detail = f"{'右键' if action.button == 'right' else '左键'} {start}"
    elif isinstance(action, c.Drag):
        detail = f"{start} → ({points[-1].x}, {points[-1].y})"
    else:
        detail = f"{start} {action.ticks:+d} 格"
    return preview, f"{detail} · {origin}"


async def input_busy(db, device, now) -> bool:
    link = device.computer_link or {}
    job = (device.qq_grant or {}).get("job") or {}
    if (
        device.computer_input
        or link.get("legacy_until", 0) > now.timestamp()
        or (job.get("state") in {"picked", "crossed"} and job["until"] > now.timestamp())
    ):
        return True
    return bool(
        await db.scalar(
            select(DesktopTaskRow.id)
            .where(
                DesktopTaskRow.actor_id == device.actor_id,
                DesktopTaskRow.state == "running",
            )
            .limit(1)
        )
    )


async def prepare(
    db,
    device,
    run,
    grant,
    obs: c.Observation,
    action: c.Action,
    box,
    *,
    dependency: str | None = None,
) -> c.Prepare | None:
    require(run.state == "running" and run.epoch == device.computer_epoch == obs.epoch)
    require(run.revision == obs.run_revision and run.id == obs.run_id)
    validate_action(obs, action, scope_actions(grant), run.check)
    target = target_of(obs, action)
    # A sharing ID is a permission boundary. The same field or output can be
    # reselected under a new permission without resolving a previous write.
    surface_key = cu.digest([device.pairing_rev, "window", obs.surface_ref or grant.scope_ref])
    output_key = cu.digest([device.pairing_rev, "copy", obs.output_ref]) if obs.output_ref else None
    target_key = (
        cu.digest([device.pairing_rev, "control", target.target_ref]) if target else surface_key
    )
    # A coordinate cannot be reliably matched to a specific UIA control. In that case
    # compare windows, while leaving two distinct known controls independent.
    same_surface = cu.Run.evidence["surface_key"].as_string() == surface_key
    matches = [
        cu.Step.target_key == target_key,
        same_surface & cu.Step.action.in_(PIXEL) if target else same_surface,
    ]
    if output_key:
        matches.append(cu.Run.evidence["output_key"].as_string() == output_key)
    conflict = await db.scalar(
        select(cu.Step.id)
        .join(cu.Run)
        .where(
            cu.Run.actor_id == device.actor_id,
            cu.Run.id != run.id,
            cu.Run.evidence["uncertain"].as_boolean().is_(True),
            cu.Step.seq == cu.Run.seq,
            cu.Step.effect.in_(("unknown", "partial")),
            or_(*matches),
        )
        .order_by(cu.Step.created_at.desc())
        .limit(1)
    )
    if conflict and run.evidence.get("acknowledged") != conflict:
        cu.decision(
            box,
            run,
            "uncertain",
            target=grant.policy["scope"]["label"],
            action=action.kind,
            pending={"conflict": conflict},
        )
        return None
    binding = confirmation(obs, action, dependency)
    changed = (
        grant.policy["mode"] == "field"
        and target is not None
        and run.evidence.get("field_stamp") != field_stamp(box, run, target)
    )
    shared_history = (
        isinstance(action, c.Key)
        and action.key in {"Ctrl+Z", "Ctrl+Y"}
        and (run.evidence.get("shared_history") or run.evidence.get("goal_start_seq"))
    )
    pending = run.decision
    if pending:
        approved = json.loads(box.decrypt(pending["pending"]))
        run.decision = None
        if not pending.get("approved") or binding != approved:
            cu.transition(run, "paused", "target_changed")
            return None
    elif changed or shared_history or grant.policy["confirm_input"]:
        # Only the grant owner can inspect a general commission, on its focused approval page.
        preview = run.source == "manual" or (run.source == "work" and run.check != "value")
        label = grant.policy["scope"]["label"]
        if target and preview and (target.name or target.role) != label:
            label += " · " + (target.name or target.role)
        text = action.text if isinstance(action, c.Edit) and preview else None
        if isinstance(action, c.Edit) and action.material and run.source == "manual":
            text = cu.unseal(box, run)["value"]
        detail = "编辑区内容已变化，继续会替换当前内容。请先在本机核对。" if changed else ""
        pointer = None
        if isinstance(action, c.Key):
            detail = action.key
            if shared_history:
                detail += " · 接手或更正后，撤销和重做可能影响其他人留下的修改。请在本机核对。"
        elif isinstance(action, c.Click | c.Scroll | c.Drag) and obs.frame:
            pointer, detail = pointer_preview(obs.frame, action)
        cu.decision(
            box,
            run,
            "input",
            target=label,
            action=action.kind,
            text=text,
            detail=detail,
            pointer=pointer,
            pending=binding,
        )
        if not target and obs.frame:
            run.decision = {**run.decision, "viewport": obs.frame.frame_id}
        return None
    if run.evidence.get("uncertain"):
        cu.decision(
            box, run, "uncertain", target=grant.policy["scope"]["label"], action=action.kind
        )
        return None
    now = utcnow()
    if await input_busy(db, device, now):
        cu.transition(run, "waiting", "input_busy")
        return None
    run.seq += 1
    run.evidence = {**run.evidence, "surface_key": surface_key, "output_key": output_key}
    run.updated_at = now
    step = cu.Step(
        id=new_id("op"),
        run_id=run.id,
        seq=run.seq,
        revision=run.revision,
        epoch=run.epoch,
        obs_id=obs.obs_id,
        action=action.kind,
        target_key=target_key,
        phase="prepared",
        created_at=now,
        updated_at=now,
    )
    db.add(step)
    return c.Prepare(
        type="prepare",
        epoch=step.epoch,
        run_id=run.id,
        run_revision=step.revision,
        op_id=step.id,
        seq=step.seq,
        watch_id=obs.watch_id,
        obs_id=obs.obs_id,
        action=action,
    )


def identity(step: cu.Step, msg: c.Operation) -> bool:
    return (msg.op_id, msg.run_id, msg.run_revision, msg.seq, msg.epoch) == (
        step.id,
        step.run_id,
        step.revision,
        step.seq,
        step.epoch,
    )


async def issue(db, device, run, ready: c.Ready) -> c.Permit | None:
    step = await db.get(cu.Step, ready.op_id)
    require(step and identity(step, ready) and step.phase == "prepared")
    require(
        run.id == ready.run_id and run.state == "running" and run.revision == ready.run_revision
    )
    require(run.epoch == device.computer_epoch == ready.epoch and run.seq == step.seq)
    now = utcnow()
    problem = ready.problem
    busy = await input_busy(db, device, now)
    if problem or busy:
        cu.settle_step(step, "not_called", "not_called", now)
        if problem == "stale":
            cu.transition(run, "queued", "target_changed")
        elif busy or problem == "busy":
            cu.transition(run, "waiting", "input_busy")
        else:
            cu.transition(run, "paused", problem)
        return None
    now = utcnow()
    ms = remaining(run, now)
    require(ms > 0)
    step.phase, step.updated_at = "issued", now
    device.computer_input = {
        "run_id": run.id,
        "op_id": step.id,
        "epoch": step.epoch,
        "pair": device.pairing_rev,
        "until": now.timestamp() + ms / 1000,
    }
    run.updated_at = now
    return c.Permit(
        type="permit",
        run_id=run.id,
        run_revision=run.revision,
        epoch=run.epoch,
        seq=step.seq,
        op_id=step.id,
        ready_id=ready.ready_id,
        remaining_ms=ms,
    )


def record(db, device, run, step, msg: c.Receipt | None) -> None:
    """Incorporate facts about exactly one issued operation, even after pause/stop."""
    require(step and step.phase == "issued" and step.run_id == run.id)
    require((device.computer_input or {}).get("op_id") == step.id)
    if msg:
        require(identity(step, msg))
        require(msg.proof != "copy_created" or run.check == "copy")
        require(msg.proof != "value_matches" or step.action == "set_value")
    now = utcnow()
    dispatch = msg.dispatch if msg else "unknown"
    effect = msg.effect if msg else "unknown"
    cu.settle_step(step, dispatch, effect, now)
    device.computer_input = None
    run.updated_at = now
    if computer_changes.record_previous(run, step):
        if run.state == "stopping":
            cu.end(db, run, run.reason)
        return
    proof = msg.proof if msg else ""
    run.evidence = {
        **run.evidence,
        "op_id": step.id,
        "op_seq": step.seq,
        "op_effect": effect,
        "uncertain": effect in {"unknown", "partial"},
        "proof": proof or effect,
        "action": step.action,
    }
    if effect == "verified" and proof == "value_matches":
        # A verified write by this run establishes a new baseline on its next read.
        run.evidence.pop("field_stamp", None)
    if run.state == "stopping":
        cu.end(db, run, run.reason)
    elif (
        run.source == "work"
        and run.check == "value"
        and (
            (run.state == "running" and run.revision == step.revision and run.epoch == step.epoch)
            or (run.state == "paused" and run.reason == "connection_lost")
        )
    ):
        # One approved replacement. A recovered journal entry can prove that operation,
        # but neither an ambiguous result nor an unchanged field authorizes another.
        if dispatch == "returned" and effect == "verified" and proof == "value_matches":
            cu.end(db, run, "verified", "achieved")
        else:
            cu.end(db, run, "not_called" if dispatch == "not_called" else "missing_evidence")
    elif run.state == "running" and run.revision == step.revision and run.epoch == step.epoch:
        if effect == "verified" and (run.check, proof) in {
            ("copy", "copy_created"),
            ("value", "value_matches"),
        }:
            cu.end(db, run, "verified", "achieved")
        elif dispatch == "not_called":
            cu.transition(run, "paused", "not_called")
        else:
            cu.emit(db, run)
    # Paused and obsolete sources receive no new commands or automatic completion.


async def observe(db, device, run, grant, box, obs: c.Observation) -> bool:
    """Returns True only if a model choice is still necessary."""
    if obs.issue:
        cu.transition(run, "paused", obs.issue)
        return False
    if run.check == "artifact" and not computer_artifacts.observe(
        db, box, run, grant, obs, device.pairing_rev
    ):
        return False
    if (
        not obs.targets
        and not obs.frame
        and not obs.check_result
        and not grant.policy["vision_model"]
    ):
        cu.transition(run, "paused", "no_controls")
        return False
    newly_observed = not run.evidence.get("seen")
    run.evidence = {"proof": "observed", **run.evidence, "seen": True}
    if grant.policy["mode"] == "field" and obs.targets and "field_stamp" not in run.evidence:
        run.evidence["field_stamp"] = field_stamp(box, run, obs.targets[0])
    if (
        obs.check_result == "copy_created"
        and run.evidence.get("goal_start_seq", 0) == run.seq
        and run.evidence.get("goal_rev")
    ):
        cu.decision(
            box,
            run,
            "review",
            target=grant.policy["scope"]["label"],
            detail="改目标前后已有副本。请在本机确认它符合现在的要求。",
        )
        return False
    if obs.check_result in {"value_matches", "copy_created"}:
        # The current goal is satisfied. This observation cannot retroactively prove
        # what a timed-out operation achieved, especially after a human took over.
        run.evidence = {**run.evidence, "proof": obs.check_result, "uncertain": False}
        cu.end(db, run, "verified", "already_satisfied")
        return False
    if obs.check_result == "copy_exists":
        cu.transition(run, "paused", "copy_exists")
        return False
    if run.evidence.get("uncertain"):
        cu.decision(
            box,
            run,
            "uncertain",
            target=grant.policy["scope"]["label"],
            action=run.evidence.get("action", ""),
        )
        return False
    if newly_observed:
        cu.emit(db, run)
    return True


def finish_choice(db, box, run, grant, choice: c.Read) -> None:
    if choice.kind == "yield":
        cu.end(db, run, "yielded")
    elif choice.kind == "ask" and choice.question and run.source == "manual":
        cu.decision(
            box, run, "question", target=grant.policy["scope"]["label"], detail=choice.question
        )
    elif choice.kind == "ask":
        cu.transition(run, "paused", "needs_help")
    elif choice.kind == "finish":
        if run.check == "explore" and run.evidence.get("seen"):
            cu.end(db, run, "finished", "explored")
        elif run.check == "review" and not cu.wants_sources(run):
            cu.decision(box, run, "review", target=grant.policy["scope"]["label"])
        else:
            cu.transition(run, "paused", "missing_evidence")


async def disconnected(db, device, reason: str = "connection_lost") -> None:
    if not device.computer_link:
        return
    device.computer_link = {**device.computer_link, "connected": False, "ready": False}
    for run in await db.scalars(
        select(cu.Run).where(
            cu.Run.actor_id == device.actor_id,
            cu.Run.state.in_(("running", "waiting", "queued")),
        )
    ):
        await cu.interrupt(db, device, run, reason, pause=True)


async def open_link(db, device, hello: c.Hello) -> c.Welcome:
    old = device.computer_link or {}
    if old.get("connected"):
        await disconnected(db, device)
    device.computer_epoch += 1
    device.computer_link = {
        "scope": hello.scope.model_dump(mode="json", exclude_none=True),
        "version": hello.version,
        "max_bytes": hello.max_image_bytes,
        "ready": False,
        "taken": False,
        "connected": True,
        "seen": utcnow().timestamp(),
        "legacy_until": old.get("legacy_until", 0),
    }
    return c.Welcome(
        type="welcome",
        version=hello.version,
        epoch=device.computer_epoch,
        pairing_rev=device.pairing_rev,
    )


def mark_legacy(device, supports_arbiter: bool, until: float) -> None:
    """An older writer may still be inside an uninterruptible native call."""
    if not supports_arbiter:
        link = device.computer_link or {}
        device.computer_link = {**link, "legacy_until": max(until, link.get("legacy_until", 0))}


async def pulse(db, device, msg: c.Pulse) -> c.Query | None:
    now = utcnow()
    link = device.computer_link or {}
    device.computer_link = {**link, "ready": msg.ready, "taken": msg.taken, "seen": now.timestamp()}
    if msg.taken or not msg.ready:
        for active in await db.scalars(
            select(cu.Run).where(
                cu.Run.actor_id == device.actor_id,
                cu.Run.state.in_(("running", "queued", "waiting")),
            )
        ):
            await cu.interrupt(
                db, device, active, "taken" if msg.taken else "unavailable", pause=True
            )
    lock = device.computer_input
    if not lock or not msg.idle or msg.epoch == lock["epoch"]:
        return None
    # A new process must see the local input mutex released. Wait out any
    # outstanding permit as well, even when a reconnect was immediate.
    if now.timestamp() < lock["until"]:
        return None
    step = await db.get(cu.Step, lock["op_id"])
    require(step and step.phase == "issued" and step.run_id == lock["run_id"])
    if lock["pair"] != device.pairing_rev:
        run = await db.get(cu.Run, step.run_id)
        record(db, device, run, step, None)
        return None
    return c.Query(
        type="status",
        epoch=msg.epoch,
        original_epoch=step.epoch,
        run_id=step.run_id,
        run_revision=step.revision,
        seq=step.seq,
        op_id=step.id,
    )


async def report(db, device, msg: c.Report) -> None:
    lock = device.computer_input
    require(
        lock
        and lock["op_id"] == msg.op_id
        and lock["pair"] == device.pairing_rev
        and lock["epoch"] == msg.original_epoch != msg.epoch
        and utcnow().timestamp() >= lock["until"]
    )
    step = await db.get(cu.Step, msg.op_id)
    require(step and identity(step, msg.model_copy(update={"epoch": msg.original_epoch})))
    run = await db.get(cu.Run, msg.run_id)
    record(db, device, run, step, msg.receipt)


async def reconcile(db, device, now) -> None:
    if not device:
        return
    if (device.computer_link or {}).get("connected") and not cu.online(device, now):
        await disconnected(db, device)
    for run in await db.scalars(
        select(cu.Run).where(
            cu.Run.actor_id == device.actor_id,
            cu.Run.state.not_in(("ended", "stopping")),
            cu.Run.expires_at <= now,
        )
    ):
        await cu.interrupt(db, device, run, "expired")
        run.sealed = ""
