"""An independent activity owns the intention. The computer owns exactly one attempt."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

from pydantic import TypeAdapter
from sqlalchemy import select

from ling.contracts import computer_use as c
from ling.contracts.errors import LingError
from ling.domains.activity.service import ActivityService, InvalidTransition
from ling.domains.activity_sources import source_current
from ling.domains.agenda.observation_sources import autonomous_life_epoch
from ling.domains.desktop import computer_use as cu
from ling.domains.desktop import execution as ex
from ling.domains.desktop.service import lock_device
from ling.domains.presence.body import rest
from ling.infra.models import ActivityRow, IntentRow
from ling.infra.security import SecretBox
from ling.kernel import activity_continuity, computer_readings, computer_use, solitude
from ling.ports.computer_use import ComputerRequest

ACTION = "computer_use"
GOAL = TypeAdapter(c.Goal)
MODE_LABELS = {"read": "只读", "operate": "操作窗口", "field": "替换选定编辑区"}


@dataclass(frozen=True)
class Option:
    grant: str
    revision: int
    epoch: int
    gate: str
    persona: str
    label: str
    mode: str
    description: str
    checks: tuple[str, ...]

    def menu(self) -> dict:
        return {
            "scope_ref": self.grant,
            "本机共享": self.label,
            "用途": self.description,
            "可以核对": list(self.checks),
        }


async def options(db, settings, cfg, now, *, only: str | None = None) -> dict[str, Option]:
    device = await db.get(cu.Device, settings.actor_id)
    if not device or not cu.online(device, now) or device.paused:
        return {}
    epoch = await autonomous_life_epoch(db, settings.actor_id)
    permit = computer_use.gate(settings, {})
    if epoch is None or permit is None:
        return {}
    result = {}
    for grant in await cu.grants(db, device):
        if only and grant.id != only:
            continue
        if "life" not in grant.policy["purposes"] or cu.grant_problem(device, grant, now, cfg):
            continue
        if not await computer_use.current_owner(db, grant):
            continue
        policy = grant.policy
        mode = policy["mode"]
        checks = ["explore", "review"]
        if mode == "operate" and policy["scope"]["verify_copy"]:
            checks.append("copy")
        if mode == "operate" and policy["scope"].get("artifact"):
            checks.append("artifact")
        label = MODE_LABELS[mode]
        if policy["vision_model"]:
            label += "，沿用选留内容时只看控件" if only else "，按需看图"
        if computer_readings.grant_limit(grant, cfg, now):
            label += "，explore 可为本活动限时选留一段控件原文和自己的想法"
        result[grant.id] = Option(
            grant.id,
            grant.revision,
            epoch,
            permit,
            cfg.persona_id,
            policy["scope"]["label"],
            mode,
            label,
            tuple(checks),
        )
    return result


def eligible(row: ActivityRow, intent: IntentRow) -> bool:
    """A window or a private reading cannot lend its model's free text to another recipient."""
    cp = row.checkpoint
    return bool(
        row.kind == "independent"
        and row.origin == "model_inference"
        and row.visibility == intent.visibility == "actor_private"
        and row.actor_id == intent.actor_id
        and row.intent_id == intent.id
        and not intent.window_id
        and not intent.subject_id
        and intent.kind == "act"
        and intent.state == "handed_off"
        and intent.handoff_ref == f"activity:{row.id}"
        and (
            intent.source_kind == "event"
            or (intent.source_kind == "self" and (intent.source_ref or "").startswith("segment:"))
        )
        and not any(
            str(ref).startswith(("work:", "message:", "msg:", "note:"))
            for ref in row.source_event_ids or ()
        )
        and cp.get("goal") == intent.goal
        and "inspiration" not in cp
        and not any(
            cp.get(k)
            for k in ("await_device", "device_readback", "desktop_task_id", "device_pending")
        )
        and (not cp.get("observation") or cp["observation"].get("tool") == ACTION)
    )


