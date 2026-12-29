"""Fast-forward an installed source checkout without borrowing the Git snapshot channel."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from deploy.backup.restore_full import Stack, docker
from deploy.cli.ling import ComposeGroup
from deploy.maintenance import program
from deploy.maintenance.installation import (
    check_restored_source_upgrade,
    inputs_digest,
    read_runtime,
    restored_source_files,
)
from deploy.maintenance.journal import Journal
from deploy.update.git_source import MANIFEST

from ling.backup_restore import BackupError
from ling.updates import protocol


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=180,
        text=True,
    )
    if result.returncode:
        raise BackupError(f"无法完成 git {args[0]}，请核对源码检出、上游分支和网络")
    return result.stdout.strip()


def clean(root: Path, expected: str) -> None:
    if git(root, "rev-parse", "HEAD") != expected:
        raise BackupError("源码检出已经变化，请重新检查")
    if git(root, "status", "--porcelain", "--untracked-files=normal"):
        raise BackupError("源码目录有本地改动，请先处理后再升级")


def tracking(root: Path) -> tuple[str, str, str]:
    branch = git(root, "branch", "--show-current")
    if not branch:
        raise BackupError("请先切回原安装的跟踪分支")
    remote, _, ref = git(
        root,
        "for-each-ref",
        "--format=%(upstream:remotename) %(upstream:remoteref)",
        "refs/heads/" + branch,
    ).partition(" ")
    remote = os.environ.get("LING_INSTALL_REMOTE") or remote or "origin"
    ref = os.environ.get("LING_INSTALL_REF") or ref.removeprefix("refs/heads/") or branch
    if remote.startswith("-") or ref.startswith("-"):
        raise BackupError("无效的源码上游或分支")
    git(root, "check-ref-format", "--branch", ref)
    return remote, ref, git(root, "remote", "get-url", "--", remote)


def plan(root: Path, record: dict, confirm: str | None = None) -> dict:
    """A later fast-forward must not substitute another commit for the user's choice."""
    remote, ref, origin = tracking(root)
    head = git(root, "rev-parse", "HEAD")
    git(root, "fetch", "--quiet", "--no-tags", remote, "refs/heads/" + ref)
    latest = git(root, "rev-parse", "FETCH_HEAD^{commit}")
    target = confirm.partition(".")[0] if confirm else latest
    if not protocol.is_full_commit(target):
        raise BackupError("更新计划编号无效，请重新检查")
    if (
        git(root, "merge-base", head, target) != head
        or git(root, "merge-base", target, latest) != target
    ):
        raise BackupError("本地与目标分支历史不一致，不能自动快进")
    current = record.get("commit") or head
    if not confirm and head == target == current:
        return dict(state="current", current=current, target=target)
    inputs = inputs_digest(tuple(map(Path, [record["env"], *record["files"]])))
    identity = [
        origin,
        remote,
        ref,
        head,
        current,
        target,
        record.get("generation"),
        record["project"],
        inputs,
    ]
    token = target + "." + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
    if confirm and token != confirm:
        raise BackupError("来源、已安装程序或配置发生变化，请重新检查")
    version = tomllib.loads(git(root, "show", target + ":pyproject.toml"))["project"]["version"]
    changed = current != head or bool(
        git(root, "diff", "--name-only", head, target, "--", "migrations/versions")
    )
    return dict(
        state="ready",
        current=current,
        checkout=head,
        target=target,
        target_version=version,
        newer_available=latest != target,
        confirm=token,
        impact=(
            "在线构建，停写后如有迁移先备份和预演，再切换程序"
            if changed
            else "在线构建，短暂停写并切换程序，数据库不重启"
        )
        if record.get("maintainer")
        else "快进源码并运行原分离安装脚本，可能执行数据库迁移",
    )


