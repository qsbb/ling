"""Owner-facing commands and the outbound Windows companion protocol."""

from __future__ import annotations

import hmac
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import UUID4
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ling.api.deps import DbSession, SettingsDep
from ling.api.errors import LingError, not_found, unauthorized
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.contracts.desktop import (
    AuthorizeDesktopActivity,
    CreateDesktopTask,
    DesktopActivityGrant,
    DesktopActivityStatus,
    DesktopAssignment,
    DesktopControl,
    DesktopDevice,
    DesktopHeartbeat,
    DesktopPairing,
    DesktopPoll,
    DesktopReport,
    DesktopReportResult,
    DesktopStatus,
    DesktopTask,
    PairDesktop,
    TaskState,
    normalize_note,
)
from ling.contracts.v1 import ErrorCode
from ling.domains.activity.service import ActivityService
from ling.domains.activity_promises import on_completion
from ling.domains.desktop import computer_use, execution
from ling.domains.desktop import service as tasks
from ling.domains.desktop.service import QUEUE_TTL
from ling.domains.memory.self_timeline import SelfTimelineService
from ling.infra.models import ActivityRow, DesktopDeviceRow, DesktopTaskRow, utcnow
from ling.infra.security import hash_token, new_token
from ling.kernel.activity_continuity import may_claim_desktop
from ling.kernel.work.domain_tools import valid_job

router = APIRouter(prefix="/desktop", tags=["desktop"])
LEASE_SECONDS = 20
NEXT_STEP = {None: "opened", "opened": "written", "written": "verified"}
INTERRUPTIONS = {"desktop_unavailable", "window_changed", "connection_lost", "lease_expired"}


def _view(task: DesktopTaskRow) -> DesktopTask:
    return DesktopTask.model_validate(task, from_attributes=True)


async def _record_activity_step(session: DbSession, task: DesktopTaskRow, now) -> None:
    """Use the ordered companion receipt; an assignment alone has not opened an editor."""
    if task.source != "life":
        return
    svc = ActivityService(session, actor_id=task.actor_id)
    row = None
    if task.activity_id:
        row = await session.get(ActivityRow, task.activity_id)
    elif task.intent_id:
        row = await session.scalar(select(ActivityRow).where(
            ActivityRow.actor_id == task.actor_id, ActivityRow.intent_id == task.intent_id,
        ))
    if row is None and task.step == "opened" and task.state == "running" and not task.intent_id:
        sources = [f"desktop_task:{task.id}"]
        if task.source_segment_id:
            sources.append(f"schedule_segment:{task.source_segment_id}")
        item = await svc.propose(kind="writing", origin="tool_receipt", visibility="actor_private",
                                 source_event_ids=sources)
        await svc.transition(item.activity_id, "running", checkpoint={"desktop_task_id": task.id}, now=now)
        row = await session.get(ActivityRow, item.activity_id)
    if row is None or row.actor_id != task.actor_id or row.state != "running":
        return
    task.activity_id = row.id
    if task.state in {"failed", "interrupted", "cancelled"}:
        await svc.transition(row.id, "cancelled" if task.state == "cancelled" else "failed",
                             checkpoint={**row.checkpoint, "outcome": task.reason or task.state}, now=now)
        return
    facts = {
        "opened": ("等待写入", "已打开记事本", None, "当前编辑器"),
        "written": ("等待回读", "已写入授权文本", None, "核对编辑器内容"),
        "verified": ("回读完成", "已核对编辑器内容", "已核对", "已核对的笔记"),
    }
    if task.step in facts:
        step, actual, safe, resume = facts[task.step]
        await svc.observe(row.id, receipt_ref=f"desktop_task:{task.id}:{task.step}", at=now,
                          foreground=task.step == "opened", focus="Windows 记事本", step=step,
                          last_operation=actual, stopping_place=safe, waiting_environment=task.step != "verified",
                          resume_point=resume)
    if task.state == "succeeded" and task.step == "verified":
        cp = {**row.checkpoint, **({"outcome": "verified"} if task.intent_id else {})}
        await svc.transition(row.id, "completed", completion_evidence="Windows 记事本回读与任务文本一致",
                             evidence_kind="observed", checkpoint=cp, now=now, on_intent_completed=on_completion)
        if not task.intent_id:
            await SelfTimelineService(session, actor_id=task.actor_id).record_completed_activity(row.id)


