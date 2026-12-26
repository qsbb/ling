"""Schedule one authorized Notepad attempt and record verified life activity."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.computer_use import Check, Mode, OutputFormat
from ling.contracts.desktop import DesktopActivityGrant, TaskReason, TaskState
from ling.infra.models import DesktopDeviceRow, DesktopTaskRow

HEARTBEAT_TTL = timedelta(seconds=10)
QUEUE_TTL = timedelta(seconds=15)
ACTIVE = ("queued", "running")


async def lock_device(session: AsyncSession, actor_id: str) -> DesktopDeviceRow | None:
    """Serialize task, grant, and companion changes on the paired device."""
    return await session.get(DesktopDeviceRow, actor_id, with_for_update=True)


def finish(task: DesktopTaskRow, state: TaskState, reason: TaskReason | None, now: datetime) -> None:
    task.state = state
    task.reason = reason
    task.finished_at = now
    task.lease_hash = None


async def active_task(
    session: AsyncSession, device: DesktopDeviceRow, now: datetime, *,
    on_terminal: Callable[[AsyncSession, DesktopTaskRow, datetime], Awaitable[None]] | None = None,
) -> DesktopTaskRow | None:
    task = await session.scalar(select(DesktopTaskRow).where(
        DesktopTaskRow.actor_id == device.actor_id, DesktopTaskRow.state.in_(ACTIVE),
    ))
    if task is None:
        return None
    expired_grant = task.authorized_until is not None and task.authorized_until <= now
    if task.expires_at > now and not expired_grant:
        return task
    if task.state == "queued":
        finish(task, "cancelled", "authorization_expired" if expired_grant else "queue_expired", now)
    else:
        finish(task, "interrupted", "authorization_expired" if expired_grant else "lease_expired", now)
        if not expired_grant:
            device.paused = True
    if on_terminal:
        await on_terminal(session, task, now)
    return None


def ready(device: DesktopDeviceRow, now: datetime) -> bool:
    return bool(device.ready and device.last_seen_at and now - device.last_seen_at < HEARTBEAT_TTL)


def store_grant(device: DesktopDeviceRow, grant: DesktopActivityGrant) -> None:
    device.activity_grant = grant.model_dump(mode="json")


def current_grant(device: DesktopDeviceRow, now: datetime) -> DesktopActivityGrant | None:
    if device.activity_grant is None:
        return None
    grant = DesktopActivityGrant.model_validate(device.activity_grant)
    if grant.decision in {"pending", "deciding", "available"} and grant.end_at <= now:
        grant.decision = "expired"
        store_grant(device, grant)
    return grant


async def revoke_grant(
    session: AsyncSession, device: DesktopDeviceRow, now: datetime, *,
    on_terminal: Callable[[AsyncSession, DesktopTaskRow, datetime], Awaitable[None]] | None = None,
) -> DesktopActivityGrant | None:
    grant = current_grant(device, now)
    if grant is None:
        return None
    task = await active_task(session, device, now, on_terminal=on_terminal)
    if task is not None and task.source == "life" and task.id == str(grant.task_id):
        state: TaskState = "interrupted" if task.state == "running" else "cancelled"
        finish(task, state, "authorization_revoked", now)
        if on_terminal:
            await on_terminal(session, task, now)
    if grant.decision in {"pending", "deciding", "available", "queued"}:
        grant.decision = "revoked"
        store_grant(device, grant)
    return grant


async def queue_granted_write(
    session: AsyncSession, device: DesktopDeviceRow, grant: DesktopActivityGrant, *,
    now: datetime, segment_id: str | None, segment_end: datetime,
) -> None:
    if await active_task(session, device, now) is not None or device.paused or not ready(device, now):
        grant.decision = "unavailable"
        store_grant(device, grant)
        return

    task_id = str(grant.request_id)
    if await session.get(DesktopTaskRow, (device.actor_id, task_id)) is not None:
        grant.decision = "revoked"
        store_grant(device, grant)
        return
    until = min(grant.end_at, segment_end)
    session.add(DesktopTaskRow(
        id=task_id, actor_id=device.actor_id, text=grant.text, state="queued", created_at=now,
        expires_at=min(until, now + QUEUE_TTL), source="life", source_segment_id=segment_id,
        authorized_until=until,
    ))
    grant.decision = "queued"
    grant.task_id = grant.request_id
    store_grant(device, grant)


async def queue_work_write(
    session: AsyncSession, device: DesktopDeviceRow, *, task_id: str, text: str,
    now: datetime, until: datetime,
) -> bool:
    """The caller holds the pairing lock. Never displace a manual or life task."""
    if (not device.token_hash or device.paused or not ready(device, now) or until <= now
            or await session.scalar(select(DesktopTaskRow.id).where(
                DesktopTaskRow.actor_id == device.actor_id, DesktopTaskRow.state.in_(ACTIVE)
            ).limit(1))):
        return False
    session.add(DesktopTaskRow(
        id=task_id, actor_id=device.actor_id, text=text, state="queued", created_at=now,
        expires_at=min(until, now + QUEUE_TTL), source="work", authorized_until=until,
    ))
    return True


async def work_task(
    session: AsyncSession, actor: str, task_id: str, now: datetime, *, cancel: bool = False,
    forget: bool = False,
) -> DesktopTaskRow | None:
    device = await lock_device(session, actor)
    task = await session.get(DesktopTaskRow, (actor, task_id), populate_existing=True)
    if not task or task.source != "work":
        return None
    if task.state in ACTIVE:
        if cancel or forget or not device or device.paused:
            finish(task, "cancelled" if task.state == "queued" else "interrupted",
                   "authorization_revoked", now)
        else:
            await active_task(session, device, now)
    if forget:
        task.text = ""
    return task

@dataclass(frozen=True, slots=True)
class WorkField:
    """An owner-selected target, never its contents or native handles."""

    id: str
    revision: int
    label: str
    stamp: str
    owner: str
    ready: bool
    seen: datetime | None
    mode: Mode
    check: Check
    output: OutputFormat | None
    base: int | None

    def requirements(self) -> dict:
        if self.check == "value":
            return {}
        return {
            "mode": self.mode, "check": self.check, "format": self.output,
            **({"base": self.base} if self.base is not None else {}),
        }

    def binding(self) -> dict:
        result = dict(id=self.id, revision=self.revision, stamp=self.stamp, owner=self.owner)
        if self.check != "value":
            result.update(check=self.check)
        return result


async def work_fields(
    db: AsyncSession, actor: str, subject: str | None, *, owner: str | None = None,
) -> dict[str, WorkField]:
    """A commission and the role's own writing use different grants."""
    from ling.domains.desktop import computer_use as cu
    from ling.infra.models import User, utcnow

    device = await db.get(DesktopDeviceRow, actor)
    if device is None:
        return {}
    purpose = "work" if subject is not None else "life"
    result = {}
    now = utcnow()
    for grant in await cu.grants(db, device):
        policy = grant.policy
        if (
            purpose not in policy["purposes"]
            or (subject is None and policy["mode"] != "field")
            or (owner is not None and grant.owner != owner)
        ):
            continue
        principal = await db.get(User, grant.owner)
        if (
            not principal or principal.disabled or principal.must_change_password
            or principal.role != "owner"
            or (subject is not None and principal.subject_id != subject)
        ):
            continue
        reason = cu.grant_problem(device, grant, now)
        # A temporary loss of focus or connection does not unwrite a verified result.
        if reason not in {"", "offline", "taken", "unavailable", "paused"}:
            continue
        stamp = cu.digest([
            actor, subject, principal.id, principal.updated_at.isoformat(), grant.id,
            grant.revision, grant.pairing_rev, grant.scope_ref, policy, purpose,
        ])
        check = cu.work_check(policy)
        project = policy["scope"].get("project") if check == "artifact" else None
        result[grant.id] = WorkField(
            grant.id, grant.revision, policy["scope"]["label"], stamp, principal.id,
            not reason, device.last_seen_at, policy["mode"], check,
            policy["scope"].get("artifact") if policy["mode"] == "operate" else None,
            project["base"] if project else None,
        )
    return result