def build(root: Path, stack: Stack, record: dict, commit: str, version: str, image: str) -> None:
    files = tuple(map(Path, record["original_files"]))
    if (root / "deploy/compose.yaml").resolve() != files[0]:
        raise BackupError("构建目录与原安装记录不同")
    env = stack.group.env_file
    with tempfile.TemporaryDirectory(dir=env.parent / ".ling-packages") as temp:
        overlay = Path(temp) / "build.json"
        args = {"LING_COMMIT": commit, "LING_VERSION": version}
        if os.environ.get("LING_PYTHON_BASE"):
            args["LING_PYTHON_BASE"] = os.environ["LING_PYTHON_BASE"]
        overlay.write_text(
            json.dumps({"services": {"api": {"image": image, "build": {"args": args}}}})
        )
        staging = Stack(ComposeGroup(stack.group.project, (*files, overlay), env))
        staging.run("build", "api", timeout=3600)


def current_build(
    stack: Stack, record: dict, root: Path, commit: str, *, prebuilt: bool = False
) -> dict:
    """Build using a disposable tag. Never overwrite the fallback image or the live web mount."""
    web = root / "clients/web-console/dist" if prebuilt else None
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    image = "ling-stage:" + uuid4().hex
    env = stack.group.env_file

    def recheck():
        clean(root, commit)
        if web:
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(root / "deploy/web_manifest.py"),
                    "verify",
                    str(root),
                    "clients/web-console",
                    str(web),
                    MANIFEST,
                ],
                capture_output=True,
                timeout=60,
            )
            if result.returncode:
                raise BackupError("预构建网页与目标源码不一致")

    try:
        with stack.locked():
            Journal(env).require_idle()
            if record != read_runtime(env, stack.group.project):
                raise BackupError("部署已变化，请重新检查")
            recheck()
            (env.parent / ".ling-packages").mkdir(mode=0o700, exist_ok=True)
            build(root, stack, record, commit, version, image)
            return program.install(
                stack, record, image, commit, version, web=web, recheck=recheck, locked=True
            )
    finally:
        with suppress(BackupError):
            docker("image", "rm", image, timeout=20)


def upgrade(
    stack: Stack,
    record: dict,
    confirm: str | None,
    *,
    checkout: Path | None = None,
    prebuilt: bool = False,
) -> dict:
    if record.get("source") != "source":
        raise BackupError("请沿用已安装的更新来源")
    if not checkout and record.get("maintainer") and record.get("update_enabled"):
        from deploy.maintenance import releases

        return releases.upgrade(stack, record, confirm)
    files = record.get("original_files") or record["files"]
    root = Path(files[0]).parent.parent
    if not (root / "deploy/install.sh").is_file() or Path(files[0]).name != "compose.yaml":
        raise BackupError("此实例缺少原源码检出，请先核对安装记录")
    if record.get("restore"):
        restored_source_files(root, record)
    if checkout:
        if checkout.resolve() != root or not record.get("maintainer"):
            raise BackupError("源码检出与维护程序接管的安装目录不同")
        target = git(root, "rev-parse", "HEAD")
        if record.get("release_tag") and target != record["commit"]:
            try:
                base = git(root, "merge-base", record["commit"], target)
            except BackupError:
                base = None
            if base != record["commit"]:
                raise BackupError("当前检出未包含已安装的发布，请先同步源码或使用 ling upgrade")
    else:
        result = plan(root, record, confirm)
        if not confirm:
            return result
        target = result["target"]
        with stack.locked():
            Journal(stack.group.env_file).require_idle()
            if read_runtime(stack.group.env_file, stack.group.project) != record:
                raise BackupError("部署已变化，请重新检查")
            clean(root, result["checkout"])
            if record.get("restore"):
                check_restored_source_upgrade(root, record)
                for path in ("deploy/install.sh", "deploy/compose.yaml", "deploy/Dockerfile.api"):
                    git(root, "cat-file", "-e", f"{target}:{path}")
            git(root, "merge", "--ff-only", "--quiet", target)
            clean(root, target)
        if not record.get("maintainer"):
            subprocess.run(
                ["bash", "deploy/install.sh", "--project", stack.group.project],
                cwd=root,
                check=True,
            )
            return {"state": "succeeded", "target": target}
    return current_build(stack, record, root, target, prebuilt=prebuilt)