def source_key(box, row, intent):
    return box.computer_label(
        json.dumps(
            [
                row.id,
                row.intent_id,
                row.actor_id,
                row.source_event_ids,
                intent.goal,
                intent.source_kind,
                intent.source_ref,
                intent.explicit_deadline,
                intent.expires_at.isoformat()
                if intent.explicit_deadline and intent.expires_at
                else None,
            ],
            ensure_ascii=False,
        ).encode()
    )


def matches(row, run) -> bool:
    step = run.binding["source_step"]
    return (
        row.id == run.binding["activity_id"]
        and row.actor_id == run.actor_id
        and row.checkpoint.get("step") == step + 1
        and row.checkpoint.get("computer_pending") == {"run_id": run.id, "source_step": step}
    )


async def current(db, settings, row, run, cfg, now) -> bool:
    if (
        not row
        or run.actor_id != settings.actor_id
        or run.source != "life"
        or row.id != run.binding["activity_id"]
        or row.intent_id != run.binding["intent_id"]
        or cfg.persona_id != run.binding["persona"]
        or (run.expires_at and run.expires_at <= now)
        or await autonomous_life_epoch(db, row.actor_id) != run.binding["life_epoch"]
        or (
            run.binding.get("reading_id")
            and not await computer_readings.source(db, settings, run, cfg, now)
        )
    ):
        return False
    intent = await db.get(IntentRow, row.intent_id, populate_existing=True)
    return bool(
        intent
        and eligible(row, intent)
        and source_key(SecretBox(settings), row, intent) == run.binding["source_key"]
        and await source_current(db, row)
    )


async def problem(db, settings, run, cfg, now) -> str:
    row = await db.get(ActivityRow, run.binding["activity_id"], populate_existing=True)
    if (
        not row
        or not matches(row, run)
        or row.state not in {"running", "paused"}
        or not await current(db, settings, row, run, cfg, now)
    ):
        return "source_changed"
    body = await rest(db, run.actor_id, now)
    if row.state == "paused" or body.occupied or body.generation != run.binding["rest_generation"]:
        return "source_paused"
    return ""


async def begin(db, settings, row, decision, offered, now, generation, *, reading=None):
    """Called with the device and activity locked. Never acquire another step on redelivery."""
    service = ActivityService(db, actor_id=row.actor_id)
    cp = dict(row.checkpoint)
    source_step = cp["step"]
    chosen = decision.get("scope_ref")
    option = offered.get(chosen) if isinstance(chosen, str) else None
    check = decision.get("check", "explore" if option and option.mode == "read" else "review")
    if (
        not option
        or check not in option.checks
        or set(decision) - {"action", "scope_ref", "goal", "check"}
    ):
        raise ValueError("invalid option")
    goal = GOAL.validate_python(decision.get("goal"))
    device = await lock_device(db, row.actor_id)
    cfg = await solitude.config(db, settings)
    intent = await db.get(IntentRow, row.intent_id, populate_existing=True)
    allowed = await options(db, settings, cfg, now, only=reading.grant_id if reading else None)
    if (
        not device
        or not intent
        or not eligible(row, intent)
        or option != allowed.get(chosen)
        or cp.get("computer_pending")
        or row.state != "running"
    ):
        raise ValueError("changed permission")
    box = SecretBox(settings)
    binding = {
        "activity_id": row.id,
        "intent_id": row.intent_id,
        "source_step": source_step,
        "persona": option.persona,
        "life_epoch": option.epoch,
        "rest_generation": generation,
        "source_key": source_key(box, row, intent),
    }
    deadline = intent.expires_at if intent.explicit_deadline else None
    if reading:
        if reading.grant_id != option.grant or reading != await computer_readings.recall(
            db, settings, row, now
        ):
            raise ValueError("reading has changed")
        binding["reading_id"] = reading.run_id
        deadline = min(reading.expires, deadline) if deadline else reading.expires
    request = ComputerRequest(
        source="life",
        request_id=f"{row.id}:{source_step}",
        grant_id=option.grant,
        grant_revision=option.revision,
        goal=goal,
        check=check,
        binding=binding,
        until=deadline,
    )
    try:
        run = await cu.start(db, device, box, cfg, request, option.gate)
    except LingError as exc:
        raise ValueError("changed permission") from exc
    previous = cp.pop("observation", None)
    if previous:
        cp["previous_computer_run"] = previous["run_id"]
    cp.pop("not_before", None)
    cp.pop("resume_scheduled", None)
    cp.update(step=source_step + 1, computer_pending={"run_id": run.id, "source_step": source_step})
    await service.save_checkpoint(row.id, cp)
    await service.observe(
        row.id,
        receipt_ref=f"computer:{run.id}:queued",
        at=now,
        foreground=False,
        step="等待电脑",
        last_operation="已登记这一步的目标",
        waiting_environment=True,
    )