@dataclass(frozen=True, slots=True)
class FieldResult:
    state: str
    operation: str | None = None
    at: datetime | None = None
    check: Check = "value"
    version: int | None = None
    local_version: int | None = None

    def receipt(self) -> dict:
        result: dict[str, str | int | None] = {"operation": self.operation}
        if self.check != "value":
            result["check"] = self.check
        if self.version is not None:
            result["version"] = self.version
        if self.local_version is not None:
            result["local_version"] = self.local_version
        return result


async def _reviewed(db, run) -> FieldResult:
    """The owner accepted a result. This evidence cannot establish authorship or delivery."""
    from ling.domains.desktop import computer_use as cu

    evidence = run.evidence
    acceptance = evidence.get("acceptance")
    if (
        run.check not in {"review", "artifact"} or run.reason != "reviewed"
        or not evidence.get("seen") or evidence.get("proof") != "accepted"
        or not acceptance or evidence.get("uncertain")
    ):
        return FieldResult("unknown")
    if run.seq:
        if not evidence.get("op_id"):
            return FieldResult("unknown")
        step = await db.get(cu.Step, evidence["op_id"], populate_existing=True)
        if (
            not step or step.run_id != run.id or step.seq != run.seq
            or step.seq != evidence.get("op_seq") or step.phase != "settled"
            or step.action != evidence.get("action") or step.dispatch != "returned"
            or step.effect in {"unknown", "partial"} or step.effect != evidence.get("op_effect")
        ):
            return FieldResult("unknown")
    version = local_version = None
    if run.check == "artifact":
        facts = evidence.get("artifact") or {}
        version = facts.get("version")
        if (
            not facts.get("baseline") or not facts.get("occupied")
            or facts.get("original") != "same" or facts.get("output") != "ready"
            or type(version) is not int or version < 1 or not facts.get("stamp")
            or facts["stamp"] != evidence.get("accepted_version")
        ):
            return FieldResult("unknown")
        grant = await db.get(cu.Grant, run.grant_id, populate_existing=True)
        if not grant or grant.revision != run.grant_revision:
            return FieldResult("unknown")
        if project := grant.policy["scope"].get("project"):
            saved = evidence.get("saved") or {}
            local_version = saved.get("number")
            if (
                saved.get("project_ref") != project["project_ref"]
                or saved.get("base") != project["base"]
                or type(local_version) is not int or local_version <= project["base"]
            ):
                return FieldResult("unknown")
    return FieldResult("succeeded", acceptance, run.updated_at, run.check, version, local_version)


