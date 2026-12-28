"""Serve the existing image protocol using the installed layout and migration engine."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from deploy.backup.restore_full import Stack, container_environment, local_image_id
from deploy.maintenance import layout, program
from deploy.maintenance.installation import read_runtime
from deploy.maintenance.journal import Journal
from deploy.updater import updater as channel

from ling.backup_restore import BackupError
from ling.updates import protocol

DEPLOY = Path(__file__).resolve().parents[1]


def config(record: dict) -> channel.Config:
    env = Path(record["env"])
    private = env.parent / ".ling-packages" / "updater"
    cfg = channel.parse_config(
        [
            "--requests-dir",
            record["requests"],
            "--status-file",
            str(Path(record["status"]) / "status.json"),
            "--state-dir",
            str(private),
            "--compose-file",
            record["files"][0],
            "--compose-override",
            "",
            "--env-file",
            str(env),
            "--project",
            record["project"],
            "--backup-dir",
            str(private / "backup"),
            "--backup-script",
            str(DEPLOY / "backup/backup.sh"),
            "--publish-py",
            str(DEPLOY / "release/publish.py"),
            "--no-auto-rollback-after-migration",
        ]
    )
    return replace(cfg, application_service=layout.app_services(record["layout"])[0])


def active_reference(stack: Stack, record: dict) -> str:
    """Both logical roles must be on the expected image before we cut over."""
    deployed = stack.effective().deployed()
    refs = set()
    for name in layout.app_services(record["layout"]):
        item = deployed[name]
        if item["Image"] != record["app_image"]:
            raise BackupError("运行镜像与安装记录不同，请重新检查")
        refs.add(container_environment(item).get("LING_APP_IMAGE"))
    if (
        len(refs) != 1
        or not (reference := refs.pop())
        or local_image_id(reference) != record["app_image"]
    ):
        raise BackupError("无法核实原程序的镜像摘要")
    return reference


class ImageUpdater(channel.Updater):
    """Keep release discovery, request validation, receipts and pull progress compatible."""

    def __init__(self, stack: Stack, record: dict, cfg: channel.Config | None = None):
        self.stack = stack
        cfg = cfg or config(record)
        channel.ensure_layout(cfg)
        super().__init__(
            cfg, channel.load_publish(cfg.publish_py), channel.load_catalog_tool(cfg.catalog_tool)
        )

    def process(self, request_path: Path) -> int:
        try:
            return super().process(request_path)
        except channel.UpdaterError as error:
            # A registry error may happen between accepting a valid request
            # and initializing the old updater's task. Give this request a receipt.
            request = channel.load_request(request_path)
            _, digest, commit = channel.validate_request_identity(self.pub, request)
            if channel.already_processed(self.cfg, request["request_id"]):
                raise
            self.task = channel.new_task(self.pub, request, digest, commit, None)
            return self.finalize_updater_failure(error)

    def pull(self, context) -> str:
        image = context.o.target
        if not local_image_id(image):
            context.prepare_mirror()
            context.begin_step("pull_official")
            context._run_pull(["docker", "pull", image], "拉取固定镜像失败", "请检查网络后重试")
        context.begin_step("image_check")
        info = context.docker_image_inspect(
            image, exit_code=self.pub.EXIT_PULL, status="failed_pull"
        )
        context.recheck_pulled_image(info)
        context.verify_target_image_identity(info)
        context.begin_step("migration_preflight")
        return context.target_commit(info)

    def run_pipeline(self, context, gate, request_id: str) -> int:
        assert self.task is not None
        task = self.task
        target = task["target"]
        journal = Journal(self.cfg.env_file)

        def progress(stage: str, new: dict):
            task["stage"] = "prepare" if stage == "prepared" else stage
            if stage == "prepared":
                target.update(commit=new["commit"], image_id=new["app_image"])
                task["migration"]["target_head"] = new["migration"]
            else:
                task["maintenance"]["state"] = channel.MAINT_ACTIVE
                if stage == "migrate":
                    task["backup"]["complete"] = True
                    task["migration"]["attempted"] = True
                context.begin_step(stage)
            self.persist()

        failure = "preflight_failed"
        try:
            with self.stack.locked():
                journal.require_idle()
                record = read_runtime(self.cfg.env_file, self.cfg.project)
                previous = task["previous"]
                if (
                    record.get("source") != "image"
                    or record["commit"] != previous["commit"]
                    or active_reference(self.stack, record) != previous["digest"]
                ):
                    raise BackupError("原版本与确认时不同")
                if not channel.registry_targets(
                    self.pub, record["version"], target["version"], "sha256:" + target["digest_hex"]
                )[1]:
                    raise BackupError("所选版本不是可前进的稳定版")
                previous["head"] = task["migration"]["current_before"] = record["migration"]
                failure = "pull_failed"
                commit = self.pull(context)
                failure = "migration_preflight_failed"
                program.install(
                    self.stack,
                    record,
                    target["digest"],
                    commit,
                    target["version"],
                    task_id=request_id,
                    progress=progress,
                    locked=True,
                )
        except Exception as exc:
            self.emit(f"镜像升级 {request_id} {task['stage']} {type(exc).__name__}")
            pending = journal.inspect()
            if pending.get("id") == request_id:
                # Keep a running receipt until resume settles the *same* journal.
                task["maintenance"]["state"] = channel.MAINT_UNKNOWN
                task["failure"] = {"stage": task["stage"], "code": "reconcile_needs_manual"}
                self.persist()
                return channel.EXIT_NEEDS_MANUAL
            if task["stage"] == "backup":
                failure = "backup_failed"
            elif task["stage"] in ("migrate", "switch"):
                failure = "migration_failed" if task["stage"] == "migrate" else "preflight_failed"
            task["maintenance"]["state"] = channel.MAINT_RELEASED
            return self.finalize_updater_failure(
                channel.UpdaterError(
                    channel.EXIT_PREFLIGHT, failure, task["stage"], channel.FAILURE_TEXT[failure]
                )
            )
        return self.success()

    def success(self) -> int:
        task = self.task
        task["stage"] = "verify"
        task["progress"] = None
        task["failure"] = None
        task["migration"]["current_after"] = task["migration"]["target_head"]
        task["maintenance"].update(state=channel.MAINT_RELEASED, verified=True)
        self.finish_success()
        return channel.EXIT_OK

    def reconcile(self) -> int:
        journal = Journal(self.cfg.env_file)
        if journal.inspect():
            return channel.EXIT_BUSY
        if journal.upgrade_result(self.cfg.project, self.task["request_id"]) == "succeeded":
            return self.success()
        # The only mutating phase has a durable journal, so a lost pull
        # does not require a database recovery or re-installation.
        self.task["maintenance"]["state"] = channel.MAINT_RELEASED
        return self.finalize_updater_failure(
            channel.UpdaterError(
                channel.EXIT_PREFLIGHT, "preflight_failed", "prepare", "未执行切换或已恢复原部署"
            )
        )


def tick(updater: ImageUpdater) -> None:
    # A power cut can interrupt the original rename -> validate -> persist
    # sequence. Leave an existing task to reconcile, never execute it twice.
    cfg = updater.cfg
    if (
        not updater.store.path.exists()
        or (updater.store.read() or {}).get("state") != channel.TASK_RUNNING
    ):
        for path in cfg.requests_dir.glob("claimed-*.json"):
            task = channel.request_id_from_name(path.name)
            if not task or path.is_symlink() or not path.is_file():
                continue
            previous = updater.store.read() or {}
            if previous.get("request_id") == task or channel.already_processed(cfg, task):
                continue
            pending = cfg.requests_dir / ("request-" + task + ".json")
            if not pending.exists():
                os.rename(path, pending)
    channel.run_once(updater)


def confirmation(record: dict, current: str, digest: str) -> str:
    body = [record["project"], record["generation"], record["commit"], current, digest]
    return (
        digest.split(":", 1)[1] + "." + hashlib.sha256(json.dumps(body).encode()).hexdigest()[:24]
    )


def upgrade(stack: Stack, record: dict, confirm: str | None) -> dict:
    """The CLI uses the same request and receipt as the dashboard.

    Disabling web updates leaves the operator's explicit CLI path
    available, without scheduling any background registry traffic.
    """
    cfg = config(record)
    pub = channel.load_publish(cfg.publish_py)
    current = active_reference(stack, record)
    if not confirm:
        check, _, target = channel.read_release_check(cfg, pub)
        result = dict(
            state=check["state"], current=current, latest=check["latest"], reason=check["reason"]
        )
        if target:
            result.update(
                state="ready",
                confirm=confirmation(record, current, target["digest"]),
                impact="切换前核验镜像和迁移路径，有迁移时先备份和预演",
            )
        return result
    digest = pub.IMAGE_REPOSITORY + "@sha256:" + confirm.partition(".")[0]
    if not pub.DIGEST_RE.fullmatch(digest) or confirm != confirmation(record, current, digest):
        raise BackupError("所选目标或原部署已经变化，请重新检查")
    from deploy.maintenance.service import healthy

    if not healthy(cfg.env_file, record["generation"]):
        raise BackupError("维护程序离线，请先运行 ling repair")
    # An enabled dashboard shares the lock and the queue with the CLI. A
    # disabled dashboard cannot enqueue work into the operator-only directory.
    if not record.get("update_enabled"):
        cfg = replace(cfg, requests_dir=cfg.state_dir / "operator")
        channel.ensure_layout(cfg)
    elif not (cfg.requests_dir / ".lock").is_file():
        raise BackupError("未找到共享请求锁，请先核对维护通道")

    with protocol.FileLock(cfg.requests_dir / ".lock", timeout=2):
        for path in cfg.requests_dir.iterdir():
            if queued := channel.request_id_from_name(path.name):
                return dict(state="queued", id=queued)
        task = protocol.read_json_file(cfg.state_dir / "task.json") or {}
        if task.get("state") == channel.TASK_RUNNING:
            return dict(state="running", id=task["request_id"])
        request_id = uuid4().hex
        request = dict(
            schema=channel.REQUEST_SCHEMA,
            request_id=request_id,
            target_digest=digest,
            expected_current_digest=current,
            expected_current_commit=record["commit"],
            operator_confirmed=True,
            created_at=protocol.iso_now(),
        )
        protocol.atomic_write_json(
            cfg.requests_dir / ("request-" + request_id + ".json"), request, mode=0o640
        )
    return dict(state="queued", id=request_id, target=digest)


class Poller:
    def __init__(self, stack: Stack, record: dict):
        self.stack = stack
        self.record = record
        self.cfg = config(record)
        self.operator = replace(self.cfg, requests_dir=self.cfg.state_dir / "operator")
        self.enabled = record.get("update_enabled")
        if self.enabled is None:
            service = stack.effective().config()["services"][self.cfg.application_service]
            self.enabled = service["environment"].get("LING_UPDATE_ENABLED") == "1"
        self.worker = None

    def once(self):
        operator = self.operator.requests_dir
        if operator.is_dir() and (
            channel.pending_requests(self.operator) or any(operator.glob("claimed-*.json"))
        ):
            tick(ImageUpdater(self.stack, self.record, self.operator))
            self.worker = None
            return
        if self.enabled:
            if not self.worker:
                self.worker = ImageUpdater(self.stack, self.record, self.cfg)
            tick(self.worker)
        elif (protocol.read_json_file(self.cfg.state_dir / "task.json") or {}).get(
            "state"
        ) == channel.TASK_RUNNING:
            tick(ImageUpdater(self.stack, self.record, self.operator))