async def _status(
    session: DbSession, actor_id: str, device: DesktopDeviceRow | None, now: datetime, *, device_only: bool = False,
) -> DesktopStatus:
    paired = None
    if device is not None and device.name and device.token_hash:
        paired = DesktopDevice(name=device.name, state="offline", last_seen_at=device.last_seen_at,
                               notepad_ready=tasks.ready(device, now))
        if device.last_seen_at and now - device.last_seen_at < tasks.HEARTBEAT_TTL:
            paired.state = "ready" if device.ready else "unavailable"
        if computer_use.online(device, now):
            link = device.computer_link or {}
            seen = datetime.fromtimestamp(link["seen"], tz=now.tzinfo)
            if not paired.last_seen_at or seen > paired.last_seen_at:
                paired.last_seen_at = seen
            if link.get("ready"):
                paired.state = "ready"
            elif paired.state == "offline":
                paired.state = "unavailable"
    if device_only:
        await session.commit()
        return DesktopStatus(device=paired, paused=device.paused if device and paired else True, tasks=[])
    rows = await session.scalars(select(DesktopTaskRow).where(
        DesktopTaskRow.actor_id == actor_id,
    ).order_by(DesktopTaskRow.created_at.desc(), DesktopTaskRow.id).limit(20))
    result = DesktopStatus(
        device=paired, paused=(device.paused if paired and device else True),
        tasks=[_view(row) for row in rows],
    )
    await session.commit()
    return result


def _conflict(message: str, detail: str) -> LingError:
    return LingError(ErrorCode.conflict, message, status_code=409, detail=detail)


def _require_pairing(device: DesktopDeviceRow | None) -> DesktopDeviceRow:
    if device is None or not device.token_hash:
        raise _conflict("请先配对 Windows 电脑", "not_paired")
    return device


async def _companion(request: Request, session: DbSession, actor_id: str) -> DesktopDeviceRow:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or len(token) != 43:
        raise unauthorized("Windows 伴生端配对凭据无效")
    device = await tasks.lock_device(session, actor_id)
    if device is None or not device.token_hash or not hmac.compare_digest(
        device.token_hash, hash_token(token),
    ):
        raise unauthorized("Windows 伴生端配对凭据无效")
    return device


@router.get("")
async def desktop_status(_auth: OwnerAuth, session: DbSession, settings: SettingsDep, device_only: bool = False) -> DesktopStatus:
    device = await tasks.lock_device(session, settings.actor_id)
    now = utcnow()
    if device is not None:
        await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
    return await _status(session, settings.actor_id, device, now, device_only=device_only)


