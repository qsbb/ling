"""Portable application materials. Only trusted installed tools are run by the host."""

from __future__ import annotations

import json
import os
import re
import tarfile
from pathlib import Path
from typing import Any

from deploy.update.git_source import Refused, fingerprint, verify

from ling.backup_restore import BackupError
from ling.updates import protocol

ROOT = Path(__file__).resolve().parents[2]


def read_only_mount(container: dict[str, Any], target: str) -> Path | None:
    entry = next((m for m in container["Mounts"] if m["Destination"] == target), None)
    if entry is None:
        return None
    if entry.get("Type") != "bind" or entry.get("RW"):
        raise BackupError(f"{target} 需要只读挂载")
    return Path(entry["Source"])


def archive_folder(source: Path, target: Path) -> None:
    if source.is_symlink() or not source.is_dir():
        raise BackupError("找不到部署的只读目录")
    with tarfile.open(target, "w", dereference=True) as archive:
        for file in sorted(source.rglob("*")):
            if file.is_symlink() or not (file.is_dir() or file.is_file()):
                raise BackupError("应用快照包含非普通文件")
            archive.add(file, arcname=file.relative_to(source), recursive=False)


def unpack_folder(source: Path, target: Path) -> None:
    target.mkdir(mode=0o755)
    with tarfile.open(source) as archive:
        for item in archive:
            if (
                not (item.isfile() or item.isdir())
                or Path(item.name).is_absolute()
                or ".." in Path(item.name).parts
            ):
                raise BackupError("程序归档含不支持的文件")
            archive.extract(item, target, filter="data")


def recovery_tools(target: Path) -> None:
    # Do not include a checkout wholesale. Private deployment state, build
    # caches, update requests and unrelated credentials must stay off the bundle.
    inputs = (
        "ling",
        "deploy/backup/*.py",
        "deploy/backup/backup.sh",
        "deploy/backup/managed.sh",
        "deploy/backup/restore_drill.sh",
        "deploy/cli/ling.py",
        "deploy/maintenance/*.py",
        "deploy/update/git*.py",
        "deploy/update/executor.py",
        "deploy/update/Dockerfile.git-web",
        "deploy/updater/*.py",
        "deploy/release/*.py",
        "deploy/Dockerfile.api",
        "deploy/releases.json",
        "deploy/update-notes.json",
        "deploy/update/upgrade-*.json",
        "deploy/update/git_protocol",
        "deploy/compose.yaml",
        "deploy/compose.image.yaml",
        "deploy/web_manifest.py",
        "src/ling/__init__.py",
        "src/ling/updates/*.py",
        "src/ling/backup_restore.py",
    )
    with tarfile.open(target, "w") as archive:
        for pattern in inputs:
            files = sorted(ROOT.glob(pattern))
            if not files:
                raise BackupError(f"恢复工具缺少 {pattern}")
            for file in files:
                if file.is_symlink() or not file.is_file():
                    raise BackupError("恢复工具含无效文件")
                archive.add(file, arcname=file.relative_to(ROOT))


def check_snapshot(root: Path, commit: str, expected: str) -> None:
    try:
        if (
            not re.fullmatch("[a-f0-9]{40}", commit)
            or root.is_symlink()
            or (root / ".revision").read_text().strip() != commit
            or fingerprint(root) != expected
        ):
            raise BackupError("Git 快照与实际运行提交或摘要不一致")
        verify(root)
    except (Refused, OSError) as exc:
        raise BackupError("无法验证 Git 快照和网页") from exc


def collect(stage: Path, group: Any, containers: dict[str, Any], commit: str) -> str:
    app = containers.get("app") or containers["api"]
    worker = containers.get("app") or containers["worker"]
    git = read_only_mount(app, "/app")
    web = read_only_mount(app, "/app/web")
    if git != read_only_mount(worker, "/app"):
        raise BackupError("两个业务进程必须使用同一个程序快照")
    data: dict[str, Any] = {
        "project": group.project,
        "ports": app["HostConfig"]["PortBindings"],
        "compose": [file.name for file in group.files],
    }
    if git:
        if web:
            raise BackupError("请先核对 Git 快照外另挂的网页")
        if git.name != commit or git.parent.name != "releases":
            raise BackupError("无法确认受管 Git 快照目录")
        installed = git.parent.parent
        data["snapshot"] = (installed / (commit + ".sha256")).read_text().strip()
        check_snapshot(git, commit, data["snapshot"])
        if os.path.lexists(installed / "transition.json"):
            raise BackupError("Git 程序切换尚未完成")
        environment = protocol.read_json_file(installed / (commit + ".environment.json"))
        if (
            environment
            and environment.get("image") == app["Image"]
            and environment.get("commit") == commit
        ):
            data["environment"] = {
                k: environment.get(k) for k in ("builder", "image", "origin", "version", "commit")
            }
        archive_folder(git, stage / "snapshot.tar")
        source = "git"
    elif web:
        archive_folder(web, stage / "web.tar")
        source = "source"
    else:
        source = "image"
    (stage / "deployment.json").write_text(json.dumps(data))
    recovery_tools(stage / "recovery.tar")
    return source


def restore_git(stage: Path, manifest: dict[str, Any], folder: Path) -> Path:
    path = folder / manifest["commit"]
    data = json.loads((stage / "deployment.json").read_bytes())
    if not path.exists():
        temporary = folder / (".restoring-" + manifest["commit"])
        unpack_folder(stage / "snapshot.tar", temporary)
        check_snapshot(temporary, manifest["commit"], data["snapshot"])
        temporary.rename(path)
    else:
        check_snapshot(path, manifest["commit"], data["snapshot"])
    return path
