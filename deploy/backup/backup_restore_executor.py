"""Run console backup requests in the maintenance container or standalone."""

from __future__ import annotations

import os
import re
import subprocess
import tarfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from deploy.backup.restore_full import BackupError, Stack, create_snapshot, restore_snapshot
from deploy.cli.ling import LingError
from deploy.maintenance.journal import Journal, PendingOperation

from ling.backup_restore import (
    SUFFIX,
    backup_details,
    backup_path,
    lock_backup_jobs,
    queue_scheduled_backup,
    write_channel_json,
)
from ling.updates import protocol


def _receipt(channel: Path, result: dict[str, Any]) -> None:
    receipt = {"verified_at": result["verified_at"], "archive_id": result["archive_id"]}
    write_channel_json(channel / "verified" / (result["archive_id"] + ".json"), receipt)


def _publish(journal: Journal, job: Path, record: dict[str, Any]) -> None:
    write_channel_json(job, record)
    if record.get("action") == "create" and record["status"] in {"succeeded", "failed"}:
        path = journal.backup_result_path(job.stem)
        if path and protocol.directory_ready(path.parent):
            with suppress(OSError):
                path.unlink(missing_ok=True)


def _reconcile(stack: Stack, job: Path, record: dict[str, Any], error: str = "") -> None:
    """A host resume can finish while this worker stays up, or while it is offline."""
    journal = Journal(stack.group.env_file)
    action = record.get("action")
    if action == "create":
        action = "backup"
    elif action != "restore":
        action = None

    def matches(task: dict[str, Any]) -> bool:
        if not action or not (
            task.get("id") == job.stem == record.get("id")
            and task.get("project") == stack.group.project
            and task.get("action") == action
        ):
            return False
        return action == "backup" or (
            task.get("archive") == record.get("name")
            and (not record.get("archive_id") or record["archive_id"] == task.get("archive_id"))
        )

    try:
        pending = journal.inspect()
    except PendingOperation:
        return  # The worker heartbeat already reports the unreadable record.
    if matches(pending):
        # A held restore is still the original job, even after the worker restarts.
        return
    result = protocol.read_json_file(journal.last) or {}
    if action == "restore" and not matches(result) and re.fullmatch(r"[0-9a-f]{32}", job.stem):
        path = journal.root / ".ling-restores" / job.stem / "result.json"
        result = protocol.read_json_file(path) or {}
    if action == "backup" and not matches(result):
        path = journal.backup_result_path(job.stem)
        if path and protocol.directory_ready(path.parent):
            result = protocol.read_json_file(path) or {}

    confirmed = matches(result) and result.get("phase") == "succeeded"
    if action == "backup":
        # A crash after the rename can also leave the journal "interrupted".
        # Only accept the exact archive prepared by this job in this project.
        if matches(result) and result.get("phase") in {"succeeded", "interrupted"}:
            name = result.get("output")
            expected = result.get("archive_id")
            try:
                archive = backup_path(job.parent.parent / "archives", name or "")
                identity = backup_details(archive)["archive_id"]
                # Older successful records have the exact output name but no manifest ID.
                confirmed = identity == expected or ("archive_id" not in result and confirmed)
            except (BackupError, TypeError, OSError):
                confirmed = False
            if confirmed:
                record.update(name=name, archive_id=identity)
        if not confirmed and not error and not (matches(result) and result.get("phase") == "failed"):
            record.update(status="unknown", error=f"请核对备份文件与任务 {job.stem}")
            write_channel_json(job, record)
            return
    if confirmed:
        if action == "restore" and result.get("verified_at") and re.fullmatch(
            r"[a-f0-9]{64}", result.get("archive_id") or ""
        ):
            _receipt(job.parent.parent, result)
        record.update(status="succeeded")
        record.pop("error", None)
    else:
        record.update(status="failed", error=error or f"维护中断，请核对原任务 {job.stem}")
    _publish(journal, job, record)


