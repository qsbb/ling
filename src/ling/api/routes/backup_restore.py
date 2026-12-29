"""Owner-only access to the backup files and host-side job channel."""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from ling.api.deps import SettingsDep
from ling.api.errors import LingError, invalid, not_found
from ling.api.guards import OwnerAuth, OwnerWrite, OwnerWriteAction
from ling.backup_restore import (
    SUFFIX,
    BackupError,
    backup_details,
    backup_path,
    backup_schedule,
    lock_backup_jobs,
    worker_available,
    worker_state,
    write_channel_json,
)
from ling.contracts.v1 import ErrorCode
from ling.ops import diagnostics as diag

router = APIRouter(tags=["backup-restore"])
UPLOAD_PATH = "/v1/backup-restore/upload"


def _channel(settings: SettingsDep) -> Path:
    return settings.update_requests_dir / "backup-restore"


def _require_worker(channel: Path, action: str = "backup") -> None:
    if not worker_available(channel):
        diag.record("maintenance", action, "denied", stage="prepare",
                    code="backup_executor_unavailable", executed=False, owner_only=True)
        raise LingError(ErrorCode.unsupported_capability, "宿主备份程序未运行", status_code=503)


@lru_cache(maxsize=256)
def _observe_backup(run_id: str, action: str, state: str) -> None:
    """One observation per host state per API process, not one per page poll."""
    # Each job in a single response is independent of the GET and other jobs.
    with diag.scope(fresh=True, run_id=run_id, operation_id=run_id, owner_only=True):
        diag.record("maintenance", action, state, stage="host_snapshot",
                    code="host_job_failed" if state == "failed" else "")


def _observe_jobs(jobs: list[dict[str, Any]]) -> None:
    for job in jobs:
        job_id, kind, status = job.get("id"), job.get("action"), job.get("status")
        if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{32}|scheduled-\d{4}-\d{2}-\d{2}", job_id):
            continue
        if kind not in ("create", "restore") or status not in ("queued", "running", "failed", "succeeded", "unknown"):
            continue
        _observe_backup(diag.digest_ref("backup:" + job_id),
                        "backup" if kind == "create" else "restore", status)


def _jobs(channel: Path) -> list[dict[str, Any]]:
    jobs = []
    for path in sorted((channel / "jobs").glob("*.json"), key=lambda item: item.stat().st_mtime,
                       reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict):
            jobs.append(record)
            if len(jobs) == 20:
                break
    return jobs


def _archives(channel: Path) -> list[dict[str, Any]]:
    archives = []
    for path in (channel / "archives").glob(f"*{SUFFIX}"):
        try:
            archive = backup_details(backup_path(path.parent, path.name))
            receipt = channel / "verified" / (archive["archive_id"] + ".json")
            if receipt.is_file():
                try:
                    record = json.loads(receipt.read_bytes())
                except (OSError, ValueError):
                    record = {}
                if isinstance(record, dict) and record.get("archive_id") == archive["archive_id"]:
                    archive["verified_at"] = record.get("verified_at")
            archives.append(archive)
        except (BackupError, OSError):
            continue
    return sorted(archives, key=lambda item: item["created_at"], reverse=True)


