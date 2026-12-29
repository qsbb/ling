"""Read-only instance observation and lock-scoped application lifecycle commands."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from deploy.backup.restore_full import (
    DB_PATH,
    READY,
    Stack,
    docker,
    inspect_container,
    mount,
    running_version,
    verify_rollback_target,
    wait_for,
)
from deploy.maintenance.installation import read_runtime
from deploy.maintenance.journal import Journal
from deploy.maintenance.layout import (
    LAUNCHER,
    app_services,
    check_database,
    layout_permit,
    role_state,
    verify_maintenance,
)

from ling.backup_restore import BackupError
from ling.updates import git_channel, protocol

PSQL = ("psql", "-X", "-v", "ON_ERROR_STOP=1", "-U", "ling", "-d", "ling", "-Atc")
PROGRESS = """import asyncio,json,os
from datetime import datetime,timezone
from sqlalchemy.ext.asyncio import AsyncSession,create_async_engine
from ling.ops.worker_progress import worker_progress
from ling.api.routes.ops import OUTBOX_OLDEST_WARN_MINUTES
async def read():
    engine=create_async_engine(os.environ["LING_DATABASE_URL"])
    try:
        async with AsyncSession(engine) as db:
            items=await worker_progress(db,datetime.now(timezone.utc),warning_minutes=OUTBOX_OLDEST_WARN_MINUTES)
            print(json.dumps(items))
    finally:
        await engine.dispose()
