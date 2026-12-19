"""镜像模式下，只有 API 能看更新器。把复核后的备份时间投影给同一应用的 Worker。"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ling.api.routes import version
from ling.config import Settings
from ling.infra.json_store import atomic_write_json
from ling.updates.protocol import read_json_file

logger = logging.getLogger(__name__)
_MARKER = "backup-health.json"
_KINDS = ("root", "release", "other")
# 更新器空闲时每分钟扫描一次。长期收不到新检查结果时，不能用旧快照报健康。
_REFRESH_SECONDS = 60
_MAX_LAG = timedelta(minutes=5)
BACKUP_AGE_WARN_HOURS = 48
_ADVICE = {
    "unavailable": "无法读取备份状态，请检查更新器和状态目录。",
    "unverified": "最新备份未通过清单检查，请在备份与恢复页面核对。",
    "missing_time": "缺少可信的备份创建时间，请核对更新器版本和备份清单。",
    "stale_status": "备份监测已过期，请检查更新器、应用同步和系统时间。",
    "missing_dump": "未找到可读的备份文件，请检查 LING_BACKUP_DIR 和备份任务。",
    "overdue": f"最近备份已满 {BACKUP_AGE_WARN_HOURS} 小时，请检查备份任务。",
}


def _utc(value: object) -> datetime | None:
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value
    ):
        with suppress(ValueError):
            return datetime.fromisoformat(value)
    return None


def _snapshot(status_dir: Path) -> dict[str, str]:
    _, status = version._read_image_status(status_dir / version.IMAGE_UPDATER_STATUS_FILE)
    if (
        not status
        or type(status.get("schema")) is not int
        or type(status.get("protocol")) is not int
        or status["schema"] != version.IMAGE_UPDATER_STATUS_SCHEMA
        or status["protocol"] != version.IMAGE_UPDATER_PROTOCOL
    ):
        return {"problem": "unavailable"}
    raw = status.get("backup_gate")
    if not isinstance(raw, dict) or raw.get("reason") == "backup_dir_unreadable":
        return {"problem": "unavailable"}
    if _utc(raw.get("checked_at")) is None:
        return {"problem": "stale_status"}
    gate = version._image_backup_gate_view(raw)
    if raw.get("reason") != "ok" or not version._image_gate_backup(gate):
        return {"problem": "unverified"}
    kind = raw.get("backup_kind")
    if _utc(raw.get("manifest_at")) is None or kind not in _KINDS:
        return {"problem": "missing_time"}
    return {"checked_at": raw["checked_at"], "manifest_at": raw["manifest_at"], "backup_kind": kind}


def _publish(settings: Settings) -> None:
    path = settings.data_dir / _MARKER
    snapshot = _snapshot(settings.update_status_dir)
    if snapshot != read_json_file(path, max_bytes=512):
        atomic_write_json(path, snapshot)


@asynccontextmanager
async def publish_backup_health(settings: Settings) -> AsyncIterator[None]:
    if not os.environ.get("LING_APP_IMAGE", "").strip():
        yield
        return

    async def refresh() -> None:
        try:
            await asyncio.to_thread(_publish, settings)
        except Exception as exc:
            # 监测故障不应中断 API 启动，旧快照会自动过期。
            logger.warning("备份监测同步失败（%s）", type(exc).__name__)

    async def run() -> None:
        while True:
            await asyncio.sleep(_REFRESH_SECONDS)
            await refresh()

    await refresh()
    task = asyncio.create_task(run(), name="backup-health")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def _age(data_dir: Path, now: datetime) -> tuple[float | None, str | None, str | None]:
    if not os.environ.get("LING_APP_IMAGE", "").strip():
        # 直接部署没有更新器，保留原有本地 dump 检查。
        directory = os.environ.get("LING_BACKUP_DIR")
        if directory:
            try:
                entries = (p.lstat() for p in Path(directory).glob("*.dump"))
                newest = max(
                    (e.st_mtime for e in entries if stat.S_ISREG(e.st_mode) and e.st_size),
                    default=None,
                )
                if newest is not None and newest <= now.timestamp():
                    return (now.timestamp() - newest) / 3600, "local", None
            except OSError:
                pass
        return None, None, "missing_dump"

    marker = read_json_file(data_dir / _MARKER, max_bytes=512) or {}
    if "problem" in marker:
        reason = marker["problem"]
        if reason in ("unavailable", "unverified", "missing_time", "stale_status"):
            return None, None, reason
    checked, created = _utc(marker.get("checked_at")), _utc(marker.get("manifest_at"))
    kind = marker.get("backup_kind")
    if not checked or not created or kind not in _KINDS:
        return None, None, "unavailable"
    if not created <= checked <= now or now - checked > _MAX_LAG:
        return None, None, "stale_status"
    return (now - created).total_seconds() / 3600, kind, None


def backup_check(data_dir: Path, now: datetime) -> dict[str, Any]:
    age, kind, reason = _age(data_dir, now)
    if age is not None and age >= BACKUP_AGE_WARN_HOURS:
        reason = "overdue"
    return {
        "name": "backup_age_hours",
        "value": round(age, 1) if age is not None else None,
        "severity": "warn" if reason else "ok",
        "action": _ADVICE[reason] if reason else None,
        "reason": reason,
        "backup_kind": kind,
    }
