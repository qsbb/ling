"""Transfer the original dashboard channels to one maintenance owner."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from deploy.backup.restore_full import docker, inspect_container
from deploy.cli.ling import updater_project_of

from ling.backup_restore import BackupError
from ling.updates import protocol


def image_owner(record: dict) -> dict:
    env = Path(record["env"])
    state = protocol.read_json_file(env.parent / "install-state.json", max_bytes=1024 * 1024) or {}
    if state.get("project", record["project"]) != record["project"]:
        raise BackupError("安装记录与当前应用项目不一致")
    project = updater_project_of({"project": record["project"], **state})
    ids = docker(
        "ps",
        "-aq",
        "--filter",
        "label=com.docker.compose.service=updater",
        "--filter",
        "label=com.docker.compose.project=" + project,
    ).split()
    owners = []
    for cid in ids:
        live = inspect_container(cid)
        mounts = {m["Destination"]: m.get("Source") for m in live["Mounts"]}
        if (
            mounts.get("/srv/ling/.env") != str(env)
            and mounts.get("/run/ling-updater/requests") != record["requests"]
        ):
            continue
        if any(
            mounts.get(k) != v
            for k, v in (
                ("/srv/ling/.env", str(env)),
                ("/run/ling-updater/requests", record["requests"]),
                ("/var/lib/ling-updater", record["status"]),
            )
        ):
            raise BackupError("原镜像更新器与当前实例的目录不一致，请先核对归属")
        owners.append(dict(id=live["Id"], running=live["State"]["Running"]))
    if len(owners) > 1:
        raise BackupError("同一请求目录存在多个更新器，请先核对原任务")
    return owners[0] if owners else {}


def idle(record: dict) -> None:
    status = Path(record["status"])
    if record["source"] == "image":
        info = protocol.read_json_file(status / "status.json", max_bytes=256 * 1024) or {}
        task = (
            protocol.read_json_file(status / "task.json", max_bytes=1024 * 1024)
            or info.get("task")
            or {}
        )
        if task.get("state") in ("running", "needs_manual") or (info.get("updater") or {}).get(
            "state"
        ) in ("busy", "needs_manual"):
            raise BackupError("请先完成旧镜像更新器的任务，再接管更新")
        if any(Path(record["requests"]).glob("claimed-*.json")):
            raise BackupError("原镜像更新器还有已领取的请求，请先核对原任务")
    if record["source"] == "source":
        job = protocol.UpdateJob.from_dict(protocol.read_json_file(status / protocol.CURRENT_FILE))
        if job and (job.active or job.state == "needs_manual"):
            raise BackupError("请先完成原源码更新任务")
        beat = protocol.parse_heartbeat(protocol.read_json_file(status / protocol.HEARTBEAT_FILE))
        age = protocol.seconds_since(beat.last_seen_at) if beat else None
        if age is not None and age <= protocol.EXECUTOR_OFFLINE_AFTER_SECONDS:
            raise BackupError("宿主源码更新器仍在线，请停止原执行器并等最后一次心跳过期")


def prepare_channel_lock(record: dict) -> None:
    """Called after stopping the old API and before enabling a new writer."""
    if record["source"] not in ("source", "image") or not record.get("update_enabled"):
        return
    requests = Path(record["requests"])
    path = requests / protocol.LOCK_FILE
    if os.path.lexists(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1:
            raise BackupError("无法核实原更新请求锁")
        if not os.access(path, os.R_OK | os.W_OK):
            # An old API may have created a private, empty 0600 lock.
            # There are no active owners at this point.
            path.unlink()
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o660)
    try:
        info = os.fstat(fd)
        if info.st_gid != requests.stat().st_gid:
            os.fchown(fd, -1, requests.stat().st_gid)
        if stat.S_IMODE(info.st_mode) != 0o660:
            os.fchmod(fd, 0o660)
    finally:
        os.close(fd)


def retire_owner(task: dict) -> None:
    owner = task.get("legacy_owner")
    if owner and docker("ps", "-aq", "--filter", "id=" + owner["id"]).strip():
        if inspect_container(owner["id"])["State"]["Running"]:
            raise BackupError("原更新器重新启动，请先停止原执行器")
        docker("container", "rm", owner["id"], timeout=30)
