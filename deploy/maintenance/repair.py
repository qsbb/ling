"""Host-side handoff. This path only addresses the maintainer service."""

from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

from deploy.backup.restore_full import Stack
from deploy.maintenance.installation import read_runtime, runtime_file
from deploy.maintenance.journal import Journal
from deploy.maintenance.layout import atomic_config, checked_image, start_services, wait_owner

from ling.backup_restore import BackupError
from ling.updates import protocol


def swap_file(env: Path) -> Path:
    return env.parent / ".ling-handoff.json"


def launch(stack: Stack, record: dict, image: str) -> None:
    env = stack.group.env_file
    stack = stack.effective()
    config = next((p for p in stack.group.files if p.name == "maintenance.json"), None)
    if not config:
        raise BackupError("找不到已登记的维护配置")
    model = json.loads(config.read_bytes())
    service = model["services"]["maintainer"]
    if (
        service["labels"]["local.ling.maintenance"] != str(env)
        or service["labels"]["local.ling.generation"] != record["generation"]
    ):
        raise BackupError("维护配置与实例不一致")
    if stack.run("ps", "-q", "maintainer").strip():
        stack.run("stop", "--timeout", "75", "maintainer", timeout=90)
    with protocol.FileLock(env.parent / ".ling-maintainer.lock", blocking=False):
        (env.parent / ".ling-maintainer.json").unlink(missing_ok=True)
        service["image"] = image
        atomic_config(config, model)
        record["maintainer"] = image
        protocol.atomic_write_json(runtime_file(env), record, mode=0o600)
    start_services(stack, "maintainer", force=True)
    wait_owner(stack, record)


def repair(stack: Stack, image: str | None = None) -> dict:
    env = stack.group.env_file
    with stack.locked():
        record = read_runtime(env, stack.group.project)
        if not record.get("maintainer"):
            raise BackupError("此实例尚未接入维护容器，保留原维护方式")
        journal = Journal(env)
        path = swap_file(env)
        if os.path.lexists(path):
            intent = protocol.read_json_file(path)
            if (
                not intent
                or intent.get("generation") != record["generation"]
                or intent.get("project") != stack.group.project
            ):
                raise BackupError("维护交接记录需核对")
            target = intent["target"]
            if image and checked_image(image) != target:
                raise BackupError("请先继续原维护交接")
        else:
            target = checked_image(image or record["maintainer"])
            if target != record["maintainer"]:
                journal.require_idle()
            intent = dict(
                id=uuid4().hex,
                generation=record["generation"],
                project=stack.group.project,
                previous=record["maintainer"],
                target=target,
                created_at=protocol.iso_now(),
            )
            protocol.atomic_write_json(path, intent, mode=0o600)
        try:
            launch(stack, record, target)
        except (Exception, KeyboardInterrupt) as error:
            if intent["previous"] != target:
                launch(stack, record, intent["previous"])
                path.unlink()
                raise BackupError("新维护程序未接管，已恢复上一个维护版本") from error
            raise
        path.unlink()
        return dict(
            id=intent["id"],
            phase="succeeded",
            maintainer=target,
            active=(journal.inspect() or {}).get("id"),
        )