asyncio.run(read())"""
CHANNELS = """SELECT COALESCE(json_agg(items),'[]') FROM (
    SELECT i.scope,i.enabled,a.phase,a.health,a.updated_at
    FROM connector_instances i LEFT JOIN LATERAL (
        SELECT phase,health,updated_at FROM connector_runtime_acks
        WHERE (scope,instance_id)=(i.scope,i.instance_id) ORDER BY updated_at DESC LIMIT 1
    ) a ON true WHERE i.deleted_at IS NULL
) items"""


def current_polls(info: dict) -> None:
    """A stale poll belongs to its prior consumer. Queue facts still apply."""
    worker = (info.get("processes") or {}).get("worker") or info["services"].get("worker", {})
    started = protocol.parse_iso_timestamp(worker.get("started_at"))
    for item in info.get("queues") or []:
        if item.get("name") in ("worker_main", "worker_media"):
            poll = protocol.parse_iso_timestamp(item.get("last_poll_at"))
            if not started or not poll or poll < started:
                item["last_poll_at"] = None


def idle_installation(env: Path) -> bool:
    """Distinguish an interrupted journal from one still being advanced."""
    try:
        fd = os.open(env.parent / ".ling-install.lock", os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return True
        finally:
            os.close(fd)
    except OSError:
        return False


def queued_git_task(runtime: dict) -> str | None:
    if not runtime.get("requests"):
        return None
    body = protocol.read_json_file(Path(runtime["requests"]) / git_channel.REQUEST) or {}
    value = body.get("generation")
    return value if protocol.is_request_id(value) else None


def local_status(stack: Stack) -> dict:
    """The recorded task remains available during a restart or Docker outage."""
    env, project = stack.group.env_file, stack.group.project
    runtime = read_runtime(env, project)
    journal = Journal(env)
    task = journal.inspect()
    result = dict(
        project=project,
        layout=runtime.get("layout", "split"),
        source=runtime.get("source"),
        observed_at=protocol.iso_now(),
        services={},
        active=task or None,
        last=protocol.read_json_file(journal.last),
        queues=None,
        channels=None,
    )
    if runtime.get("git_root"):
        transition = protocol.read_json_file(Path(runtime["git_root"]) / "transition.json")
        if transition:
            result["active"] = dict(
                id=transition.get("task"),
                phase=transition.get("phase"),
                action=transition.get("action"),
                target=transition.get("target"),
            )
    for key in ("active", "last"):
        if result[key]:
            result[key] = {
                k: result[key].get(k) for k in ("id", "action", "phase", "updated_at", "opened")
            }
    heartbeat = env.parent / ".ling-maintainer.json"
    if runtime.get("maintainer"):
        last_seen = (protocol.read_json_file(heartbeat) or {}).get("observed_at")
        result["maintainer_last_seen"] = last_seen or runtime.get("maintainer_last_seen")

    def update_progress(task_id, state, stage, updated_at, reason):
        phase = journal.upgrade_result(project, task_id)
        if phase == "succeeded":
            state, reason = "succeeded", None
        elif phase == "returned" and state in ("running", "queued", "needs_manual"):
            state, reason = "failed", "returned"
        result["update"] = dict(state=state, task_id=task_id, reason=reason)
        if not result["active"] and state in ("running", "queued"):
            result["active"] = dict(
                id=task_id, action="upgrade", phase=stage, updated_at=updated_at
            )

    if runtime.get("status") and runtime.get("source") == "image":
        status = (
            protocol.read_json_file(Path(runtime["status"]) / "status.json", max_bytes=256 * 1024)
            or {}
        )
        if image := status.get("task"):
            update_progress(
                image["request_id"],
                image["state"],
                image["stage"],
                image["updated_at"],
                (image.get("failure") or {}).get("code"),
            )
    elif runtime.get("status") and runtime.get("source") == "source":
        job = protocol.UpdateJob.from_dict(
            protocol.read_json_file(Path(runtime["status"]) / protocol.CURRENT_FILE)
        )
        if job:
            update_progress(job.request_id, job.state, job.stage, job.updated_at, job.error_code)
    elif runtime.get("status"):
        status = protocol.read_json_file(Path(runtime["status"]) / git_channel.STATE) or {}
        pending = queued_git_task(runtime)
        if (
            pending
            and pending != status.get("task_id")
            and status.get("state") not in git_channel.ACTIVE
        ):
            result["update"] = dict(task_id=pending, state="queued")
        elif status:
            result["update"] = {
                k: status.get(k)
                for k in ("current", "target", "task_id", "state", "checked_at", "reason")
            }
            # A read-only repository check does not interrupt users or prevent diagnosis.
            if (
                not result["active"]
                and status.get("state") in git_channel.ACTIVE
                and status.get("state") != "checking"
            ):
                result["active"] = dict(
                    id=status.get("task_id") or status.get("generation"),
                    action="git",
                    phase=status["state"],
                    updated_at=status.get("checked_at"),
                )
    return result


def observe(stack: Stack) -> dict:
    """Never take the mutating lock or assume every component is available."""
    env, project = stack.group.env_file, stack.group.project
    result = local_status(stack)
    runtime = read_runtime(env, project)
    journal = Journal(env)
    task = result.get("active")
    try:
        ids = docker(
            "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}", timeout=6
        ).split()
        live = json.loads(docker("container", "inspect", *ids, timeout=6)) if ids else []
    except (OSError, BackupError, subprocess.TimeoutExpired):
        result.update(problem="Docker 不可用，仅显示本机记录")
        return result
    for container in live:
        labels = container["Config"]["Labels"]
        role = labels.get("com.docker.compose.service")
        if (
            role not in ("app", "api", "worker", "db", "maintainer")
            or labels.get("com.docker.compose.oneoff") == "True"
        ):
            continue
        state = container["State"]
        if role in result["services"]:
            result["services"][role] = {"state": "multiple"}
            continue
        result["services"][role] = dict(
            state=state["Status"],
            health=state.get("Health", {}).get("Status"),
            started_at=state.get("StartedAt"),
            id=container["Id"][:12],
            exit_code=state["ExitCode"],
        )
        if not state["Running"]:
            continue
        if role == "app":
            with suppress(BackupError, ValueError, subprocess.TimeoutExpired):
                result["processes"] = role_state(container["Id"])
        if role in ("api", "app"):
            result["services"][role]["ready"] = False
            with suppress(BackupError, subprocess.TimeoutExpired):
                docker("exec", container["Id"], "python", "-I", "-S", "-c", READY, timeout=5)
                result["services"][role]["ready"] = True
            with suppress(BackupError, ValueError, subprocess.TimeoutExpired):
                result["running"] = running_version(stack, role)
            with suppress(BackupError, ValueError, subprocess.TimeoutExpired):
                result["queues"] = json.loads(
                    docker(
                        "exec",
                        "--user",
                        "10001:10001",
                        "-e",
                        "HOME=/app",
                        container["Id"],
                        "python",
                        "-c",
                        PROGRESS,
                        timeout=8,
                    )
                    .strip()
                    .splitlines()[-1]
                )
        if role == "db":
            with suppress(BackupError, ValueError, subprocess.TimeoutExpired):
                result["migration"] = docker(
                    "exec",
                    container["Id"],
                    *PSQL,
                    "SELECT version_num FROM alembic_version",
                    timeout=5,
                ).strip()
            with suppress(BackupError, ValueError, subprocess.TimeoutExpired):
                result["channels"] = json.loads(
                    docker("exec", container["Id"], *PSQL, CHANNELS, timeout=5)
                )
    current_polls(result)
    services = result["services"]

    def available(service: str) -> bool:
        info = services.get(service, {})
        if "ready" in info:
            return info["ready"]
        if service == "db" and result.get("migration"):
            return True
        if service == "maintainer" and info.get("state") == "running":
            age = protocol.seconds_since(result.get("maintainer_last_seen"))
            return age is not None and -5 <= age < 15
        return info.get("state") == "running" and info.get("health") not in (
            "unhealthy",
            "starting",
        )

    issues = []
    if not available("db"):
        issues.append("数据库未就绪，核对数据库和原卷")
    active = result.get("active") or {}
    if active.get("phase") in ("held", "review_data", "maintenance") or (
        task and idle_installation(env) and journal.inspect().get("id") == task["id"]
    ):
        issues.append(f"维护暂停，请核对原任务后使用 ling resume {active['id']}")
    elif active.get("phase") in (
        "stopping",
        "backing_up",
        "drilling",
        "migrating",
        "checking",
        "opening",
        "switching",
        "returning",
        "retiring",
    ):
        issues.append("维护期间业务暂时中断，等待原任务完成")
    elif result["layout"] == "combined":
        roles = result.get("processes", {})
        if not available("app") or not roles.get("api", {}).get("pid"):
            issues.append("聊天服务未就绪，请查看应用日志")
        if not roles.get("worker", {}).get("pid"):
            issues.append("后台不可用，可尝试 ling restart worker")
    else:
        if not available("api"):
            issues.append("聊天服务未就绪")
        if not available("worker"):
            if services.get("worker", {}).get("health") == "starting":
                issues.append("后台正在启动，等待就绪检查")
            else:
                issues.append("后台未就绪，可尝试 ling restart worker")
    if runtime.get("maintainer") and not available("maintainer"):
        issues.append("维护服务未就绪，可运行 ling repair")
    for item in result["queues"] or []:
        if item["name"] in ("delivery_uncertain", "turn_checking"):
            if item["value"]:
                issues.append(f"有 {item['value']} 条投递或轮次等待核对")
            continue
        if item.get("state") == "stalled":
            name = "媒体队列" if item["name"] == "worker_media" else "主队列"
            issues.append(f"{name}停滞，最早已等待 {item['oldest_minutes']} 分钟")
    result["issues"] = issues
    return result


def diagnose(stack: Stack) -> dict:
    """Confirm the running services still correspond to the installed model."""
    info = observe(stack)
    if info.get("problem"):
        info["verified"] = False
        return info
    if info["active"]:
        info["issues"].append("有维护任务，完成后再核对部署配置")
        info["verified"] = False
        return info
    try:
        current = stack.effective()
        live = current.deployed()
        verify_rollback_target(current, live)
        record = read_runtime(stack.group.env_file, stack.group.project)
        if record.get("guard"):
            check_database(current, record)
        if record.get("maintainer"):
            verify_maintenance(current, record)
        actual = info.get("running") or {}
        if record.get("commit") and actual.get("commit") != record["commit"]:
            raise BackupError("应用提交与安装记录不一致")
        if not actual or not info.get("migration"):
            raise BackupError("未能确认运行版本或数据库修订")
    except (OSError, BackupError, ValueError, subprocess.TimeoutExpired) as error:
        info["issues"].append(
            str(error) if isinstance(error, BackupError) else "未能确认当前部署配置"
        )
        info["verified"] = False
    else:
        info["verified"] = not info["issues"]
    return info


def print_status(info: dict) -> None:
    print(
        f"{info['project']} · {'合并布局' if info['layout'] == 'combined' else '分离布局'} · {info['observed_at']}"
    )
    if info.get("problem"):
        print(info["problem"])
    else:
        print("，".join(info["issues"]) or "应用和数据库已就绪")
    if version := info.get("running"):
        print(
            "当前运行",
            version["version"],
            version["commit"][:12],
            "数据库",
            info.get("migration", "未知"),
        )
    for role, state in info["services"].items():
        print(f"  {role}  {state['state']}  {state.get('health') or ''}  {state.get('id', '')}")
    for role, state in info.get("processes", {}).items():
        reason = "" if state.get("last_exit") is None else f"  最近退出码 {state['last_exit']}"
        print(
            f"  {role}  PID {state.get('pid') or '已退出'}  第 {state['generation']} 次启动{reason}"
        )
    if "maintainer_last_seen" in info:
        print("上次确认维护服务", info.get("maintainer_last_seen") or "暂无记录")
    for item in info["queues"] or []:
        if item["name"] not in ("worker_media", "worker_main"):
            continue
        name = "媒体队列" if item["name"] == "worker_media" else "主队列"
        state = {
            "idle": "空闲",
            "stalled": "停滞",
            "progressing": "有进展",
            "processing": "处理中",
            "due": "有待处理任务",
        }.get(item["state"], item["state"])
        print(
            f"{name} {state}，到期 {item['value']}，执行中 {item['active']}，最近轮询 {item['last_poll_at'] or '暂无记录'}"
        )
    if info["queues"] is None:
        print("主队列与媒体队列暂无可核实的进度")
    for item in info["channels"] or []:
        print(
            f"渠道 {item['scope']} {'已启用' if item['enabled'] else '已停用'}，最近配置回执 {item['phase'] or '未确认'} {item['updated_at'] or ''}"
        )
    if update := info.get("update"):
        print(
            {"source": "源码更新", "image": "镜像更新"}.get(info.get("source"), "Git 更新"),
            update.get("state") or "未知",
            update.get("task_id") or "",
            update.get("reason") or "",
        )
    for key, label in (("active", "维护任务"), ("last", "上次任务")):
        if task := info.get(key):
            print(label, task["id"], task["action"], task["phase"], task["updated_at"] or "")


def recent_events(
    stack: Stack, after: int | None, limit: int, service: str | None = None
) -> list[dict]:
    # Only persisted diagnostic dimensions have a stable safe vocabulary.
    # Avoid message bodies, raw exception text and provider response bodies.
    roles = {"api": "'api'", "worker": "'worker'", None: "'api','worker'"}[service]
    query = f"""SELECT coalesce(json_agg(rows ORDER BY cursor),'[]') FROM (
        SELECT cursor,diag_time,payload->>'process' AS role,payload->>'domain' AS domain,
        payload->>'action' AS action,payload->>'stage' AS stage,payload->>'outcome' AS outcome,
        diag_operation AS operation
        FROM console_events WHERE diag_time IS NOT NULL AND payload->>'process' IN ({roles})
        {"" if after is None else "AND cursor>" + str(int(after))}
        ORDER BY cursor {"DESC" if after is None else "ASC"} LIMIT {int(limit)}
    ) rows"""
    events = json.loads(stack.run("exec", "-T", "db", *PSQL, query, timeout=8))
    for event in events:
        for key in ("domain", "action", "stage", "outcome", "operation"):
            if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", str(event.get(key) or "")):
                event[key] = "-"
    return events


def logs(stack: Stack, tail: int, follow: bool, service: str | None = None) -> None:
    if tail < 1:
        raise BackupError("显示的日志行数应大于零")
    if service == "db":
        group = stack.effective().group
        command = [*group.argv(), "logs", "--tail", str(tail)]
        if follow:
            command.append("--follow")
        subprocess.run([*command, "db"], check=True)
        return
    after = None
    while True:
        rows = recent_events(stack, after, tail, service)
        for event in rows:
            after = event["cursor"]
            print(
                *(
                    event[k]
                    for k in (
                        "diag_time",
                        "role",
                        "domain",
                        "action",
                        "stage",
                        "outcome",
                        "operation",
                    )
                ),
                flush=True,
            )
        if not follow:
            break
        if after is None or len(rows) < tail:
            time.sleep(1)


def worker_observed(stack: Stack, since: str) -> bool:
    moment = datetime.fromisoformat(since).astimezone(UTC).isoformat()
    query = f"""SELECT EXISTS(SELECT 1 FROM console_events WHERE diag_time>='{moment}'::timestamptz
      AND payload->>'process'='worker' AND payload->>'action'='worker' AND payload->>'domain'='service'
      AND ((payload->>'stage'='startup' AND payload->>'outcome'='started') OR
           (payload->>'stage'='main_poll' AND payload->>'outcome'='running')))"""
    return stack.run("exec", "-T", "db", *PSQL, query, timeout=5).strip() == "t"


def get_roles(stack: Stack, names: tuple[str, ...]) -> dict[str, dict]:
    found = {}
    for name in names:
        ids = stack.run("ps", "-a", "-q", name).split()
        if len(ids) != 1:
            raise BackupError(f"无法确认唯一的 {name} 服务")
        found[name] = inspect_container(ids[0])
    return found


def _worker_replaced(worker: dict, generation: int, started_at: str) -> bool:
    if worker["generation"] > generation:
        return True
    # Container restarts also restart PID 1 and reset its generation counter.
    return bool(started_at) and datetime.fromisoformat(worker["started_at"]) > datetime.fromisoformat(started_at)


def _restart_worker(journal: Journal, container: str) -> None:
    task = journal.record
    worker = role_state(container)["worker"]
    before = task["generation"]
    started = task.get("worker_started_at", "")
    if _worker_replaced(worker, before, started) or worker.get("stopping"):
        return
    if task["phase"] == "preparing":
        journal.save("restarting_worker", opened=True)
    if "restart_task" in worker:
        if worker["restart_task"] != task["id"]:
            docker(
                "exec", container, "python", "-I", "-S", "-B", LAUNCHER + "/processes.py",
                "restart-worker", task["id"], str(before), worker["started_at"],
            )
    elif not task.get("signal_sent"):
        # A running installation can still use the legacy signal-only launcher.
        docker("kill", "--signal", "USR1", container)
        journal.save("restarting_worker", signal_sent=True)


def expect_launch(
    stack: Stack, names: tuple[str, ...], *, worker_only: bool = False, before: int = 0,
    started_before: str = "",
) -> None:
    live = stack.running(names)
    if "app" in names:
        processes = role_state(live["app"]["Id"])
        worker = processes["worker"]
        if (
            not worker.get("pid") or worker.get("stopping")
            or not _worker_replaced(worker, before, started_before)
        ):
            raise BackupError("等待新 Worker 进程")
        started = worker["started_at"]
    else:
        started = live["worker"]["State"]["StartedAt"]
    if not worker_only:
        stack.run("exec", "-T", names[0], "python", "-I", "-S", "-c", READY, timeout=6)
    if not worker_observed(stack, started):
        raise BackupError("等待本次 Worker 启动记录")


def lifecycle(
    stack: Stack, action: str, *, worker_only: bool = False, resume: str | None = None
) -> dict:
    env, project = stack.group.env_file, stack.group.project
    with stack.locked():
        journal = Journal(env)
        record = read_runtime(env, project)
        stranded = journal.inspect() if action == "start" and not resume else {}
        if resume:
            task = journal.resume(project, action, resume)
            worker_only = task["worker_only"]
        elif stranded.get("action") == "restart" and stranded.get("phase") == "starting":
            # Older installations could leave an application restart waiting
            # for a stopped database. Only an explicit start brings it online.
            task = journal.resume(project, "restart", stranded["id"])
        else:
            journal.require_idle()
        stack = stack.effective()
        layout = record.get("layout", "split")
        names = app_services(layout)
        if worker_only and layout == "split":
            names = ("worker",)
        found = get_roles(stack, ("db", *names))
        for name, item in found.items():
            key = "db-data" if name == "db" else "app-data"
            if (
                record.get("volumes")
                and mount(item, DB_PATH if name == "db" else "/data").get("Name")
                != record["volumes"][key]
            ):
                raise BackupError("服务使用的数据卷与部署记录不一致")
            if (
                name != "db"
                and record.get("generation")
                and item["Config"]["Labels"].get("local.ling.generation") != record["generation"]
            ):
                raise BackupError("业务容器不属于当前布局")
        if action == "restart":
            # Restart only touches the application. Check its prerequisite
            # before acquiring a persistent task or stopping a healthy role.
            if not found.pop("db")["State"]["Running"]:
                raise BackupError("数据库已停止，请用 ling start 启动整站")
            try:
                stack.run("exec", "-T", "db", *PSQL, "SELECT true", timeout=5)
            except BackupError as exc:
                raise BackupError("数据库暂不可用，请核对数据库后再重启应用") from exc
        ids = {k: v["Id"] for k, v in found.items()}
        if stranded:
            if found["db"]["State"]["Running"]:
                journal.require_idle()
            expected = ("worker",) if task["worker_only"] and layout == "split" else names
            if task["containers"] != {name: ids[name] for name in expected}:
                raise BackupError("任务涉及的容器已经变化")
            journal.save("starting", action="start", worker_only=False, containers=ids)
        elif not resume:
            if worker_only and layout == "combined" and not found["app"]["State"]["Running"]:
                raise BackupError("应用容器未运行，请先启动应用")
            previous = (
                role_state(ids["app"])["worker"] if worker_only and layout == "combined" else {}
            )
            journal.begin(
                project,
                action,
                uuid4().hex,
                worker_only=worker_only,
                containers=ids,
                generation=previous.get("generation", 0),
                worker_started_at=previous.get("started_at", ""),
            )
        task = journal.record
        if task["containers"] != ids:
            raise BackupError("任务涉及的容器已经变化")
        if worker_only and layout == "combined":
            _restart_worker(journal, ids["app"])
            wait_for(
                lambda: expect_launch(
                    stack, names, worker_only=True, before=task["generation"],
                    started_before=task.get("worker_started_at", ""),
                ),
                "后台重启未确认，请核对进程和原任务",
                seconds=120,
            )
        else:
            if action in ("stop", "restart") and not task["opened"]:
                journal.save("stopping")
                if not worker_only:
                    layout_permit(record, "closed")
                stack.pause(found)
                if action == "stop" and found["db"]["State"]["Running"]:
                    docker("stop", "--timeout", "60", ids["db"], timeout=80)
            if action == "start":
                if not found["db"]["State"]["Running"]:
                    docker("start", ids["db"], timeout=45)
                wait_for(lambda: stack.migration(), "数据库未就绪")
            if action != "stop":
                journal.save("starting", opened=True)
                if not worker_only:
                    layout_permit(record, "open")
                docker("start", *(ids[name] for name in names), timeout=75)
                wait_for(
                    lambda: expect_launch(stack, names, worker_only=worker_only),
                    "等待业务进程启动超时",
                    seconds=120,
                )
        journal.finish()
        return dict(id=task["id"], phase=task["phase"], action=action, services=names)