def observation(run):
    return {
        "tool": ACTION,
        "run_id": run.id,
        "source_step": run.binding["source_step"],
        "outcome": run.outcome,
        "summary": cu.describe(run),
        "check": run.check,
        "evidence_refs": [f"step:{run.id}:{run.evidence['op_seq']}"]
        if run.evidence.get("op_seq")
        else [],
    }


def complete(obs):
    return obs["outcome"] in {"achieved", "already_satisfied"} or (
        obs["outcome"] == "explored" and obs["check"] == "explore"
    )


async def readable(db, settings, device, run, now) -> bool:
    grant = await db.get(cu.Grant, run.grant_id, populate_existing=True)
    return bool(
        device
        and device.token_hash
        and grant
        and grant.actor_id == run.actor_id == device.actor_id
        and grant.revision == run.grant_revision
        and device.pairing_rev == grant.pairing_rev
        and "life" in grant.policy["purposes"]
        and not grant.revoked_at
        and (not grant.expires_at or grant.expires_at > now)
        and await computer_use.current_owner(db, grant)
    )


async def witnessed(db, settings, row, obs):
    from ling.infra.models import utcnow

    if not isinstance(obs.get("run_id"), str):
        return False
    run = await db.get(cu.Run, obs["run_id"], populate_existing=True)
    if not run or run.source != "life" or run.state != "ended" or run.actor_id != row.actor_id:
        return False
    if op := run.evidence.get("op_id"):
        step = await db.get(cu.Step, op, populate_existing=True)
        if (
            not step
            or step.run_id != run.id
            or step.phase != "settled"
            or step.seq != run.evidence.get("op_seq")
            or step.effect != run.evidence.get("op_effect")
        ):
            return False
    device = await db.get(cu.Device, row.actor_id, populate_existing=True)
    now = utcnow()
    return bool(
        row.checkpoint["step"] > run.binding["source_step"]
        and obs == observation(run)
        and await readable(db, settings, device, run, now)
        and await current(db, settings, row, run, await solitude.config(db, settings), now)
    )


async def move(db, row, *, now, due, cancel):
    """Keep the original step when changing the review time of an in-flight task."""
    cp = dict(row.checkpoint)
    service = ActivityService(db, actor_id=row.actor_id)
    device = await lock_device(db, row.actor_id)
    run = await db.get(cu.Run, cp["computer_pending"]["run_id"], populate_existing=True)
    if not device or not run or run.source != "life" or not matches(row, run):
        raise InvalidTransition("原电脑任务已变化")
    if cancel:
        await cu.interrupt(db, device, run, "source_cancelled")
        cp.pop("computer_pending")
        cp.update(outcome="cancelled", previous_computer_run=run.id)
        await service.transition(row.id, "cancelled", checkpoint=cp, now=now)
        return
    if not due or not due.tzinfo or (run.expires_at and max(now, due) >= run.expires_at):
        raise InvalidTransition("续做时间必须在原活动和授权的有效期内")
    if run.state not in {"paused", "ended", "stopping"}:
        await cu.interrupt(db, device, run, "source_paused", pause=True)
    cp.update(not_before=due.isoformat(), resume_scheduled=True)
    if row.state == "paused":
        row.checkpoint = cp
    else:
        await service.transition(row.id, "paused", checkpoint=cp, now=now)