class BackupJob(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["create", "restore"]
    name: str | None = None
    request_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    archive_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class BackupSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool
    hour_utc: int = Field(ge=0, le=23)


@router.get("/backup-restore/status")
async def backup_status(auth: OwnerAuth, settings: SettingsDep, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    channel = _channel(settings)
    jobs = await run_in_threadpool(_jobs, channel)
    _observe_jobs(jobs)
    worker = worker_state(channel)
    return {
        **({"protocol": 2} if worker.get("protocol") == 2 else {}),
        **({"maintenance": worker["maintenance"]} if worker.get("maintenance") else {}),
        "available": worker_available(channel),
        "archives": await run_in_threadpool(_archives, channel),
        "jobs": jobs,
        "schedule": backup_schedule(channel),
    }


@router.put("/backup-restore/schedule")
async def update_schedule(body: BackupSchedule, auth: OwnerWrite, settings: SettingsDep) -> dict[str, Any]:
    channel = _channel(settings)
    _require_worker(channel)
    schedule = body.model_dump()

    def save() -> None:
        with lock_backup_jobs(channel):
            write_channel_json(channel / "schedule.json", schedule)

    await run_in_threadpool(save)
    diag.record("maintenance", "backup", "succeeded", stage="schedule", owner_only=True)
    return {"schedule": schedule}


@router.get("/backup-restore/archives/{name}")
async def download(name: str, auth: OwnerAuth, settings: SettingsDep) -> FileResponse:
    try:
        path = backup_path(_channel(settings) / "archives", name)
    except BackupError as exc:
        raise not_found("备份文件不存在") from exc
    return FileResponse(
        path, filename=path.name, media_type="application/octet-stream",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/backup-restore/upload", status_code=201)
async def upload(request: Request, auth: OwnerWriteAction, settings: SettingsDep) -> dict[str, Any]:
    channel = _channel(settings)
    _require_worker(channel)
    directory = channel / "archives"
    target = directory / f"import-{uuid4().hex}{SUFFIX}"
    temporary = None
    try:
        with NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            async for chunk in request.stream():
                await run_in_threadpool(stream.write, chunk)
            stream.flush()
            os.fchmod(stream.fileno(), 0o660)
        details = await run_in_threadpool(backup_details, temporary)
        temporary.replace(target)
        diag.record("maintenance", "backup", "succeeded", stage="import", owner_only=True)
        return {**details, "name": target.name}
    except BackupError as exc:
        diag.record("maintenance", "backup", "failed", stage="import",
                    code="invalid_archive", owner_only=True)
        raise invalid(str(exc)) from exc
    except OSError as exc:
        diag.record("maintenance", "backup", "failed", stage="import",
                    code="archive_write_failed", owner_only=True)
        raise LingError(ErrorCode.internal, "无法写入备份文件，请检查宿主磁盘", status_code=507) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@router.post("/backup-restore/jobs", status_code=202)
async def queue_job(body: BackupJob, auth: OwnerWrite, settings: SettingsDep) -> dict[str, Any]:
    channel = _channel(settings)
    action = "restore" if body.action == "restore" else "backup"
    def previous() -> dict[str, Any] | None:
        if not body.request_id:
            return None
        path = channel / "jobs" / (body.request_id + ".json")
        if not path.exists():
            return None
        job = json.loads(path.read_bytes())
        if (job["action"] != body.action or
                (body.action=="restore" and (job.get("name"),job.get("archive_id"))!=(body.name,body.archive_id))):
            raise LingError(ErrorCode.conflict, "该编号已用于其他操作，请核对原任务", status_code=409)
        return job

    if prior := await run_in_threadpool(previous):
        return prior
    _require_worker(channel, action)
    if body.action == "restore":
        if body.name is None:
            diag.record("maintenance", action, "denied", stage="prepare",
                        code="archive_missing", executed=False, owner_only=True)
            raise invalid("请先选择备份文件")
        try:
            path = backup_path(channel / "archives", body.name)
            if body.archive_id:
                details = await run_in_threadpool(backup_details,path)
                if body.archive_id!=details["archive_id"]:
                    raise BackupError("备份内容已改变，请重新选择")
        except BackupError as exc:
            diag.record("maintenance", action, "denied", stage="prepare",
                        code="invalid_archive", executed=False, owner_only=True)
            raise invalid(str(exc)) from exc
    def enqueue() -> dict[str, Any]:
        with lock_backup_jobs(channel):
            if prior := previous():
                return prior
            if any(job.get("status") in {"queued", "running"} for job in _jobs(channel)):
                diag.record("maintenance", action, "denied", stage="enqueue",
                            code="task_busy", executed=False, owner_only=True)
                raise LingError(ErrorCode.conflict, "已有备份任务正在处理", status_code=409)
            job = {"id": body.request_id or uuid4().hex, "action": body.action, "name": body.name, "status": "queued"}
            if body.archive_id:
                job["archive_id"] = body.archive_id
            write_channel_json(channel / "jobs" / f"{job['id']}.json", job)
            return job

    try:
        job = await run_in_threadpool(enqueue)
    except OSError:
        diag.record("maintenance", action, "unknown", stage="enqueue",
                    code="enqueue_unconfirmed", owner_only=True)
        raise
    diag.record("maintenance", action, "queued", stage="enqueue",
                run_id=diag.digest_ref("backup:" + job["id"]), owner_only=True)
    return job