@router.put("/pair")
async def pair_desktop(
    body: PairDesktop, response: Response, _auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> DesktopPairing:
    # Resolve even concurrent first-time pairing on the same row.
    await session.execute(insert(DesktopDeviceRow).values(
        actor_id=settings.actor_id,
    ).on_conflict_do_nothing(index_elements=["actor_id"]))
    device = await tasks.lock_device(session, settings.actor_id)
    assert device is not None
    now = utcnow()
    task = await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
    if task is not None:
        tasks.finish(task, "interrupted", "pairing_changed", now)
        await _record_activity_step(session, task, now)
    await computer_use.invalidate(session, device, "pairing_changed")
    token = new_token()
    device.qq_grant = None
    device.name, device.token_hash = body.name, hash_token(token)
    device.paused, device.ready, device.last_seen_at = True, False, None
    device.activity_grant = None
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return DesktopPairing(token=token)


@router.delete("/pair", status_code=204)
async def unpair_desktop(
    _auth: OwnerWriteAction, session: DbSession, settings: SettingsDep,
) -> Response:
    device = await tasks.lock_device(session, settings.actor_id)
    if device is not None:
        now = utcnow()
        task = await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
        if task is not None:
            tasks.finish(task, "interrupted", "pairing_changed", now)
            await _record_activity_step(session, task, now)
        await computer_use.invalidate(session, device, "pairing_changed")
        device.qq_grant = None
        device.name, device.token_hash = None, None
        device.paused, device.ready, device.last_seen_at = True, False, None
        device.activity_grant = None
        await session.commit()
    return Response(status_code=204)


@router.put("/control")
async def desktop_control(
    body: DesktopControl, _auth: OwnerWrite, session: DbSession, settings: SettingsDep, device_only: bool = False,
) -> DesktopStatus:
    device = _require_pairing(await tasks.lock_device(session, settings.actor_id))
    now = utcnow()
    task = await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
    computer_ready = computer_use.online(device, now) and (device.computer_link or {}).get("ready")
    if not body.paused and not tasks.ready(device, now) and not computer_ready:
        raise _conflict("请先连接伴生端并解锁 Windows 桌面", "desktop_not_ready")
    device.paused = body.paused
    if body.paused:
        await computer_use.invalidate(session, device, "owner_paused")
    if body.paused and task is not None:
        state: TaskState = "interrupted" if task.state == "running" else "cancelled"
        tasks.finish(task, state, "owner_paused", now)
        await _record_activity_step(session, task, now)
    return await _status(session, settings.actor_id, device, now, device_only=device_only)


@router.get("/autonomy")
async def desktop_activity_status(
    _auth: OwnerAuth, session: DbSession, settings: SettingsDep,
) -> DesktopActivityStatus:
    device = await tasks.lock_device(session, settings.actor_id)
    grant = tasks.current_grant(device, utcnow()) if device is not None else None
    await session.commit()
    return DesktopActivityStatus(grant=grant)


@router.put("/autonomy")
async def authorize_desktop_activity(
    body: AuthorizeDesktopActivity, _auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> DesktopActivityStatus:
    device = _require_pairing(await tasks.lock_device(session, settings.actor_id))
    now = utcnow()
    existing = tasks.current_grant(device, now)
    requested = body.model_dump()
    if existing is not None and existing.request_id == body.request_id:
        if existing.model_dump(include=set(requested)) != requested:
            raise _conflict("这个授权编号已被使用", "request_id_conflict")
        await session.commit()
        return DesktopActivityStatus(grant=existing)
    if body.end_at <= now:
        raise _conflict("授权时间已过", "authorization_expired")
    if await session.get(DesktopTaskRow, (settings.actor_id, str(body.request_id))) is not None:
        raise _conflict("这个授权编号已被使用", "request_id_conflict")
    await tasks.revoke_grant(session, device, now, on_terminal=_record_activity_step)
    grant = DesktopActivityGrant(**requested)
    tasks.store_grant(device, grant)
    await session.commit()
    return DesktopActivityStatus(grant=grant)


@router.delete("/autonomy")
async def revoke_desktop_activity(
    _auth: OwnerWriteAction, session: DbSession, settings: SettingsDep,
) -> DesktopActivityStatus:
    device = await tasks.lock_device(session, settings.actor_id)
    grant = await tasks.revoke_grant(session, device, utcnow(), on_terminal=_record_activity_step) if device is not None else None
    await session.commit()
    return DesktopActivityStatus(grant=grant)


@router.post("/tasks", status_code=201)
async def create_desktop_task(
    body: CreateDesktopTask, _auth: OwnerWrite, session: DbSession, settings: SettingsDep,
) -> DesktopTask:
    device = _require_pairing(await tasks.lock_device(session, settings.actor_id))
    now = utcnow()
    active = await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
    task_id = str(body.request_id)
    task = await session.get(DesktopTaskRow, (settings.actor_id, task_id))
    if task is None:
        if device.paused:
            raise _conflict("桌面任务已暂停", "paused")
        if not tasks.ready(device, now):
            raise _conflict("请先连接伴生端并解锁 Windows 桌面", "desktop_not_ready")
        if active:
            raise _conflict("已有一条桌面任务正在等待或执行", "task_in_progress")
        task = DesktopTaskRow(
            actor_id=settings.actor_id, id=task_id, text=body.text,
            state="queued", created_at=now, expires_at=now + QUEUE_TTL,
        )
        session.add(task)
    elif task.text != body.text:
        raise _conflict("这个提交编号已用于另一段文本", "request_id_conflict")
    await session.commit()
    return _view(task)


@router.post("/tasks/{task_id}/cancel")
async def cancel_desktop_task(
    task_id: UUID4, _auth: OwnerWriteAction, session: DbSession, settings: SettingsDep,
) -> DesktopTask:
    device = await tasks.lock_device(session, settings.actor_id)
    task = await session.get(DesktopTaskRow, (settings.actor_id, str(task_id)))
    if device is None or task is None:
        raise not_found("桌面任务不存在")
    now = utcnow()
    await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
    if task.state in tasks.ACTIVE:
        tasks.finish(task, "cancelled", "owner_cancelled", now)
        await _record_activity_step(session, task, now)
    await session.commit()
    return _view(task)


@router.post("/companion/poll")
async def poll_desktop(
    body: DesktopHeartbeat, request: Request, response: Response,
    session: DbSession, settings: SettingsDep,
) -> DesktopPoll:
    device = await _companion(request, session, settings.actor_id)
    now = utcnow()
    task = await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
    device.ready, device.last_seen_at = body.ready, now
    from connectors.desktop.qq_actions import busy as qq_input_busy

    assignment = None
    if task is not None and task.source == "work" and not await valid_job(session, settings, task.id, now):
        tasks.finish(task, "cancelled" if task.state == "queued" else "interrupted", "authorization_revoked", now)
    elif task is not None and not body.ready:
        tasks.finish(task, "interrupted", "desktop_unavailable", now)
        await _record_activity_step(session, task, now)
        device.paused = True
    elif (task is not None and task.state == "queued" and not device.paused
          and not device.computer_input and not qq_input_busy(device)
          and await may_claim_desktop(session, task, now)):
        token = new_token()
        task.state = "running"
        task.started_at = now
        task.expires_at = now + timedelta(seconds=LEASE_SECONDS)
        if task.authorized_until is not None:
            task.expires_at = min(task.expires_at, task.authorized_until)
        task.lease_hash = hash_token(token)
        execution.mark_legacy(device, request.headers.get("x-ling-input") == "desktop.v1",
                              task.expires_at.timestamp())
        assignment = DesktopAssignment(
            id=UUID(task.id), text=task.text, lease_token=token,
            lease_seconds=max(1, int((task.expires_at - now).total_seconds())),
        )
    # Commit the claim before a companion is permitted to open a window.
    await session.commit()
    response.headers["Cache-Control"] = "no-store"
    return DesktopPoll(task=assignment)


@router.post("/companion/tasks/{task_id}/report")
async def report_desktop(
    task_id: UUID4, body: DesktopReport, request: Request, session: DbSession, settings: SettingsDep,
) -> DesktopReportResult:
    device = await _companion(request, session, settings.actor_id)
    now = utcnow()
    task = await tasks.active_task(session, device, now, on_terminal=_record_activity_step)
    if (
        device.paused or device.computer_input or task is None or task.id != str(task_id)
        or task.state != "running" or task.lease_hash is None
        or not hmac.compare_digest(task.lease_hash, hash_token(body.lease_token))
        or (body.step != "aborted" and body.step != NEXT_STEP.get(task.step))
    ):
        await session.commit()
        return DesktopReportResult(accepted=False)

    if task.source == "work" and not await valid_job(session, settings, task.id, now):
        tasks.finish(task, "interrupted", "authorization_revoked", now)
        await session.commit()
        return DesktopReportResult(accepted=False)
    device.last_seen_at = now
    if body.step == "aborted":
        if body.reason in INTERRUPTIONS:
            device.paused = True
            if body.reason == "desktop_unavailable":
                device.ready = False
            tasks.finish(task, "interrupted", body.reason, now)
        else:
            tasks.finish(task, "failed", body.reason, now)
    elif body.step == "verified":
        if body.readback is not None and normalize_note(body.readback) == task.text:
            task.step = "verified"
            tasks.finish(task, "succeeded", None, now)
        else:
            tasks.finish(task, "failed", "readback_mismatch", now)
    else:
        task.step = body.step
    await _record_activity_step(session, task, now)
    # The companion uses this acknowledgement to authorize the next step.
    await session.commit()
    return DesktopReportResult(accepted=True)
