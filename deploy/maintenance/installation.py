"""Locate the effective deployment even while the application and database are down."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from ling.updates import protocol


def runtime_file(env: Path) -> Path:
    return env.resolve().parent / ".ling-runtime.json"


def read_runtime(env: Path, project: str) -> dict[str, Any]:
    path = runtime_file(env)
    if not os.path.lexists(path):
        return {}
    data = protocol.read_json_file(path)
    if (
        not data
        or data.get("project") != project
        or data.get("env") != str(env.resolve())
        or data.get("layout") not in ("combined", "split")
        or not data.get("files")
        or not isinstance(data["files"], list)
        or any(not isinstance(file, str) or not Path(file).is_absolute() for file in data["files"])
    ):
        raise ValueError("部署记录与实例不一致，请先核对项目、配置文件和布局")
    return data


def save_runtime(env: Path, project: str, files: tuple[Path, ...], **fields: Any) -> None:
    data = dict(
        project=project, env=str(env.resolve()), files=[str(f.resolve()) for f in files], **fields
    )
    protocol.atomic_write_json(runtime_file(env), data, mode=0o600)


def restored_source_files(
    root: Path, record: dict[str, Any]
) -> tuple[list[str], dict[str, str]]:
    """Resolve the original build inputs and the volumes selected by the restore."""
    root = root.resolve()
    env = (root / "deploy/.env").resolve()
    restore = record.get("restore")
    if (
        not isinstance(restore, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", restore)
        or record.get("source") != "source" or record.get("env") != str(env)
        or not record.get("project")
    ):
        raise ValueError("无法核对恢复后的源码安装记录")
    files = list(record["files"])
    overlay = env.parent / ".ling-restores" / restore / "restored.compose.json"
    if str(overlay) not in files or not all(Path(file).is_file() for file in files):
        raise ValueError("恢复配置与安装记录不一致，请核对原实例")
    restored = protocol.read_json_file(overlay) or {}
    volumes = {
        key: (restored.get("volumes") or {}).get(key, {}).get("name")
        for key in ("db-data", "app-data")
    }
    if not all(volumes.values()) or record.get("volumes", volumes) != volumes:
        raise ValueError("无法核对恢复后的应用卷与数据库卷")
    if record.get("maintainer"):
        files = list(record.get("original_files") or ())
        if not record.get("launcher") or not record.get("guard"):
            raise ValueError("未找到恢复后的维护程序或数据库记录")
    else:
        # Repeated restores append a new overlay each time. Only discard these
        # generated layers when returning to the normal split source installer.
        while files and Path(files[-1]).name == "restored.compose.json" and (
            Path(files[-1]).parent.parent == overlay.parent.parent
        ):
            files.pop()
        if record.get("layout") != "split" or len(files) > 2:
            raise ValueError("请核对原分离安装使用的 Compose 配置")
    if (
        not files or files[0] != str((root / "deploy/compose.yaml").resolve())
        or not all(Path(file).is_file() for file in files)
    ):
        raise ValueError("构建目录与原安装记录不同")
    values = dict(re.findall(
        r"(?m)^(LING_APP_IMAGE|LING_RESTORE_(?:API_IMAGE|DB_VOLUME|APP_VOLUME))=(.*)$",
        env.read_text(),
    ))
    values = {k: v.strip().strip("\"'") for k, v in values.items()}
    image = values.get("LING_APP_IMAGE")
    if image and (
        not re.fullmatch(r"ling-backup:[a-f0-9]{64}", image)
        or image != values.get("LING_RESTORE_API_IMAGE")
    ):
        raise ValueError("当前镜像与源码恢复记录不一致")
    if (
        values.get("LING_RESTORE_DB_VOLUME") != volumes["db-data"]
        or values.get("LING_RESTORE_APP_VOLUME") != volumes["app-data"]
    ):
        raise ValueError("当前卷与源码恢复记录不一致")
    if not record.get("maintainer") and any(
        os.environ.get(key, values[key]) != values[key]
        for key in ("LING_RESTORE_DB_VOLUME", "LING_RESTORE_APP_VOLUME")
    ):
        raise ValueError("源码安装不能更换恢复后的数据卷")
    return files, volumes


def check_restored_source_upgrade(root: Path, record: dict[str, Any]) -> None:
    """Check the restore handoff and build front end before changing the checkout."""
    from deploy.maintenance.journal import Journal

    Journal(root / "deploy/.env").require_idle()
    restored_source_files(root, record)
    for command in (["docker", "info"], ["docker", "compose", "version"]):
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("无法连接 Docker 或 Compose，请先核对构建环境") from exc


def inputs_digest(files: tuple[Path, ...]) -> str:
    digest = hashlib.sha256()
    for path in files:
        digest.update(os.fsencode(path.resolve()) + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