async def work_field_result(
    db: AsyncSession, actor: str, run_id: str, binding: dict, grant_id: str, revision: int,
    *, cancel: bool = False, forget: bool = False,
) -> FieldResult:
    """Report a witnessed field write or the owner's acceptance of a local result."""
    from ling.domains.desktop import computer_use as cu

    device = await lock_device(db, actor) if cancel else None
    run = await db.get(cu.Run, run_id, populate_existing=True)
    if (
        not run or run.actor_id != actor or run.source != "work"
        or run.check != binding.get("check", "value")
        or run.binding != binding or (run.grant_id, run.grant_revision) != (grant_id, revision)
    ):
        return FieldResult("unknown")
    if device is not None:
        await cu.interrupt(db, device, run, "source_changed")
        if forget:
            run.sealed = ""
            run.decision = None
    if run.state != "ended":
        return FieldResult("unknown" if cancel else "waiting_job")
    evidence = run.evidence
    if run.outcome == "achieved" and run.check != "value":
        return await _reviewed(db, run)
    if run.outcome == "achieved" and evidence.get("op_id"):
        step = await db.get(cu.Step, evidence["op_id"], populate_existing=True)
        if (
            step and step.run_id == run.id and step.seq == run.seq == evidence.get("op_seq")
            and step.action == evidence.get("action") == "set_value"
            and step.phase == "settled" and step.dispatch == "returned"
            and step.effect == evidence.get("op_effect") == "verified"
            and evidence.get("proof") == "value_matches" and not evidence.get("uncertain")
        ):
            return FieldResult("succeeded", step.id, step.updated_at)
        return FieldResult("unknown")
    if run.outcome == "already_satisfied":
        return FieldResult("already_satisfied")
    if evidence.get("uncertain") or run.outcome == "unresolved":
        return FieldResult("unknown")
    if evidence.get("op_effect") not in {None, "not_called", "unchanged"}:
        return FieldResult("unknown")
    return FieldResult("failed" if evidence.get("op_effect") == "unchanged" else "cancelled")
