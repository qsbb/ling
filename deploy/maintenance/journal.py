"""Small persistent operation record next to the installation lock.

The caller owns the installation lock. Inspect never acquires it. No database
credentials, console inputs or raw log lines belong in the record.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from ling.updates import protocol


class PendingOperation(ValueError):
    pass


def digest_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class Journal:
    def __init__(self, env: Path):
        self.root = env.resolve().parent
        self.active = self.root / ".ling-maintenance.json"
        self.last = self.root / ".ling-last-operation.json"
        self.record: dict[str, Any] = {}

    def inspect(self) -> dict[str, Any]:
        if not os.path.lexists(self.active):
            return {}
        data = protocol.read_json_file(self.active)
        if not data or not all(
            isinstance(data.get(k), str) and data[k]
            for k in ("id", "project", "action", "phase", "updated_at")
        ):
            raise PendingOperation(f"无法读取维护记录，请核对 {self.active}")
        return data

    def require_idle(self) -> None:
        if data := self.inspect():
            raise PendingOperation(
                f"已有维护任务 {data['id']}（{data['action']}，{data['phase']}），请先核对进度"
            )

        if os.path.lexists(self.root / ".ling-handoff.json"):
            raise PendingOperation("维护容器正在交接，请使用 ling repair 继续")
        runtime = protocol.read_json_file(self.root / ".ling-runtime.json") or {}
        if runtime.get("git_root"):
            transition = Path(runtime["git_root"]) / "transition.json"
            if os.path.lexists(transition):
                job = protocol.read_json_file(transition) or {}
                raise PendingOperation(
                    f"Git 更新 {job.get('task', '')} 处于 {job.get('phase', '待核对')} 阶段，请先核对原任务"
                )

    def begin(self, project: str, action: str, task: str, **facts: Any) -> None:
        self.require_idle()
        self.record = dict(
            id=task,
            project=project,
            action=action,
            opened=False,
            started_at=protocol.iso_now(),
            **facts,
        )
        self.save("preparing")

    def resume(self, project: str, action: str, task: str) -> dict[str, Any]:
        data = self.inspect()
        if (data.get("project"), data.get("action"), data.get("id")) != (project, action, task):
            raise PendingOperation("指定实例或任务与待恢复记录不一致")
        self.record = data
        return data

    def save(self, phase: str, **facts: Any) -> None:
        if not self.record or (self.record.get("opened") and facts.get("opened") is False):
            raise PendingOperation("维护任务无法回到开放前")
        self.record.update(phase=phase, updated_at=protocol.iso_now(), **facts)
        protocol.atomic_write_json(self.active, self.record, mode=0o600)

    def upgrade_result(self, project: str, task: str) -> str | None:
        """A restart may have replaced 'last' before the channel could publish its receipt."""
        if not isinstance(task, str) or not re.fullmatch(r"(?:upd_)?[0-9a-f]{32}", task):
            return None
        for path in (self.last, self.root / ".ling-packages" / task / "result.json"):
            data = protocol.read_json_file(path) or {}
            if (data.get("id"), data.get("project"), data.get("action")) == (
                task,
                project,
                "upgrade",
            ):
                return data.get("phase")
        return None

    def backup_result_path(self, task: str) -> Path | None:
        if not re.fullmatch(r"[a-f0-9]{32}|scheduled-\d{4}-\d{2}-\d{2}", task):
            return None
        return self.root / ".ling-backup-results" / (task + ".json")

    def finish(self, phase: str = "succeeded", **facts: Any) -> None:
        self.save(phase, **facts)
        action = self.record["action"]
        if action == "backup" and self.record.get("web_backup"):
            # Another maintenance command may replace "last" before the worker
            # publishes the job. Keep the proof until that write is durable.
            path = self.backup_result_path(self.record["id"])
            if path is None:
                raise PendingOperation("备份任务编号无效")
            protocol.ensure_directory(path.parent, mode=0o700)
            fields = ("id", "action", "project", "phase", "output", "archive_id", "updated_at")
            protocol.atomic_write_json(
                path, {k: self.record[k] for k in fields if k in self.record}, mode=0o600
            )
        if action in ("upgrade", "restore") and self.record.get("directory"):
            parent = ".ling-packages" if action == "upgrade" else ".ling-restores"
            folder = self.root / parent / self.record["id"]
            if str(folder) != self.record["directory"]:
                raise PendingOperation("维护任务目录不一致")
            fields = ("id", "action", "project", "phase", "updated_at")
            if action == "restore":
                fields += ("archive", "archive_id", "verified_at")
            protocol.atomic_write_json(
                folder / "result.json",
                {k: self.record[k] for k in fields if k in self.record},
                mode=0o600,
            )
        os.replace(self.active, self.last)
        directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