async def progress(db, settings, device, run, now):
    """Outbox delivery and recovery share one path. Stale events only consult current facts."""
    row = await db.get(
        ActivityRow, run.binding["activity_id"], with_for_update=True, populate_existing=True
    )
    if not row or not matches(row, run) or row.state not in {"paused", "running"}:
        await cu.interrupt(db, device, run, "source_cancelled")
        return
    cp = dict(row.checkpoint)
    service = ActivityService(db, actor_id=row.actor_id)
    cfg = await solitude.config(db, settings)
    if not await current(db, settings, row, run, cfg, now) or not await readable(
        db, settings, device, run, now
    ):
        await cu.interrupt(db, device, run, "source_changed")
        cp.pop("computer_pending")
        cp.pop("resume_scheduled", None)
        cp.update(outcome="source_changed", previous_computer_run=run.id)
        if row.state == "running":
            await service.transition(row.id, "paused", checkpoint=cp, now=now)
        else:
            row.checkpoint = cp
        return
    body = await rest(db, run.actor_id, now)
    due = cp.get("not_before")
    waiting = body.occupied or (
        row.state == "paused"
        and (not cp.get("resume_scheduled") or (due and datetime.fromisoformat(due) > now))
    )
    if waiting:
        if run.state not in {"paused", "stopping", "ended"}:
            await cu.interrupt(db, device, run, "source_paused", pause=True)
        return
    if row.state == "paused":
        cp.pop("not_before", None)
        cp.pop("resume_scheduled", None)
        await service.transition(row.id, "running", checkpoint=cp, now=now)
    if body.generation != run.binding["rest_generation"] and not cu.terminal(run):
        if run.state != "paused":
            await cu.interrupt(db, device, run, "source_paused", pause=True)
        run.binding = {**run.binding, "rest_generation": body.generation}
    if run.state == "paused" and run.reason == "source_paused" and not cu.owns_input(device, run):
        # A local takeover, an owner pause and a lost connection always keep their own stop.
        if await computer_use.valid(db, settings, device, run):
            cu.transition(run, "queued")
        return
    if run.state != "ended":
        if run.state in {"queued", "running", "waiting"} and not await computer_use.valid(
            db, settings, device, run
        ):
            return
        if run.evidence or run.state in {"paused", "waiting", "stopping"}:
            labels = {
                "paused": "电脑已暂停",
                "waiting": "等待电脑或本人确认",
                "stopping": "正核实最后一步",
            }
            await service.observe(
                row.id,
                receipt_ref=f"computer:{run.id}:{run.revision}:{run.seq}",
                at=run.updated_at,
                foreground=False,
                step=labels.get(run.state, "正在使用电脑"),
                last_operation=cu.describe(run),
                waiting_environment=True,
            )
        return
    result = observation(run)
    cp.pop("computer_pending")
    cp["observation"] = result
    await service.save_checkpoint(row.id, cp)
    await service.observe(
        row.id,
        receipt_ref=f"computer:{run.id}:ended:{run.seq}",
        at=now,
        foreground=False,
        step="已收到电脑回执",
        last_operation=result["summary"],
        stopping_place=result["summary"],
        waiting_environment=False,
    )
    activity_continuity.enqueue(db, row, now)


async def deliver(db, settings, payload, now):
    device = await lock_device(db, settings.actor_id)
    run = await db.get(cu.Run, payload["run_id"])
    if (
        device
        and run
        and run.source == "life"
        and run.actor_id == settings.actor_id
        and (payload["seq"], payload["revision"]) == (run.seq, run.revision)
    ):
        await progress(db, settings, device, run, now)


async def reconcile(db, settings, now):
    """Time out abandoned links even when the control page and the WS peer are both gone."""
    device = await lock_device(db, settings.actor_id)
    if not device:
        return
    await ex.reconcile(db, device, now)
    await cu.forget_readings(db, device.actor_id, expired=now)
    await db.flush()
    pending = select(ActivityRow.checkpoint["computer_pending"]["run_id"].as_string()).where(
        ActivityRow.actor_id == device.actor_id, ActivityRow.state.in_(("running", "paused"))
    )
    runs = await db.scalars(
        select(cu.Run).where(
            cu.Run.actor_id == device.actor_id,
            cu.Run.source == "life",
            (cu.Run.state.not_in(("ended", "stopping")) | cu.Run.id.in_(pending)),
        )
    )
    for run in runs:
        await progress(db, settings, device, run, now)
