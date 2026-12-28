"""Serve existing source-release web requests without running the candidate installer."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

from deploy.backup.restore_full import Stack, docker
from deploy.maintenance import program
from deploy.maintenance.installation import read_runtime
from deploy.maintenance.journal import Journal
from deploy.update import executor

from ling.backup_restore import BackupError
from ling.updates import protocol
from ling.updates.service import UpdateChannel, UpdateSubmissionError


class SourceReleases(executor.Executor):
    """Share the original claim lock, official tag checks and request journal."""

    def __init__(self, stack: Stack, record: dict):
        env = stack.group.env_file
        self.stack = stack
        self.operations = Journal(env)
        super().__init__(
            executor.UpdateConfig(
                source_root=env.parent,
                state_dir=env.parent / ".ling-packages" / "releases",
                requests_dir=Path(record["requests"]),
                status_dir=Path(record["status"]),
                project=record["project"],
                port=6520,
                env_file=env,
            ),
            protocol,
        )
        self.ensure_runtime_dirs()

    def ensure_runtime_dirs(self) -> None:
        # The installation owns requests and status. Never chown or widen them
        # from inside the container.
        for child in (self.config.state_dir, self.config.staging_dir, self.config.logs_dir):
            child.mkdir(mode=0o700, parents=True, exist_ok=True)

    def read_installed(self) -> dict:
        current = read_runtime(self.config.env_file, self.config.project)
        return dict(target_commit=current["commit"], version=current["version"])

    def _plan_and_verify_override(self, request, release_root: Path) -> None:
        # _export_release creates this link for the legacy installer only.
        # Keep the entire Docker build context independent of live settings.
        (release_root / "deploy/.env").unlink()
        if not (release_root / "deploy/Dockerfile.api").is_file():
            raise executor.UpdateFailure("source_invalid")

    def _settle(self, job, state: str, code: str | None) -> None:
        finished = job.with_progress(
            state=state, stage="complete" if state == "succeeded" else job.stage, error_code=code
        )
        self.write_job(finished)
        self.journal("end", job.request_id, state=state, code=code)
        self.write_heartbeat()

    def reconcile(self) -> None:
        job = self.read_current()
        if not job or not (job.active or job.state == "needs_manual") or self.operations.inspect():
            return
        phase = self.operations.upgrade_result(self.config.project, job.request_id)
        if phase == "succeeded":
            self._settle(job, "succeeded", None)
        elif phase == "returned":
            self._settle(job, "failed", "deploy_failed")
        elif job.active and self.journal_state(job.request_id) == "interrupted":
            # Interrupted before the first mutation. No old host receipt may
            # be resolved here, only one started by this maintenance owner.
            self._settle(job, "failed", "build_failed")
            self.clear_pending(job.request_id)

    def once(self) -> None:
        self.reconcile()
        if os.path.lexists(self._pending_path()):
            self.execute_once()

    def _execute(self, request: protocol.UpdateRequest) -> None:
        if not self._install_lock or self._install_lock.fd is None:
            raise RuntimeError("Missing installation lock")
        tag = "ling-stage:" + request.request_id
        code = "config_invalid"
        try:
            self.operations.require_idle()
            record = read_runtime(self.config.env_file, self.config.project)
            if (
                record["source"] != "source"
                or record["commit"] != request.current_commit
                or record["version"] != request.current_version
            ):
                raise executor.UpdateFailure("installed_version_changed")
            code = "fetch_failed"
            self._set_stage("fetch")
            root = self._fetch_and_stage(request)
            self._set_stage("verify_source")
            self._verify_source(request, root)
            version = protocol.tag_version(request.target_tag)
            self._set_stage("build")
            code = "build_failed"
            self._require_ok(
                self._run(
                    [
                        "docker",
                        "build",
                        "-t",
                        tag,
                        "--build-arg",
                        "LING_COMMIT=" + request.target_commit,
                        "--build-arg",
                        "LING_VERSION=" + version,
                        "-f",
                        str(root / "deploy/Dockerfile.api"),
                        str(root),
                    ],
                    log_path=self._log_path(request.request_id + "-build"),
                    timeout=self.config.max_seconds,
                ),
                code,
            )

            def progress(stage, new):
                nonlocal code
                if stage == "backup":
                    code = "backup_failed"
                    self._set_stage("backup")
                elif stage in ("migrate", "switch"):
                    code = "deploy_failed"
                    self._set_stage("deploy")

            program.install(
                self.stack,
                record,
                tag,
                request.target_commit,
                version,
                task_id=request.request_id,
                release=request.target_tag,
                recheck=lambda: self._verify_release(request, request.target_commit),
                progress=progress,
                locked=True,
            )
        except Exception as exc:
            if isinstance(exc, executor.UpdateFailure):
                code = exc.code
            print("LING_RELEASE_FAILED", request.request_id, code, type(exc).__name__, flush=True)
            if self.operations.inspect().get("id") == request.request_id:
                self.write_job(
                    self._job.with_progress(state="needs_manual", error_code="deploy_state_unknown")
                )
                self.write_heartbeat()
            else:
                self._settle(self._job, "failed", code)
        else:
            self._settle(self._job, "succeeded", None)
        finally:
            with suppress(BackupError):
                docker("image", "rm", tag, timeout=20)
            shutil.rmtree(self.config.staging_dir / request.request_id, ignore_errors=True)


def confirmation(record: dict, release: executor.ReleaseInfo) -> str:
    identity = [
        record["project"],
        record["generation"],
        record["commit"],
        record["version"],
        release.release_id,
        release.tag,
        release.commit,
    ]
    return release.tag + "-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]


def upgrade(stack: Stack, record: dict, confirm: str | None) -> dict:
    """Keep a site enrolled in stable releases on the dashboard's actual source."""
    channel = UpdateChannel(
        SimpleNamespace(
            update_requests_dir=record["requests"],
            update_status_dir=record["status"],
            update_enabled=record["update_enabled"],
        )
    )
    if job := channel.executor_state().active_job:
        return {"state": job.state, "id": job.request_id, "target": job.target_commit}
    if confirm:
        tag = confirm.partition("-")[0]
    else:
        url = f"{executor.GITHUB_API_ROOT}/repos/{executor.REPO_SLUG}/releases/latest"
        tag = (executor._github_json(url) or {}).get("tag_name")
    if not protocol.parse_stable_tag(tag) or not (release := executor.lookup_release(tag)):
        raise BackupError("无法核验官方稳定版，请核对网络与发布状态")
    result = dict(
        current=record["commit"],
        current_version=record["version"],
        target=release.commit,
        release=release.tag,
        target_version=release.tag_version,
    )
    token = confirmation(record, release)
    if confirm and confirm != token:
        raise BackupError("所选发布、提交或原部署发生变化，请重新检查")
    newer = protocol.release_is_newer(record["version"], tag)
    if newer is None:
        raise BackupError("核对当前程序版本后才能安装稳定版")
    if not newer:
        return dict(result, state="current")
    if not confirm:
        return dict(
            result,
            state="ready",
            confirm=token,
            impact="在线构建，短暂停止收发，有数据库迁移时先备份和预演",
        )
    env = stack.group.env_file
    if record != read_runtime(env, stack.group.project):
        raise BackupError("原部署已经变化，请重新检查")
    if reason := channel.gate(
        role="owner", current_version=record["version"], current_commit=record["commit"]
    ):
        raise BackupError(protocol.message_for(reason) or "无法提交，请核对维护状态")
    request = protocol.build_request(
        target_tag=release.tag,
        target_commit=release.commit,
        current_commit=record["commit"],
        current_version=record["version"],
    )
    try:
        job = channel.submit(request)
    except UpdateSubmissionError as error:
        if job := channel.executor_state().active_job:
            return {"state": job.state, "id": job.request_id, "target": job.target_commit}
        raise BackupError(error.message) from error
    return {"state": job.state, "id": job.request_id, "target": job.target_commit}
