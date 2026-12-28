"""Generate a deployment from the installed Compose model, keeping its project and volumes."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import time
import tomllib
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import uuid4

from deploy.backup import portable
from deploy.backup.restore_full import (
    DB_PATH,
    Stack,
    database_guard,
    docker,
    inspect_container,
    local_image_id,
    mount,
    running_version,
    verify_deployment,
    verify_rollback_target,
    volume_identity,
    wait_for,
)
from deploy.cli.ling import ComposeGroup
from deploy.maintenance import legacy
from deploy.maintenance.installation import inputs_digest, read_runtime, runtime_file
from deploy.maintenance.journal import Journal

from ling.backup_restore import BackupError
from ling.updates import protocol

HERE = Path(__file__).resolve().parent
CHANNEL = "/run/ling-update/"
STATE = "/run/ling-state"
LAUNCHER = "/run/ling-process"
SUPERVISOR = ["python", "-I", "-S", "-B", LAUNCHER + "/processes.py", "supervise"]
ROLE = ["python", "-I", "-B", LAUNCHER + "/processes.py", "role"]
SOCKET = Path("/var/run/docker.sock")


def atomic_config(path: Path, value: dict) -> None:
    """Compose models can exceed the 16 KiB limit on public status messages."""
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(value, tmp, ensure_ascii=False, sort_keys=True)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def load_git(path: Path, stack: Stack) -> dict[str, Any]:
    config = tomllib.loads(path.read_text())
    env = stack.group.env_file
    if (
        config.get("project") != stack.group.project
        or Path(config["env_file"]).resolve() != env
        or Path(config["install_lock"]).resolve() != env.parent / ".ling-install.lock"
    ):
        raise BackupError("Git 执行器和应用必须指向同一项目、配置和安装锁")
    return config


def app_services(layout: str) -> tuple[str, ...]:
    return ("app",) if layout == "combined" else ("api", "worker")


def role_state(container: str) -> dict[str, Any]:
    return json.loads(docker("exec", container, "cat", STATE + "/state.json", timeout=5))["roles"]


def layout_permit(
    record: dict, mode: str, *, guard: dict | None = None, commit: str | None = None
) -> None:
    if not record.get("launcher"):
        return
    guard = guard or record["guard"]
    data = {k: record[k] for k in ("project", "layout", "generation", "volumes")}
    data.update(
        mode=mode,
        cluster=guard["cluster"],
        schema=guard["schema"],
        commit=commit if commit is not None else record["commit"],
    )
    protocol.atomic_write_json(Path(record["launcher"]) / "active.json", data, mode=0o644)


def channel_paths(service: dict) -> tuple[Path, Path]:
    locations = []
    for name in ("requests", "status"):
        item = next((i for i in service.get("volumes", []) if i["target"] == CHANNEL + name), {})
        if item.get("type") != "bind" or bool(item.get("read_only")) != (name == "status"):
            raise BackupError("需要只读状态目录和可写请求目录")
        locations.append(Path(item["source"]))
    return locations[0], locations[1]


def prepare_channel(api: dict, env: Path, *, enabled: bool) -> tuple[Path, Path]:
    requests, status = channel_paths(api)
    # Old source installs with maintenance disabled let Docker create both
    # empty bind mounts as root:root. Don't chown a user's existing channel.
    empty = all(p.is_dir() and not any(p.iterdir()) for p in (requests, status))
    if (
        not enabled
        and empty
        and any(
            not os.access(p, os.W_OK | os.X_OK)
            or p.stat().st_gid == 0
            or not p.stat().st_mode & (stat.S_IWGRP if p == requests else stat.S_IRGRP)
            for p in (requests, status)
        )
    ):
        parent = env.parent / ".ling-channel"
        parent.mkdir(mode=0o700, exist_ok=True)
        requests, status = parent / "requests", parent / "status"
        for path, mode in ((requests, 0o2770), (status, 0o2750)):
            if not path.exists():
                path.mkdir()
                if not path.stat().st_gid:
                    os.chown(path, -1, 10002)
                path.chmod(mode)
        for item in api["volumes"]:
            if item["target"] == CHANNEL + "requests":
                item["source"] = str(requests)
            if item["target"] == CHANNEL + "status":
                item["source"] = str(status)
    return requests, status


def checked_image(reference: str) -> str:
    image = local_image_id(reference)
    if not image:
        raise BackupError("本地没有指定的维护镜像，请先构建或拉取该版本")
    result = docker(
        "run",
        "--rm",
        "--pull",
        "never",
        "--read-only",
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        image,
        "check",
        timeout=45,
    )
    if result.strip() != "LING_MAINTAINER_READY 1":
        raise BackupError("维护镜像未通过离线试启动")
    # Keep a content-specific reference. Rebuilding the human-facing tag
    # must not garbage-collect the only offline repair image after removal.
    docker("image", "tag", image, "ling-maintainer:" + image.split(":", 1)[1])
    return image


def maintainer_spec(record: dict, app: dict, git: dict, socket: Path = SOCKET) -> dict:
    env = Path(record["env"])
    roots = {env.parent, Path(record["requests"]), Path(record["status"])}
    readonly = set()
    if git:
        roots.add(Path(git["root"]))
        if git.get("backup_dir"):
            roots.add(Path(git["backup_dir"]))
        readonly.add(Path(record["git_config"]))
        if str(git.get("repository", "")).startswith("/"):
            readonly.add(Path(git["repository"]))
    for v in app.get("volumes", []):
        if v.get("type") == "bind" and v["target"] == "/app/web":
            readonly.add(Path(v["source"]))
    roots = {r.resolve() for r in roots}
    if Path("/") in roots or not stat.S_ISSOCK(socket.stat().st_mode):
        raise BackupError("安装目录或 Docker socket 路径无效")
    mounts = [f"{socket}:/var/run/docker.sock"]
    for folder in sorted(roots):
        if not any(folder != p and folder.is_relative_to(p) for p in roots):
            if not folder.is_dir():
                raise BackupError("维护目录不存在，请先核对部署路径")
            mounts.append(f"{folder}:{folder}")
    for path in sorted(readonly):
        if not any(path.resolve().is_relative_to(r) for r in roots):
            mounts.append(f"{path}:{path}:ro")
    # The host CLI owns the private journal and launcher in the installation
    # directory. Legacy root installs gave only .env and updater/ to uid 10002.
    # They must remain private and accessible to their original owner on failure.
    owner = env.parent.stat()
    channel = [env.stat(), Path(record["requests"]).stat(), Path(record["status"]).stat()]
    mixed_root = owner.st_uid == 0 and any(item.st_uid != 0 for item in channel)
    groups = {
        socket.stat().st_gid,
        Path(record["requests"]).stat().st_gid,
        Path(record["status"]).stat().st_gid,
    }
    return dict(
        image=record["maintainer"],
        user=f"{owner.st_uid}:{channel[0].st_gid}",
        **({"cap_add": ["DAC_OVERRIDE", "FOWNER"]} if mixed_root else {}),
        group_add=list(map(str, sorted(groups))),
        read_only=True,
        tmpfs=["/tmp:mode=1777"],
        security_opt=["no-new-privileges:true"],
        cap_drop=["ALL"],
        restart="unless-stopped",
        labels={"local.ling.maintenance": str(env), "local.ling.generation": record["generation"]},
        networks=list(app["networks"]),
        volumes=mounts,
        stop_grace_period="75s",
        command=["serve", str(env), record["project"], record["generation"]],
        healthcheck=dict(
            test=[
                "CMD",
                "python3",
                "-B",
                "-m",
                "deploy.maintenance.service",
                "health",
                str(env),
                record["generation"],
            ],
            interval="10s",
            timeout="5s",
            retries=3,
            start_period="10s",
        ),
        logging=app.get(
            "logging", {"driver": "json-file", "options": {"max-size": "50m", "max-file": "3"}}
        ),
    )


def model(stack: Stack) -> dict[str, Any]:
    # Keep Compose expressions for settings and ports so later edits and
    # image upgrades work. Resolve relative mount paths at their original file.
    raw = json.loads(
        stack.run("config", "--no-interpolate", "--no-env-resolution", "--format", "json")
    )
    effective = stack.config()
    for name, service in raw["services"].items():
        actual = effective["services"][name]
        for key in ("environment", "labels"):
            if isinstance(service.get(key), list):
                service[key] = {
                    k: v if sep else None
                    for k, sep, v in (line.partition("=") for line in service[key])
                }
        if (
            name in ("api", "worker", "app", "db")
            and actual.get("deploy", {}).get("replicas", 1) != 1
        ):
            raise BackupError("合并布局仅适用于单副本")
        if "volumes" in actual:
            service["volumes"] = actual["volumes"]
        if "group_add" in actual:
            service["group_add"] = actual["group_add"]
        if "build" in service:
            del service["build"]
    return {k: v for k, v in raw.items() if not k.startswith("x-")}


def apply_active_model(template: dict, active: dict) -> None:
    """Only role-specific settings come from the old split template.

    A restore may have replaced *both* volumes, their database settings, the
    program and the web mount. Never re-select those from the first install.
    """
    template["volumes"] = active["volumes"]
    template["services"]["db"] = active["services"]["db"]
    live = active["services"]
    for role in ("api", "worker"):
        source = live.get("app") or live[role]
        target = template["services"][role]
        target["image"] = source["image"]
        for destination in ("/app", "/run/ling-boot", "/app/web"):
            if role == "worker" and destination == "/app/web":
                continue
            current = next(
                (m for m in source.get("volumes", []) if m["target"] == destination), None
            )
            if current:
                mounts = target.setdefault("volumes", [])
                mounts[:] = [m for m in mounts if m["target"] != destination] + [current]


def make_application(data: dict, record: dict) -> None:
    services = data["services"]
    api = services["api"]
    worker = services["worker"]
    if record["layout"] == "combined":
        services.pop("worker")
        services["app"] = services.pop("api")
        if any(
            v["target"] not in {"/data", "/app", "/run/ling-boot"} and v not in api["volumes"]
            for v in worker.get("volumes", [])
        ):
            raise BackupError("Worker 有单独的额外挂载，请保留分离布局并核对挂载")
        env = api["environment"]
        work = worker.get("environment", {})
        if "LING_WORK_RUNNER_DIR" in work:
            env["LING_WORK_RUNNER_DIR"] = work["LING_WORK_RUNNER_DIR"]
        api.pop("container_name", None)
        api.pop("group_add", None)
        api.pop("deploy", None)
        api["healthcheck"] = dict(
            test=[
                "CMD",
                "python",
                "-I",
                "-S",
                "-c",
                "import urllib.request; urllib.request.urlopen('http://127.0.0.1:6520/readyz', timeout=3).close()",
            ],
            interval="10s",
            timeout="5s",
            retries=10,
            start_period="20s",
        )
        groups = {Path(record["requests"]).stat().st_gid, Path(record["status"]).stat().st_gid} - {
            0
        }
        # Independent parent traversal prevents accidental access even on
        # older installations whose leaf directories used the business UID.
        gate = 10002
        env["LING_PROCESS_API_GROUPS"] = ",".join(map(str, sorted(groups | {gate})))
        api.update(
            user="0:0",
            cap_drop=["ALL"],
            cap_add=["SETUID", "SETGID", "KILL"],
            entrypoint=SUPERVISOR,
            command=[],
            read_only=True,
            security_opt=["no-new-privileges:true"],
            stop_grace_period="75s",
            restart="unless-stopped",
        )
        api["tmpfs"] = list(
            dict.fromkeys(
                [
                    *api.get("tmpfs", []),
                    "/tmp",
                    f"{STATE}:mode=0700,uid=0,gid=0",
                    f"/run/ling-update:mode=0710,uid=0,gid={gate}",
                ]
            )
        )
    else:
        for name in ("api", "worker"):
            services[name].update(entrypoint=ROLE, command=[name], stop_grace_period="75s")
        groups = {str(Path(record[k]).stat().st_gid) for k in ("requests", "status")} - {"0"}
        # Older templates kept the expression even though the actual channel
        # GID is already present. Compose rejects duplicates after expansion.
        extra = {
            str(g)
            for g in api.get("group_add", [])
            if not str(g).startswith("${LING_UPDATE_SHARED_GID:")
        }
        api["group_add"] = sorted(extra | groups)
    for role in app_services(record["layout"]):
        service = services[role]
        service.setdefault("labels", {}).update({"local.ling.generation": record["generation"]})
        service.setdefault("environment", {}).update(
            LING_PROCESS_GENERATION=record["generation"],
            LING_PROCESS_PROJECT=record["project"],
            LING_PROCESS_LAYOUT=record["layout"],
            LING_PROCESS_SOURCE=record["source"],
        )
        if role != "worker":
            service["environment"]["LING_RUN_MIGRATIONS"] = "" if record["source"] == "git" else "0"
        service["volumes"].append(
            {
                "type": "bind",
                "source": record["launcher"],
                "target": LAUNCHER,
                "read_only": True,
                "bind": {"create_host_path": False},
            }
        )
        if any(
            v["target"] == "/var/run/docker.sock" or v.get("source") == str(SOCKET)
            for v in service["volumes"]
        ):
            raise BackupError("业务容器不能挂载 Docker socket")


def inspect_layout(stack: Stack, containers: dict[str, Any]) -> dict:
    source_layout = "combined" if "app" in containers else "split"
    app = app_services(source_layout)[0]
    api = containers[app]
    worker = containers.get("worker", api)
    pg = containers["db"]
    if not api["State"]["Running"] or not pg["State"]["Running"]:
        raise BackupError("请先启动当前应用和数据库，以便核对同版本切换")
    verify_rollback_target(stack, containers)
    version = running_version(stack, app)
    pg_volume = mount(pg, DB_PATH).get("Name")
    app_volume = mount(api, "/data").get("Name")
    if not pg_volume or not app_volume or mount(worker, "/data").get("Name") != app_volume:
        raise BackupError("无法确认业务和数据库的原卷")
    git = portable.read_only_mount(api, "/app")
    if git != portable.read_only_mount(worker, "/app"):
        raise BackupError("API 与 Worker 使用不同的 Git 快照")
    if worker["Image"] != api["Image"] and (
        not version["commit"]
        or not worker["State"]["Running"]
        or running_version(stack, "worker") != version
    ):
        raise BackupError("API 和 Worker 版本不一致，保留当前布局")
    if git:
        private = git.parent.parent
        portable.check_snapshot(
            git, version["commit"], (private / (version["commit"] + ".sha256")).read_text().strip()
        )
        if os.path.lexists(private / "transition.json"):
            raise BackupError("请先完成原 Git 升级任务")
    source = "git" if git else "source" if portable.read_only_mount(api, "/app/web") else "image"
    guard = database_guard(pg["Id"], stack.migration(), bool(git))
    if git:
        allowed = protocol.read_json_file(private / "startup" / "permit.json") or {}
        if (
            allowed.get("mode") != "open"
            or allowed.get("commit") != version["commit"]
            or any(allowed.get(k) != v for k, v in guard.items())
        ):
            raise BackupError("请先在分离布局完成 Git 升级接入")
    return dict(
        **version,
        source=source,
        git_root=str(git.parent.parent) if git else "",
        volumes={"app-data": app_volume, "db-data": pg_volume},
        guard=guard,
        app_image=api["Image"],
        database=pg["Id"],
        migration=guard["schema"],
    )


def render(
    stack: Stack,
    layout: str,
    image: str,
    task: str,
    git_path: Path | None,
    previous: dict,
    *,
    enable_source_updates: bool = False,
) -> tuple[Stack, dict]:
    env = stack.group.env_file
    root = env.parent / ".ling-layouts" / task
    launcher = root / "launcher"
    if layout not in ("combined", "split"):
        raise BackupError("不支持的布局")
    live = stack.deployed()
    observed = inspect_layout(stack, live)
    if previous.get("git_config"):
        git_path = Path(previous["git_config"])
    git = load_git(git_path, stack) if git_path else {}
    if git and git["root"] != observed["git_root"]:
        raise BackupError("Git 执行器与程序挂载目录不一致")
    original_files = previous.get("original_files", list(map(str, stack.group.files)))
    if previous.get("split_template"):
        data = json.loads(Path(previous["split_template"]).read_bytes())
    else:
        original = Stack(ComposeGroup(stack.group.project, tuple(map(Path, original_files)), env))
        data = model(original)
    if previous.get("maintainer"):
        apply_active_model(data, model(stack))
    if observed["source"] == "git":
        # Reconstruct both roles from the live snapshot when switching back.
        for role in ("api", "worker"):
            service = data["services"][role]
            service["image"] = observed["app_image"]
            service["working_dir"] = "/app"
            service.setdefault("environment", {}).update(
                LING_COMMIT=observed["commit"],
                PYTHONPATH="/app/src:/app",
                LING_APP_IMAGE="",
                LING_RUN_MIGRATIONS="",
            )
            service.setdefault("labels", {})["local.ling.source.commit"] = observed["commit"]
            for m in service["volumes"]:
                if m["target"] == "/app":
                    m["source"] = str(Path(observed["git_root"]) / "releases" / observed["commit"])
    api = data["services"]["api"]
    active_env = stack.config()["services"]["app" if "app" in live else "api"]["environment"]
    requests, status = prepare_channel(
        api,
        env,
        enabled=bool(observed["source"] == "git" or active_env.get("LING_UPDATE_ENABLED") == "1"),
    )
    if enable_source_updates:
        if observed["source"] != "source":
            raise BackupError("仅源码首装可在此启用发布更新")
        api.setdefault("environment", {})["LING_UPDATE_ENABLED"] = "1"
    root.mkdir(parents=True, mode=0o700)
    template = root / "split.json"
    atomic_config(template, data)
    launcher.mkdir(mode=0o755)
    for name in ("processes.py",):
        shutil.copyfile(HERE / name, launcher / name)
        (launcher / name).chmod(0o644)
    launcher.chmod(0o755)
    record = dict(
        **observed,
        project=stack.group.project,
        env=str(env),
        generation=task,
        layout=layout,
        files=[str(root / "compose.json"), str(root / "maintenance.json")],
        original_files=original_files,
        release_tag=previous.get("release_tag"),
        split_template=str(template),
        launcher=str(launcher),
        maintainer=image,
        requests=str(requests),
        status=str(status),
        git_config=str(git_path) if git_path else "",
        update_enabled=enable_source_updates or active_env.get("LING_UPDATE_ENABLED") == "1",
    )
    make_application(data, record)
    extra = {
        "services": {"maintainer": maintainer_spec(record, api, git)},
        "networks": data["networks"],
    }
    files = tuple(map(Path, record["files"]))
    atomic_config(files[0], data)
    atomic_config(files[1], extra)
    result = Stack(ComposeGroup(record["project"], files, env))
    resolved = result.config()
    for name in app_services(layout):
        item = resolved["services"][name]
        if local_image_id(item["image"]) != observed["app_image"]:
            raise BackupError("布局切换不能更换应用镜像")
        if name != "worker" and item.get("ports") != stack.config()["services"][
            "app" if "app" in live else "api"
        ].get("ports"):
            raise BackupError("布局切换不能改变端口")
    if any(resolved["volumes"][key]["name"] != value for key, value in record["volumes"].items()):
        raise BackupError("布局切换不能更换数据卷")
    layout_permit(record, "check")
    return result, record


def start_services(stack: Stack, *names: str, force: bool = False) -> None:
    stack.run(
        "up",
        "-d",
        "--pull",
        "never",
        "--no-build",
        "--no-deps",
        *(["--force-recreate"] if force else []),
        *names,
        timeout=180,
    )


def verify_maintenance(stack: Stack, record: dict) -> None:
    live = stack.running(("maintainer",))["maintainer"]
    marker = stack.group.env_file.parent / ".ling-maintainer.json"
    data = protocol.read_json_file(marker) or {}
    if (
        live["Image"] != record["maintainer"]
        or data.get("generation") != record["generation"]
        or marker.stat().st_mtime < time.time() - 15
    ):
        raise BackupError("维护程序尚未就绪")


def wait_owner(stack: Stack, record: dict) -> None:
    wait_for(lambda: verify_maintenance(stack, record), "维护容器未接管任务", seconds=40)


def checked(stack: Stack, record: dict) -> None:
    services = app_services(record["layout"])
    apps = stack.running(services)
    for name, live in apps.items():
        volume = record["volumes"]["app-data"]
        if (
            volume_identity(live, name) != (record["app_image"], volume)
            or live["Config"]["Labels"].get("local.ling.generation") != record["generation"]
        ):
            raise BackupError("候选应用与已确认的镜像或卷不一致")
        logs = docker("logs", live["Id"], timeout=5).splitlines()
        roles = ("api", "worker") if name == "app" else (name,)
        if not all(f"LING_LAYOUT_CHECKED {r} {record['generation']}" in logs for r in roles):
            raise BackupError("候选进程尚未完成启动检查")


def require_roles(stack: Stack, record: dict) -> None:
    from deploy.maintenance.operations import worker_observed

    roles = app_services(record["layout"])
    apps = stack.running(roles)
    if roles == ("app",):
        states = role_state(apps["app"]["Id"])
        if not all(
            states.get(r, {}).get("pid") and not states[r].get("stopping")
            for r in ("api", "worker")
        ):
            raise BackupError("应用进程尚未就绪")
        started = states["worker"]["started_at"]
    else:
        started = apps["worker"]["State"]["StartedAt"]
    if not worker_observed(stack, started):
        raise BackupError("等待本次 Worker 启动记录")
    for name, live in apps.items():
        if live["State"].get("Health", {}).get("Status", "healthy") != "healthy":
            raise BackupError(f"{name} 尚未就绪")


def check_database(stack: Stack, record: dict) -> None:
    db = stack.running(("db",))["db"]
    if (
        db["Id"] != record["database"]
        or mount(db, DB_PATH).get("Name") != record["volumes"]["db-data"]
        or database_guard(db["Id"], record["migration"], record["source"] == "git")
        != record["guard"]
    ):
        raise BackupError("数据库容器、卷或结构与切换前不一致")


def old_stack(env: Path, task: dict) -> Stack:
    return Stack(ComposeGroup(task["project"], tuple(map(Path, task["old_files"])), env))


def target_stack(env: Path, record: dict) -> Stack:
    return Stack(ComposeGroup(record["project"], tuple(map(Path, record["files"])), env))


def retire(stack: Stack, task: dict) -> None:
    for name, identifier in task["old_writers"].items():
        ids = stack.run("ps", "-a", "-q", name).split()
        if not ids:
            continue
        if len(ids) != 1:
            raise BackupError("旧布局的业务容器数量已变化")
        old = inspect_container(ids[0])
        if old["Id"] != identifier or old["State"]["Running"]:
            raise BackupError("旧写入者仍在运行或归属已变")
        docker("container", "rm", identifier, timeout=30)


def open_layout(env: Path, journal: Journal) -> dict:
    task = journal.record
    record = task["target"]
    stack = target_stack(env, record)
    if inputs_digest((*stack.group.files, env)) != task["inputs"]:
        raise BackupError("布局配置发生变化，请核对原任务")
    check_database(stack, record)
    if not task["opened"]:
        checked(stack, record)
        journal.save("retiring")
        retire(old_stack(env, task), task)
        legacy.retire_owner(task)
        journal.save("opening", opened=True)
    layout_permit(record, "open")
    if len(
        stack.run("ps", "--status", "running", "-q", *app_services(record["layout"])).split()
    ) != len(app_services(record["layout"])):
        start_services(stack, *app_services(record["layout"]))
    verify_deployment(stack, record, app_services(record["layout"])[0])
    wait_for(lambda: require_roles(stack, record), "业务进程未通过启动检查")
    wait_owner(stack, record)
    check_database(stack, record)
    journal.finish()
    return {
        k: record[k]
        for k in ("project", "layout", "version", "commit", "migration", "volumes", "generation")
    }


def cancel_layout(env: Path, journal: Journal) -> None:
    task = journal.record
    if task.get("opened") or task["phase"] == "retiring":
        raise BackupError("候选可能已开放，请继续原任务")
    old = old_stack(env, task)
    previous = task["previous"]
    record = task["target"]
    target = target_stack(env, record)
    # Only remove this generation's *unopened* candidates. Never run down
    # on the project, as that could remove the database or a newer service.
    layout_permit(record, "closed")
    for name in (*app_services(record["layout"]), "maintainer"):
        for cid in target.run("ps", "-a", "-q", name).split():
            candidate = inspect_container(cid)
            if candidate["Config"]["Labels"].get("local.ling.generation") == record["generation"]:
                docker("container", "rm", "-f", candidate["Id"], timeout=45)
    check_database(old, record)
    for identifier in task["old_writers"].values():
        if inspect_container(identifier)["Id"] != identifier:
            raise BackupError("找不到原写入者，保留切换现场")
    if previous:
        protocol.atomic_write_json(runtime_file(env), previous, mode=0o600)
        layout_permit(previous, "open")
        if previous.get("maintainer"):
            start_services(old, "maintainer")
    else:
        runtime_file(env).unlink(missing_ok=True)
    if task["restart"]:
        docker("start", *task["restart"], timeout=120)
    if task.get("legacy_owner", {}).get("running"):
        docker("start", task["legacy_owner"]["id"], timeout=90)
    journal.finish("returned")


def resume_layout(stack: Stack, task_id: str) -> dict:
    env = stack.group.env_file
    with stack.locked():
        journal = Journal(env)
        task = journal.resume(stack.group.project, "layout", task_id)
        if task["opened"] or task["phase"] in ("checked", "retiring"):
            return open_layout(env, journal)
        cancel_layout(env, journal)
        return {"phase": "returned", "id": task_id}


def switch_layout(
    stack: Stack,
    layout: str,
    *,
    maintainer: str = "",
    git_path: Path | None = None,
    enable_source_updates: bool = False,
) -> dict:
    env = stack.group.env_file
    project = stack.group.project
    with stack.locked():
        journal = Journal(env)
        journal.require_idle()
        previous = read_runtime(env, project)
        if previous.get("layout", "split") == layout and previous.get("maintainer"):
            return {"project": project, "layout": layout, "phase": "unchanged"}
        if not previous.get("maintainer") and layout == "split":
            raise BackupError("当前已经是分离布局")
        image = checked_image(maintainer or previous.get("maintainer", ""))
        if previous:
            stack = stack.effective()
        else:
            if git_path:
                config = load_git(git_path, stack)
                private = Path(config["root"])
                deployment = protocol.read_json_file(private / "deployment.json") or {}
                overlay = private / (deployment.get("current", "") + ".compose.json")
                files = tuple(map(Path, config["compose_files"]))
                if overlay.is_file() and overlay not in files:
                    files = (*files, overlay)
                stack = Stack(ComposeGroup(project, files, env))
        task = uuid4().hex
        target, record = render(
            stack,
            layout,
            image,
            task,
            git_path,
            previous,
            enable_source_updates=enable_source_updates,
        )
        owner = {}
        if not previous.get("maintainer"):
            legacy.idle(record)
            if record["source"] == "image":
                owner = legacy.image_owner(record)
        containers = stack.deployed()
        if previous.get("maintainer") and "maintainer" not in containers:
            ids = stack.run("ps", "-q", "maintainer").split()
            if ids:
                containers["maintainer"] = inspect_container(ids[0])
        writers = {k: v["Id"] for k, v in containers.items() if k in ("api", "worker", "app")}
        if set(writers) & set(app_services(layout)):
            raise BackupError("当前布局与安装记录不一致")
        journal.begin(
            project,
            "layout",
            task,
            target=record,
            previous=previous,
            inputs=inputs_digest((*target.group.files, env)),
            old_files=list(map(str, stack.group.files)),
            old_writers=writers,
            legacy_owner=owner,
            restart=[id for role, id in writers.items() if containers[role]["State"]["Running"]],
        )
        try:
            journal.save("handoff")
            if owner.get("running"):
                docker("stop", "--timeout", "75", owner["id"], timeout=90)
                legacy.idle(record)
            if "maintainer" in containers and containers["maintainer"]["State"]["Running"]:
                stack.run("stop", "--timeout", "75", "maintainer", timeout=90)
            with ExitStack() as locks:
                for lock in (
                    env.parent / ".ling-maintainer.lock",
                    Path(record["requests"]) / "backup-restore" / ".worker.lock",
                    Path(record["git_root"]) / "executor.lock" if record["git_root"] else None,
                ):
                    if lock and lock.parent.is_dir():
                        locks.enter_context(protocol.FileLock(lock, blocking=False))
                if record["git_root"] and os.path.lexists(
                    Path(record["git_root"]) / "transition.json"
                ):
                    raise BackupError("请先完成原 Git 升级任务")
                protocol.atomic_write_json(runtime_file(env), record, mode=0o600)
            start_services(target, "maintainer")
            wait_owner(target, record)
            check_database(stack, record)
            journal.save("stopping")
            layout_permit(previous, "closed")
            stack.pause(containers)
            legacy.prepare_channel_lock(record)
            journal.save("checking")
            start_services(target, *app_services(layout))
            wait_for(lambda: checked(target, record), "候选应用启动预检失败", seconds=45)
            journal.save("checked")
            return open_layout(env, journal)
        except (Exception, KeyboardInterrupt):
            if not journal.record["opened"] and journal.record["phase"] != "retiring":
                cancel_layout(env, journal)
            elif journal.record["opened"]:
                journal.save("held")
            raise