def run_job(stack: Stack, job: Path, archives: Path) -> None:
    request = protocol.read_json_file(job) or {}
    action = request.get("action")
    name = request.get("name")
    identity = request.get("archive_id")
    status = {"id": job.stem, "action": action, "name": name, "status": "running"}
    if identity:
        status["archive_id"] = identity
    if (
        not re.fullmatch(r"[a-f0-9]{32}|scheduled-\d{4}-\d{2}-\d{2}", job.stem)
        or request.get("id") != job.stem
    ):
        write_channel_json(job, dict(status, status="failed", error="备份任务编号无效"))
        return
    write_channel_json(job, status)
    try:
        if action == "create":
            stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
            name = f"ling-{stamp}-{uuid4().hex[:8]}{SUFFIX}"
            snapshot = create_snapshot(stack, archives / name, shared=True, task_id=job.stem)
            status["archive_id"] = snapshot["archive_id"]
        elif action == "restore" and isinstance(name, str):
            result = restore_snapshot(
                stack, backup_path(archives, name), task_id=job.stem, archive_id=identity
            )
            if result["phase"] != "succeeded":
                raise BackupError(f"已恢复到隔离卷，请核对恢复任务 {job.stem}")
            _receipt(archives.parent, result)
        else:
            raise BackupError("备份任务无效")
    except (
        BackupError,
        LingError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
        tarfile.TarError,
        protocol.ProtocolError,
    ) as exc:
        error = exc.message if isinstance(exc, LingError) else str(exc)
        _reconcile(stack, job, status, error)
    else:
        status.update(status="succeeded", name=name)
        _publish(Journal(stack.group.env_file), job, status)
    print(f"{action} {status['status']} ({job.stem})", flush=True)


def prepare_channel(stack: Stack) -> Path:
    services = stack.effective().config()["services"]
    api = services.get("app") or services["api"]
    requests = next(
        (
            item["source"]
            for item in api["volumes"]
            if item["target"] == "/run/ling-update/requests"
        ),
        None,
    )
    if requests is None:
        raise BackupError("Compose 未配置 Ling 请求目录")
    requests_dir = Path(requests)
    group = int(api.get("group_add", [10001])[0])
    if requests_dir.is_dir():
        group = requests_dir.stat().st_gid
    channel = requests_dir / "backup-restore"
    for path in (
        requests_dir,
        channel,
        channel / "archives",
        channel / "jobs",
        channel / "verified",
    ):
        if path.is_symlink():
            raise BackupError("备份工作目录不能是符号链接")
        if not path.exists():
            path.mkdir(mode=0o770, parents=True)
            if path.stat().st_gid != group:
                os.chown(path, -1, group)
            path.chmod(0o2770)
    return channel


def heartbeat(journal: Journal, channel: Path) -> None:
    info: dict[str, Any] = {"status": "ready", "protocol": 2, "observed_at": protocol.iso_now()}
    try:
        if task := journal.inspect():
            info["maintenance"] = {
                key: task[key] for key in ("id", "action", "phase", "updated_at")
            }
    except PendingOperation:
        info["status"] = "record_unreadable"
    write_channel_json(channel / "worker.json", info)


@contextmanager
def active(stack: Stack) -> Iterator[Path]:
    channel = prepare_channel(stack)
    journal = Journal(stack.group.env_file)
    with protocol.FileLock(channel / ".worker.lock", blocking=False):
        for job in (channel / "jobs").glob("*.json"):
            record = protocol.read_json_file(job) or {}
            if record.get("status") == "running":
                _reconcile(stack, job, record)
        stop = threading.Event()

        def pulse() -> None:
            while not stop.wait(4):
                heartbeat(journal, channel)

        heartbeat(journal, channel)
        thread = threading.Thread(target=pulse, daemon=True)
        thread.start()
        try:
            yield channel
        finally:
            stop.set()
            thread.join()
            (channel / "worker.json").unlink(missing_ok=True)


def once(stack: Stack, channel: Path) -> bool:
    with lock_backup_jobs(channel):
        queue_scheduled_backup(channel, datetime.now(UTC))
    for job in sorted((channel / "jobs").glob("*.json"), key=lambda path: path.lstat().st_mtime):
        record = protocol.read_json_file(job) or {}
        if record.get("status") == "running":
            _reconcile(stack, job, record)
        elif record.get("status") == "queued":
            run_job(stack, job, channel / "archives")
            return True
    return False


def serve(stack: Stack) -> None:
    with active(stack) as channel:
        print(f"整包备份程序已就绪：{channel}", flush=True)
        while True:
            if not once(stack, channel):
                time.sleep(2)
