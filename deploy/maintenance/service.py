"""One polling owner per installation. Compose/Docker are never served over HTTP."""

from __future__ import annotations

import signal
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ling.updates import protocol

if TYPE_CHECKING:
    from deploy.backup.restore_full import Stack
    from deploy.update import git_executor


def check() -> None:
    # The offline trial loads each channel. The recurring health probe only
    # needs the local heartbeat and should not import the deployment engine.
    from deploy.backup import backup_restore_executor as backup
    from deploy.maintenance import images, releases
    from deploy.update import git_executor

    if not all(
        callable(method)
        for method in (
            backup.once,
            git_executor.Executor.once,
            images.Poller.once,
            releases.SourceReleases.once,
        )
    ):
        raise RuntimeError("Invalid maintenance package")
    print("LING_MAINTAINER_READY 1", flush=True)


def build_git(stack: Stack, record: dict[str, Any]) -> git_executor.Executor:
    from deploy.maintenance.layout import load_git
    from deploy.update import git_executor, git_runtime, git_source

    config = load_git(Path(record["git_config"]), stack)
    config.update(
        compose_files=[p for p in record["files"] if p != record.get("git_overlay")],
        managed_layout=record["layout"],
        api_url="http://app:6520" if record["layout"] == "combined" else "http://api:6520",
    )
    # This process has no published port and connects over the Compose network.
    config.pop("maintenance_bind", None)
    source = git_source.GitSource(
        Path(config["root"]),
        config.get("repository", git_executor.git_repository.DEFAULT),
        config["branch"],
        config["builder"],
    )
    return git_executor.Executor(config, source, git_runtime.ComposeRuntime(config, source))


def healthy(env: Path, generation: str) -> bool:
    path = env.parent / ".ling-maintainer.json"
    data = protocol.read_json_file(path)
    return bool(
        data and data.get("generation") == generation and time.time() - path.stat().st_mtime < 15
    )


def resume_git(executor: git_executor.Executor) -> bool:
    """Handle a host operator's decision only for the exact held job.

    This directory is private to maintenance. The API cannot submit a new
    program here, and a restart cannot turn the same decision into a retry.
    """
    path = executor.source.root / "resume-request.json"
    if not path.exists():
        return False
    choice = protocol.read_json_file(path) or {}
    job = protocol.read_json_file(executor.transition.path) or {}
    if (
        not protocol.is_request_id(job.get("task"))
        or job.get("phase") != "held"
        or choice.get("task") != job["task"]
        or choice.get("previous") != job.get("target")
        or not protocol.is_full_commit(choice.get("target"))
    ):
        path.unlink()
        return False
    path.replace(path.with_name("resume-selection.json"))
    try:
        executor.maintain(choice["target"], resume=choice["target"] == job["target"])
    except Exception as error:
        # Do not claim the originally failed program has been repaired.
        print("LING_GIT_HELD", job["task"], type(error).__name__, flush=True)
        executor.emit(
            "maintenance", reason=getattr(error, "code", "maintenance"), task_id=job["task"]
        )
    return True


def serve(env: Path, project: str, generation: str) -> None:
    from deploy.backup import backup_restore_executor as backup
    from deploy.backup.restore_full import Stack
    from deploy.cli.ling import ComposeGroup
    from deploy.maintenance import images, releases
    from deploy.maintenance.installation import read_runtime
    from deploy.maintenance.journal import Journal

    Path.home().mkdir(mode=0o700, parents=True, exist_ok=True)
    record = read_runtime(env, project)
    if record.get("generation") != generation:
        raise RuntimeError("Retired maintenance owner")
    stack = Stack(ComposeGroup(project, tuple(map(Path, record["files"])), env))
    journal = Journal(env)
    done = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda _signum, _frame: done.set())
    marker = env.parent / ".ling-maintainer.json"
    executor = None
    image = None
    source = None
    with ExitStack() as locks:
        locks.enter_context(protocol.FileLock(env.parent / ".ling-maintainer.lock", blocking=False))
        if record.get("git_config"):
            locks.enter_context(
                protocol.FileLock(Path(record["git_root"]) / "executor.lock", blocking=False)
            )
        channel = locks.enter_context(backup.active(stack))

        def update() -> None:
            protocol.atomic_write_json(
                marker,
                dict(generation=generation, project=project, observed_at=protocol.iso_now()),
                mode=0o600,
            )
            if executor and executor.view:
                executor.heartbeat()
            if source is not None:
                source.write_heartbeat()

        def pulse() -> None:
            while not done.wait(4):
                update()

        update()
        thread = threading.Thread(target=pulse, name="maintenance-heartbeat", daemon=True)
        thread.start()
        print("LING_MAINTAINER_ACTIVE", project, generation, flush=True)
        try:
            while thread.is_alive() and not done.wait(0.5):
                actual = read_runtime(env, project)
                if actual.get("generation") != generation:
                    break
                if journal.inspect() or (env.parent / ".ling-handoff.json").exists():
                    continue
                if actual != record:
                    record = actual
                    executor = None
                    image = None
                    source = None
                    stack = stack.effective()
                if record.get("git_config") and executor is None:
                    executor = build_git(stack, record)
                    executor.start(preserve_queued=True)
                if executor and executor.view.get("state") == "maintenance":
                    if resume_git(executor):
                        record = read_runtime(env, project)
                    continue
                if backup.once(stack, channel):
                    continue
                if record["source"] == "image":
                    if image is None:
                        image = images.Poller(stack, record)
                    image.once()
                if record["source"] == "source" and record.get("update_enabled"):
                    if source is None:
                        source = releases.SourceReleases(stack, record)
                        source.write_heartbeat()
                    source.once()
                if executor and executor.once():
                    # An activated overlay changes only the active application.
                    # Keep this executor's task receipt available after reconnect.
                    record = read_runtime(env, project)
        finally:
            done.set()
            thread.join()
            # Retain the final observation time for offline diagnostics.


def main(args: list[str]) -> int:
    if args == ["check"]:
        check()
    elif len(args) == 4 and args[0] == "serve":
        serve(Path(args[1]), args[2], args[3])
    elif len(args) == 3 and args[0] == "health":
        return 0 if healthy(Path(args[1]), args[2]) else 1
    else:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
