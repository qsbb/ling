#!/usr/bin/env python3
"""Create and recover complete snapshots of the standard Ling Compose stack."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from deploy.backup import current, portable, qq_privacy  # noqa: E402
from deploy.cli.ling import (  # noqa: E402
    CONTAINER_VERSION_PROBE,
    ComposeGroup,
    InstallLock,
    LingError,
)
from deploy.maintenance.installation import (  # noqa: E402
    inputs_digest,
    read_runtime,
    runtime_file,
    save_runtime,
)
from deploy.maintenance.journal import Journal, digest_file  # noqa: E402
from deploy.update import git_backup, git_schema, git_source  # noqa: E402

from ling.backup_restore import (  # noqa: E402
    FORMAT,
    PORTABLE,
    SERVICES,
    SUFFIX,
    BackupError,
    archive_identity,
    backup_details,
    file_digest,
    read_manifest,
)
from ling.updates import protocol  # noqa: E402

DB_PATH = "/var/lib/postgresql/data"
RELEASE_REF = re.compile(r"ghcr\.io/qsbb/ling-api@sha256:[a-f0-9]{64}")
SETTINGS_KEY = re.compile(r"(?:LING_[A-Z0-9_]+|POSTGRES_PASSWORD|PGDATA)")
HOST_SETTINGS = {
    "LING_APP_IMAGE",
    "LING_BACKUP_DIR",
    "LING_DATABASE_URL",
    "LING_DATA_DIR",
    "LING_ENV",
    "LING_PORT",
    "LING_PROJECT_ROOT",
    "LING_RUN_MIGRATIONS",
    "LING_WEB_DIST",
    "LING_WEB_DIST_HOST",
    "LING_COMMIT",
    "LING_POSTGRES_IMAGE",
    "LING_POSTGRES_DATA_DIR",
}
READY = (
    "import urllib.request; "
    "urllib.request.urlopen('http://127.0.0.1:6520/readyz', timeout=3).close()"
)
UNPACK = (
    # tarfile's data filter discards directory permissions. Keep the private
    # socket directory owner-only, otherwise OneBot cannot bind after restore.
    "import os,sys,tarfile; os.umask(0o077); "
    "archive=tarfile.open(fileobj=sys.stdin.buffer, mode='r|*'); "
    "archive.extractall('/data', filter='data')"
)


def docker(
    *args: str,
    source: Path | None = None,
    output: Path | None = None,
    values: dict[str, str] | None = None,
    timeout: int | None = None,
) -> str:
    """Stream large payloads and report the failed operation without dumping its input."""
    command = ["docker", *args]
    env = {
        k: v
        for k, v in os.environ.items()
        if not (k.startswith(("LING_", "POSTGRES_", "COMPOSE_")) or k == "PGDATA")
    }
    if values:
        env.update(values)
    with (
        source.open("rb") if source else open(os.devnull, "rb") as stdin,
        output.open("wb") if output else open(os.devnull, "wb") as stdout,
    ):
        result = subprocess.run(
            command,
            stdin=stdin,
            stdout=stdout if output else subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=timeout,
            check=False,
        )
    if result.returncode:
        operation = (
            " ".join(args[:2]) if args[0] != "compose" else args[args.index("--env-file") + 2]
        )
        raise BackupError(f"Docker {operation} 失败（退出码 {result.returncode}）")
    return result.stdout.decode("utf-8") if not output else ""


@dataclass(frozen=True)
class Stack:
    group: ComposeGroup

    def effective(self) -> Stack:
        env = self.group.env_file
        runtime = read_runtime(env, self.group.project)
        if not runtime:
            return self
        return Stack(ComposeGroup(self.group.project, tuple(map(Path, runtime["files"])), env))

    def with_env(self, path: Path) -> Stack:
        return Stack(ComposeGroup(self.group.project, self.group.files, path))

    def run(self, *args: str, **kwargs: Any) -> str:
        return docker(*self.group.argv()[1:], *args, **kwargs)

    def config(self) -> dict[str, Any]:
        config = json.loads(self.run("config", "--format", "json"))
        # Compose escapes dollars in rendered config so it can be read back as input.
        for service in config["services"].values():
            if "environment" in service:
                service["environment"] = {
                    key: value.replace("$$", "$") if isinstance(value, str) else value
                    for key, value in service["environment"].items()
                }
        return config

    def running(self, services=SERVICES) -> dict[str, Any]:
        containers = {}
        for service in services:
            ids = self.run("ps", "-q", service).split()
            if len(ids) != 1:
                raise BackupError(f"备份需要一个运行中的 {service} 容器")
            containers[service] = inspect_container(ids[0])
        return containers

    def deployed(self) -> dict[str, Any]:
        """A stopped worker is still part of the installation. Don't restart it for a backup."""
        names = self.config()["services"]
        services = ("db", "app", "maintainer") if "app" in names else SERVICES
        result = {}
        for service in services:
            ids = self.run("ps", "-a", "-q", service).split()
            if len(ids) != 1:
                raise BackupError(f"无法确认 {service} 容器")
            result[service] = inspect_container(ids[0])
        return result

    def pause(self, containers: dict[str, Any]) -> None:
        writers = {name: c for name, c in containers.items() if name in {"api", "worker", "app"}}
        running = [name for name, c in writers.items() if c["State"]["Running"]]
        if running:
            self.run("stop", "--timeout", "75" if "app" in running else "60", *running, timeout=160)
        for name, old in writers.items():
            ids = self.run("ps", "-a", "-q", name).split()
            if len(ids) != 1:
                raise BackupError(f"{name} 的容器归属已变化")
            live = inspect_container(ids[0])
            state = live["State"]
            if (
                live["Id"] != old["Id"]
                or state["Running"]
                or state["Status"] not in ("exited", "created")
                or (name in running and state["ExitCode"] not in (0, 143))
            ):
                raise BackupError(f"{name} 未安全停写")

    def migration(self) -> str:
        return self.run(
            "exec",
            "-T",
            "db",
            "psql",
            "-U",
            "ling",
            "-d",
            "ling",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "select version_num from alembic_version",
        ).strip()

    @contextmanager
    def locked(self):
        self.group.env_file.parent.mkdir(parents=True, exist_ok=True)
        lock = InstallLock(self.group.env_file)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()


def inspect_container(container: str) -> dict[str, Any]:
    return json.loads(docker("container", "inspect", container))[0]


def container_environment(container: dict[str, Any]) -> dict[str, str]:
    return dict(item.split("=", 1) for item in container["Config"]["Env"] if "=" in item)


def application_settings(values: dict[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in values.items()
        if key.startswith("LING_")
        and key not in HOST_SETTINGS
        and not key.startswith(("LING_UPDATE_", "LING_RESTORE_", "LING_PROCESS_"))
    }


def mount(container: dict[str, Any], destination: str) -> dict[str, Any]:
    return next((item for item in container["Mounts"] if item["Destination"] == destination), {})


def image_tag(image_id: str) -> str:
    return "ling-backup:" + image_id.split(":", 1)[1]


def local_image_id(reference: str) -> str | None:
    try:
        return docker("image", "inspect", "--format", "{{.Id}}", reference).strip()
    except BackupError:
        return None


def volume_identity(container: dict[str, Any], service: str) -> tuple[str, str | None]:
    data = mount(container, DB_PATH if service == "db" else "/data")
    return container["Image"], data.get("Name")


def verify_rollback_target(stack: Stack, original: dict[str, Any]) -> None:
    config = stack.config()
    for service, container in original.items():
        if service == "maintainer":
            continue
        definition = config["services"][service]
        key = "db-data" if service == "db" else "app-data"
        expected = (
            local_image_id(definition["image"]),
            config["volumes"][key]["name"],
        )
        used = container_environment(container)
        # Older source Compose files rely on the entrypoint's default.
        if definition["environment"].get("LING_RUN_MIGRATIONS") == "1":
            used["LING_RUN_MIGRATIONS"] = used.get("LING_RUN_MIGRATIONS") or "1"
        if volume_identity(container, service) != expected or any(
            used.get(name) != value
            for name, value in definition["environment"].items()
            if value is not None
        ):
            raise BackupError(f"{service} 的运行状态与当前 Compose 配置不同，请先对齐部署配置")


def running_version(stack: Stack, role: str = "api") -> dict[str, str]:
    user = ("--user", "10001:10001") if role == "app" else ()
    output = stack.run(
        "exec", "-T", *user, role, "python", "-c", CONTAINER_VERSION_PROBE, timeout=20
    )
    return json.loads(output.strip().splitlines()[-1])


def write_private(path: Path, data: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def create_snapshot(
    stack: Stack, output: Path, *, shared: bool = False, task_id: str | None = None
) -> dict[str, Any]:
    output.parent.mkdir(parents=True, exist_ok=True)
    with stack.locked(), TemporaryDirectory(dir=output.parent, prefix=".snapshot-") as directory:
        journal = Journal(stack.group.env_file)
        journal.require_idle()
        stack = stack.effective()
        if output.exists():
            raise BackupError("备份文件已存在")
        stage = Path(directory)
        containers = stack.deployed()
        role = "app" if "app" in containers else "api"
        api = containers[role]
        worker = containers.get("worker", api)
        if not containers["db"]["State"]["Running"] or not api["State"]["Running"]:
            raise BackupError("备份需要运行中的应用和数据库")
        app_data = mount(api, "/data")
        if app_data.get("Type") != "volume" or app_data.get("Name") != mount(worker, "/data").get(
            "Name"
        ):
            raise BackupError("api 和 worker 需要使用同一个应用数据卷")
        if mount(containers["db"], DB_PATH).get("Type") != "volume":
            raise BackupError("备份需要 Compose 管理的 PostgreSQL 数据卷")
        version = running_version(stack, role)
        images = {name: c["Image"] for name, c in containers.items()}
        source = portable.collect(stage, stack.group, containers, version["commit"])
        settings = {
            "app": application_settings(container_environment(api)),
            "postgres": {
                key: value
                for key, value in container_environment(containers["db"]).items()
                if key in {"POSTGRES_PASSWORD", "PGDATA"}
            },
        }
        write_private(stage / "settings.json", json.dumps(settings).encode())
        read_archived_settings(stage)
        restart = [
            role
            for role, c in containers.items()
            if role in ("app", "api", "worker") and c["State"]["Running"]
        ]
        journal.begin(
            stack.group.project,
            "backup",
            task_id or uuid4().hex,
            restart=restart,
            containers={k: c["Id"] for k, c in containers.items()},
            output=output.name,
            web_backup=shared and task_id is not None,
            commit=version["commit"],
        )
        try:
            journal.save("stopping")
            try:
                stack.pause(containers)
                cutoff = datetime.now(UTC).isoformat()
                journal.save("backing_up", data_cutoff_at=cutoff)
                migration = stack.migration()
                facts = database_guard(containers["db"]["Id"], migration, source == "git")
                stack.run(
                    "exec",
                    "-T",
                    "db",
                    "pg_dump",
                    "-Fc",
                    "-U",
                    "ling",
                    "-d",
                    "ling",
                    output=stage / "database.dump",
                )
                docker(
                    "run",
                    "--rm",
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--mount",
                    f"type=volume,src={app_data['Name']},dst=/data,readonly",
                    "--entrypoint",
                    "tar",
                    images[role],
                    "-C",
                    "/data",
                    "-cf",
                    "-",
                    ".",
                    output=stage / "data.tar",
                )
            finally:
                journal.save("starting", opened=True)
                resume_writers(stack, journal.record)
                journal.save("packaging")
            tags = []
            for image in dict.fromkeys(images.values()):
                tag = image_tag(image)
                docker("image", "tag", image, tag)
                tags.append(tag)
            docker("image", "save", *tags, output=stage / "images.tar")
            manifest = {
                "format": PORTABLE,
                **version,
                "migration": migration,
                "images": images,
                "source": source,
                "layout": "combined" if role == "app" else "split",
                "data_cutoff_at": cutoff,
                "shape": facts["shape"],
                "files": {path.name: file_digest(path) for path in stage.iterdir()},
            }
            reference = api["Config"]["Image"]
            if (
                source == "image"
                and RELEASE_REF.fullmatch(reference)
                and images[role] == worker["Image"]
            ):
                manifest["release_image"] = reference
            bundle_path = stage / "snapshot"
            with ZipFile(bundle_path, "w") as bundle:
                for name in manifest["files"]:
                    bundle.write(stage / name, name)
                manifest["created_at"] = datetime.now(UTC).isoformat()
                bundle.writestr("manifest.json", json.dumps(manifest))
            with ZipFile(bundle_path) as bundle:
                read_manifest(bundle)
            bundle_path.chmod(0o660 if shared else 0o600)
            with bundle_path.open("rb") as stream:
                os.fsync(stream.fileno())
            if journal.record.get("web_backup"):
                journal.save("packaging", archive_id=archive_identity(manifest))
            os.replace(bundle_path, output)
        except (Exception, KeyboardInterrupt):
            if journal.record["phase"] != "starting":
                journal.finish("failed")
            raise
        journal.finish()
    return backup_details(output)


def resume_writers(stack: Stack, job: dict[str, Any]) -> None:
    for role in job["restart"]:
        ids = stack.run("ps", "-a", "-q", role).split()
        if len(ids) != 1 or inspect_container(ids[0])["Id"] != job["containers"][role]:
            raise BackupError("备份期间容器已变化，请核对原实例")
    if job["restart"]:
        docker("start", *(job["containers"][name] for name in job["restart"]), timeout=120)


def unpack_snapshot(path: Path, stage: Path) -> dict[str, Any]:
    try:
        with ZipFile(path) as bundle:
            manifest = read_manifest(bundle)
            for name, digest in manifest["files"].items():
                target = stage / name
                with bundle.open(name) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                if file_digest(target) != digest:
                    raise BackupError(f"备份文件校验失败：{name}")
    except (BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise BackupError("备份包已损坏") from exc
    return manifest


def dotenv_lines(values: dict[str, str]) -> str:
    return "".join(
        f"{key}={json.dumps(value.replace('$', '$$'), ensure_ascii=False)}\n"
        for key, value in values.items()
    )


def read_archived_settings(stage: Path) -> tuple[dict[str, str], dict[str, str]]:
    settings = json.loads((stage / "settings.json").read_bytes())
    if not isinstance(settings, dict):
        raise BackupError("备份部署配置无效")
    app, postgres = settings.get("app"), settings.get("postgres")
    if not isinstance(app, dict) or not isinstance(postgres, dict):
        raise BackupError("备份部署配置无效")
    for values in (app, postgres):
        if any(
            not SETTINGS_KEY.fullmatch(key) or not isinstance(value, str) or "\0" in value
            for key, value in values.items()
        ):
            raise BackupError("备份部署配置无效")
    pgdata = Path(postgres.get("PGDATA", ""))
    if (
        not postgres.get("POSTGRES_PASSWORD")
        or not pgdata.is_relative_to(DB_PATH)
        or ".." in pgdata.parts
    ):
        raise BackupError("备份缺少 PostgreSQL 初始化配置")
    return application_settings(app), {
        key: postgres[key] for key in ("POSTGRES_PASSWORD", "PGDATA")
    }


def wait_for(check, message: str, *, seconds: int = 90) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            check()
            return
        except (BackupError, subprocess.TimeoutExpired):
            time.sleep(1)
    raise BackupError(message)


def collect_memory_privacy(stack: Stack) -> dict[str, Any]:
    """Read content-free source markers after the original writers have stopped."""

    def query(sql: str) -> str:
        return stack.run(
            "exec",
            "-T",
            "db",
            "psql",
            "-U",
            "ling",
            "-d",
            "ling",
            "-At",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ).strip()

    available = query(f"""
        SELECT to_regclass('memory_source_forget_markers') IS NOT NULL,
               EXISTS(SELECT 1 FROM information_schema.columns
                      WHERE table_schema = 'public' AND table_name = 'messages'
                        AND column_name = 'memory_hidden_at'),
               EXISTS(SELECT 1 FROM information_schema.columns
                      WHERE table_schema = 'public' AND table_name = 'subjects'
                        AND column_name = 'forget_generation'),
               to_regclass('memory_import_forget_markers') IS NOT NULL,
               to_regclass('memory_gist_decisions') IS NOT NULL, ({qq_privacy.AVAILABLE})
    """)
    has_markers, has_message_flags, has_generations, has_import_markers, has_decisions, has_routes = (
        available.split("|")
    )
    sources = []
    if has_markers == "t":
        sources = json.loads(
            query("""
            SELECT COALESCE(json_agg(marker), '[]') FROM memory_source_forget_markers AS marker
        """)
        )
    elif has_message_flags == "t":
        sources = json.loads(
            query("""
            SELECT COALESCE(json_agg(json_build_object(
                'message_id', id, 'subject_id', sender_subject_id, 'window_id', window_id,
                'turn_id', turn_id, 'forgotten_at', memory_hidden_at
            )), '[]') FROM messages
            WHERE role = 'user' AND sender_subject_id IS NOT NULL AND turn_id IS NOT NULL
              AND memory_hidden_at IS NOT NULL
        """)
        )
    generations = {}
    if has_generations == "t":
        generations = json.loads(
            query("""
            SELECT COALESCE(json_object_agg(id, forget_generation), '{}')
            FROM subjects WHERE forget_generation > 0
        """)
        )
    state = {"sources": sources, "generations": generations}
    if has_import_markers == "t":
        imports = json.loads(
            query("""
            SELECT COALESCE(json_agg(marker), '[]') FROM memory_import_forget_markers AS marker
        """)
        )
        if imports:
            state["imports"] = imports
    if has_decisions == "t":
        decisions = json.loads(
            query("""
            SELECT COALESCE(json_agg(marker), '[]') FROM memory_gist_decisions AS marker
        """)
        )
        if decisions:
            state["decisions"] = decisions
    if has_routes == "t":
        state["routes"] = json.loads(query(qq_privacy.READ))
    return state


def program_mount(snapshot: Path | None) -> tuple[str, ...]:
    if snapshot is None:
        return ()
    return (
        "--mount",
        f"type=bind,src={snapshot},dst=/app,readonly",
        "-e",
        "PYTHONPATH=/app/src:/app",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
    )


def replay_memory_privacy(
    container: str,
    stage: Path,
    image: str,
    postgres: dict[str, str],
    state: dict[str, Any],
    *,
    program: Path | None = None,
) -> None:
    if not any(state.values()):
        return
    check_tables = "SELECT to_regclass('memory_source_forget_markers') IS NOT NULL"
    if state.get("routes") is not None:
        check_tables += f" AND ({qq_privacy.AVAILABLE})"
    if state.get("imports"):
        check_tables += " AND to_regclass('memory_import_forget_markers') IS NOT NULL"
    if state.get("decisions"):
        check_tables += " AND to_regclass('memory_gist_decisions') IS NOT NULL"
        if any(
            "superseded_through" in item or item.get("action") == "resume"
            for item in state["decisions"]
        ):
            check_tables += (
                " AND EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema = 'public'"
                " AND table_name = 'memory_gist_decisions' AND column_name = 'superseded_through')"
            )
    compatible = docker(
        "exec",
        container,
        "psql",
        "-U",
        "ling",
        "-d",
        "ling",
        "-At",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        check_tables,
    ).strip()
    if compatible != "t":
        raise BackupError("备份版本无法重放现有遗忘或接续限制，恢复已停止")
    from urllib.parse import quote

    request = stage / "memory-privacy.json"
    write_private(request, json.dumps(state).encode("utf-8"))
    password = quote(postgres["POSTGRES_PASSWORD"], safe="")
    docker(
        "run",
        "--rm",
        "-i",
        "--pull",
        "never",
        "--network",
        f"container:{container}",
        *program_mount(program),
        "-e",
        "LING_DATABASE_URL",
        "--entrypoint",
        "python",
        image,
        *restore_entrypoint("ling.kernel.restore_privacy", "ling.domains.memory.restore_privacy"),
        source=request,
        values={"LING_DATABASE_URL": f"postgresql+asyncpg://ling:{password}@127.0.0.1/ling"},
        timeout=180,
    )


def replay_directions(
    container: str,
    stage: Path,
    image: str,
    postgres: dict[str, str],
    original: Stack,
    *,
    program: Path | None = None,
) -> None:
    """Keep only idempotency keys and evidence of revised or removed directions."""
    from urllib.parse import quote

    query = ("psql", "-U", "ling", "-d", "ling", "-At", "-v", "ON_ERROR_STOP=1", "-c")
    exists = "SELECT to_regclass('idempotency_keys') IS NOT NULL"
    if original.run("exec", "-T", "db", *query, exists).strip() != "t":
        return
    markers = json.loads(
        original.run(
            "exec",
            "-T",
            "db",
            *query,
            """
        SELECT COALESCE(json_agg(json_build_array(scope, key,
            CASE WHEN scope = 'goal.revision' THEN result_ref END)), '[]')
        FROM idempotency_keys WHERE scope IN ('goal.create', 'goal.revision')
    """,
        )
    )
    if not markers:
        return
    request = stage / "direction-markers.json"
    write_private(request, json.dumps(markers).encode())
    password = quote(postgres["POSTGRES_PASSWORD"], safe="")
    docker(
        "run",
        "--rm",
        "-i",
        "--pull",
        "never",
        "--network",
        f"container:{container}",
        *program_mount(program),
        "-e",
        "LING_DATABASE_URL",
        "--entrypoint",
        "python",
        image,
        "-m",
        "ling.domains.goals.restore",
        source=request,
        values={"LING_DATABASE_URL": f"postgresql+asyncpg://ling:{password}@127.0.0.1/ling"},
        timeout=180,
    )


# Restore runs inside the image saved with the database. Select an available
# entry before running any recovery code. Import and execution errors must escape.
RESTORE_ENTRYPOINT = """
import sys
from importlib.util import find_spec
from runpy import run_module

current, legacy = sys.argv[1:]
del sys.argv[1:]
parts = current.split(".")
for length in range(1, len(parts) + 1):
    spec = find_spec(".".join(parts[:length]))
    if spec is None or (length < len(parts) and spec.submodule_search_locations is None):
        target = legacy
        break
else:
    target = current
run_module(target, run_name="__main__", alter_sys=True)
"""


def restore_entrypoint(current: str, legacy: str) -> tuple[str, ...]:
    """Use fixed module names as arguments. The marker document stays on stdin."""
    return "-c", RESTORE_ENTRYPOINT, current, legacy


def quarantine_work(
    container: str,
    stage: Path,
    image: str,
    postgres: dict[str, str],
    original: Stack | None,
    *,
    replay_image: str | None = None,
    program: Path | None = None,
    replay_program: Path | None = None,
) -> None:
    """Run on the isolated target only. Directions predate the work queue."""
    from urllib.parse import quote

    if original:
        replay_directions(
            container, stage, replay_image or image, postgres, original, program=replay_program
        )

    query = ("psql", "-U", "ling", "-d", "ling", "-At", "-v", "ON_ERROR_STOP=1", "-c")
    exists = "SELECT to_regclass('works') IS NOT NULL"
    if docker("exec", container, *query, exists).strip() != "t":
        return
    markers = {}
    if original and original.run("exec", "-T", "db", *query, exists).strip() == "t":
        markers = json.loads(
            original.run(
                "exec",
                "-T",
                "db",
                *query,
                """
            SELECT COALESCE(json_object_agg(id, json_build_object(
                'actor', actor_id, 'revision', revision, 'state', state
            )), '{}') FROM works
        """,
            )
        )
    request = stage / "work-markers.json"
    write_private(request, json.dumps(markers).encode())
    password = quote(postgres["POSTGRES_PASSWORD"], safe="")
    docker(
        "run",
        "--rm",
        "-i",
        "--pull",
        "never",
        "--network",
        f"container:{container}",
        *program_mount(program),
        "-e",
        "LING_DATABASE_URL",
        "--entrypoint",
        "python",
        image,
        *restore_entrypoint("ling.kernel.work.restore", "ling.domains.work.restore"),
        source=request,
        values={"LING_DATABASE_URL": f"postgresql+asyncpg://ling:{password}@127.0.0.1/ling"},
        timeout=180,
    )


def prepare_database(
    stage: Path,
    image: str,
    volume: str,
    postgres: dict[str, str],
    name: str,
    *,
    before_stop: Callable[[str], None] | None = None,
) -> None:
    docker(
        "run",
        "-d",
        "--name",
        name,
        "--pull",
        "never",
        "--network",
        "none",
        "--mount",
        f"type=volume,src={volume},dst={DB_PATH}",
        "-e",
        "POSTGRES_USER=ling",
        "-e",
        "POSTGRES_DB=ling",
        "-e",
        "POSTGRES_PASSWORD",
        "-e",
        "PGDATA",
        image,
        values=postgres,
    )
    try:
        wait_for(
            lambda: docker(
                "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "ling", "-d", "ling", timeout=5
            ),
            "用于恢复的 PostgreSQL 启动失败",
        )
        docker(
            "exec",
            "-i",
            name,
            "pg_restore",
            "-U",
            "ling",
            "-d",
            "ling",
            "--no-owner",
            "--no-privileges",
            "--single-transaction",
            "--exit-on-error",
            source=stage / "database.dump",
        )
        if before_stop is not None:
            before_stop(name)
    finally:
        try:
            docker("stop", "-t", "60", name, timeout=70)
        finally:
            docker("container", "rm", "-f", name, timeout=15)


def verify_deployment(stack: Stack, manifest: dict[str, Any], role: str = "api") -> None:
    wait_for(
        lambda: stack.run("exec", "-T", role, "python", "-I", "-S", "-c", READY, timeout=6),
        "恢复版本未通过就绪检查",
    )
    observed = running_version(stack, role)
    if any(observed[key] != manifest[key] for key in ("version", "commit")):
        raise BackupError("运行版本与备份清单不一致")
    if stack.migration() != manifest["migration"]:
        raise BackupError("数据库迁移版本与备份清单不一致")


def database_guard(container: str, revision: str, git: bool) -> dict[str, str]:
    facts = json.loads(
        docker("exec", container, *current.PSQL, "-Atc", git_schema.FACTS, timeout=30)
    )
    if (
        facts["database"] != "ling"
        or not facts["cluster"]
        or facts["heads"] != [revision]
        or (git and git_schema.revision(facts, {revision: facts["shape"]}) != revision)
    ):
        raise BackupError("恢复库身份或迁移版本与备份不一致")
    return dict(cluster=facts["cluster"], schema=revision, shape=facts["shape"])


def is_empty(stack: Stack) -> bool:
    env, project = stack.group.env_file, stack.group.project
    if env.is_file():
        return False
    # Even a stopped project, or one whose containers have been removed,
    # can have newer data and revocations than the selected archive.
    label = f"label=com.docker.compose.project={project}"
    ids = docker("ps", "-aq", "--filter", label).split()
    for item in ids:
        try:
            meta = inspect_container(item)["Config"]["Labels"]
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise BackupError(f"项目 {project} 已有容器，请核对原实例配置") from exc
        if meta.get("com.docker.compose.service") != "maintainer" or meta.get(
            "local.ling.maintenance"
        ) != str(env.resolve()):
            raise BackupError(f"项目 {project} 已有容器，请指定原实例的 --env-file")
    if (
        any(
            os.path.lexists(env.parent / name)
            for name in ("install-state.json", ".ling-runtime.json")
        )
        or docker("volume", "ls", "-q", "--filter", label).strip()
    ):
        raise BackupError("原实例记录或数据卷仍在，请先找回配置并核对原数据库")
    return True


def import_images(stage: Path, manifest: dict[str, Any]) -> dict[str, str]:
    image_archive = stage / "images.tar"
    try:
        with tarfile.open(image_archive) as archive:
            if not any(member.isfile() for member in archive.getmembers()):
                raise BackupError("备份镜像归档中没有文件")
    except (EOFError, OSError, tarfile.TarError) as exc:
        raise BackupError("备份镜像归档已损坏或不完整") from exc
    docker("image", "load", "-i", str(image_archive))
    images = manifest["images"]
    tags = {name: image_tag(image) for name, image in images.items()}
    for service, tag in tags.items():
        if local_image_id(tag) != images[service]:
            raise BackupError(f"{service} 镜像与备份清单不一致")
    reference = manifest.get("release_image", "")
    if (
        isinstance(reference, str)
        and RELEASE_REF.fullmatch(reference)
        and manifest.get("source", "image") == "image"
    ):
        for role in ("api", "worker", "app"):
            if images.get(role) and images[role] == local_image_id(reference):
                tags[role] = reference
    # A portable recovery starts with a split stack unless this installation
    # already has a verified combined launcher. Never enable Docker via a backup.
    if "app" in images:
        tags.update(api=tags["app"], worker=tags["app"])
    return tags


def git_material(stage: Path, root: Path, manifest: dict[str, Any]) -> Path:
    commit = manifest["commit"]
    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    program = portable.restore_git(stage, manifest, releases)
    data = json.loads((stage / "deployment.json").read_bytes())
    write_private(root / (commit + ".sha256"), data["snapshot"].encode())
    env = data.get("environment") or {}
    if (
        env.get("commit") == commit
        and env.get("image") == manifest["images"].get("api", manifest["images"].get("app"))
        and re.fullmatch(r"sha256:[a-f0-9]{64}", str(env.get("builder", "")))
        and re.fullmatch(r"[a-f0-9]{40}", str(env.get("origin", "")))
    ):
        protocol.atomic_write_json(
            root / (commit + ".environment.json"),
            dict(
                image=env["image"],
                commit=commit,
                origin=env["origin"],
                builder=env["builder"],
                version=env["version"],
                reference="",
            ),
            mode=0o600,
        )
    return program


def recovery_overlay(
    stack: Stack,
    root: Path,
    stage: Path,
    manifest: dict[str, Any],
    tags: dict[str, str],
    volumes: dict[str, str],
    archived: dict[str, str],
    postgres: dict[str, str],
    original: dict[str, Any],
    port: str | None,
) -> tuple[Stack, Path | None]:
    env = stack.group.env_file
    previous = env.read_bytes() if original else b""
    if original:
        write_private(root / "previous.env", previous)
        if runtime_file(env).is_file():
            write_private(root / "previous.runtime", runtime_file(env).read_bytes())
    source = manifest.get("source", "source" if "web.tar" in manifest["files"] else "image")
    role = "app" if "app" in original else "api"
    roles = ("app",) if role == "app" else ("api", "worker")
    if role == "app":
        if tags["api"] != tags["worker"]:
            raise BackupError("该备份使用不同的应用镜像，请先切回分离布局")
        tags["app"] = tags["api"]
    app = original.get(role)
    git = portable.read_only_mount(app, "/app") if app else None
    if app and bool(git) != (source == "git"):
        raise BackupError("备份与原机使用不同的 Git 挂载方式，请在独立项目中离线恢复")
    if app:
        active = read_runtime(env, stack.group.project)
        if active.get("maintainer") and active.get("source") != source:
            raise BackupError("备份与现有维护程序的更新来源不同，请在独立项目中离线恢复")
    if app and port:
        raise BackupError("原机恢复保留原端口，仅空机可指定端口")
    settings = archived.copy()
    settings.pop("LING_GIT_UPDATE_ENABLED", None)
    if original:
        # Do not reinstate a revoked channel token or a previous access list.
        settings = application_settings(container_environment(app))
        if settings.get("LING_ROOT_KEY", "") != archived.get("LING_ROOT_KEY", ""):
            raise BackupError("当前根密钥与备份配置不一致，请先核对原密钥")
    values = {
        **settings,
        "POSTGRES_PASSWORD": postgres["POSTGRES_PASSWORD"],
        "LING_POSTGRES_DATA_DIR": postgres["PGDATA"],
        "LING_POSTGRES_IMAGE": tags["db"],
        "LING_APP_IMAGE": tags["api"],
        "LING_RESTORE_API_IMAGE": tags["api"],
        "LING_RESTORE_WORKER_IMAGE": tags["worker"],
        "LING_RESTORE_APP_VOLUME": volumes["app-data"],
        "LING_RESTORE_DB_VOLUME": volumes["db-data"],
        "LING_RESTORE_MIGRATIONS": "0",
    }
    if not original:
        requests = env.parent / ".run" / "update" / "requests"
        status = requests.with_name("status")
        requests.mkdir(parents=True, exist_ok=True)
        status.mkdir(exist_ok=True)
        requests.chmod(0o2770)
        status.chmod(0o2750)
        values.update(
            LING_UPDATE_REQUESTS_HOST=str(requests),
            LING_UPDATE_STATUS_HOST=str(status),
            LING_UPDATE_SHARED_GID=str(requests.stat().st_gid),
        )
        if port:
            if (
                not re.fullmatch(r"(?:[0-9.]+:)?[0-9]{1,5}", port)
                or not 1 <= int(port.split(":")[-1]) <= 65535
            ):
                raise BackupError("恢复端口无效")
            values["LING_PORT"] = port
        elif manifest["format"] == PORTABLE:
            bindings = json.loads((stage / "deployment.json").read_bytes()).get("ports") or {}
            if published := bindings.get("6520/tcp"):
                entry = published[0]
                ip = entry.get("HostIp") or ""
                values["LING_PORT"] = (ip + ":" if ip else "") + str(int(entry["HostPort"]))
    candidate = root / "candidate.env"
    if source == "source":
        values["LING_RESTORE_WEB_DIST"] = str(root / "web")
        portable.unpack_folder(stage / "web.tar", root / "web")
    write_private(candidate, previous + b"\n" + dotenv_lines(values).encode())
    base = stack.with_env(candidate)
    model = base.config()
    program = None
    if source == "git":
        directory = git.parent.parent if git else env.parent / ".ling-git" / "private"
        if os.path.lexists(directory / "transition.json"):
            raise BackupError("原 Git 程序切换尚未结束")
        program = git_material(stage, directory, manifest)
    db = {
        "image": tags["db"],
        "environment": {k: v.replace("$", "$$") for k, v in postgres.items()},
    }
    services = {"db": db}
    for name in roles:
        service = model["services"][name]
        web = next((m for m in service.get("volumes", []) if m["target"] == "/app/web"), None)
        options: dict[str, Any] = {}
        if service.get("image") != tags[name]:
            options["image"] = tags[name]
        if program:
            if web:
                raise BackupError("Git 快照已含网页，请移除额外的 Web 挂载")
            options.update(
                working_dir="/app",
                labels={"local.ling.source.commit": manifest["commit"]},
                environment={
                    "LING_COMMIT": manifest["commit"],
                    "LING_APP_IMAGE": "",
                    "PYTHONPATH": "/app/src:/app",
                    "LING_RUN_MIGRATIONS": "",
                },
                volumes=[f"{program}:/app:ro", f"{directory}/startup:/run/ling-boot:ro"],
            )
            if name != "app" and not (
                original and read_runtime(env, stack.group.project).get("launcher")
            ):
                options.update(
                    entrypoint=["python", "-I", "-B", "/run/ling-boot/git_boot.py"], command=[name]
                )
            if name != "worker":
                options["environment"].update(
                    LING_WEB_DIST="/app/web",
                    LING_UPDATE_ENABLED="0",
                    LING_GIT_UPDATE_ENABLED="1",
                    LING_UPDATE_REQUESTS_DIR="/run/ling-update/requests",
                    LING_UPDATE_STATUS_DIR="/run/ling-update/status",
                )
        else:
            # An earlier program overlay may pin the last image in the role
            # environment independently of the Compose image reference.
            options["environment"] = {
                "LING_APP_IMAGE": tags[name] if source == "image" else "",
                "LING_PROCESS_SOURCE": source,
            }
            if name != "worker":
                options["environment"]["LING_RUN_MIGRATIONS"] = "0"
            if name != "worker" and (source == "source" or web):
                if not (root / "web").exists():
                    docker(
                        "run",
                        "--rm",
                        "--pull",
                        "never",
                        "--network",
                        "none",
                        "--entrypoint",
                        "tar",
                        tags[name],
                        "-C",
                        "/app/web",
                        "-cf",
                        "-",
                        ".",
                        output=stage / "web.tar",
                    )
                    portable.unpack_folder(stage / "web.tar", root / "web")
                options["volumes"] = [f"{root}/web:/app/web:ro"]
        if options:
            services[name] = options
    overlay = root / "restored.compose.json"
    protocol.atomic_write_json(
        overlay,
        dict(services=services, volumes={key: {"name": value} for key, value in volumes.items()}),
        mode=0o600,
    )
    target = Stack(ComposeGroup(stack.group.project, (*stack.group.files, overlay), candidate))
    config = target.config()
    for name in ("db", *roles):
        service = config["services"][name]
        key = "db-data" if name == "db" else "app-data"
        destination = DB_PATH if name == "db" else "/data"
        if (
            service.get("image") != tags[name]
            or (
                name != "db"
                and service["environment"].get("LING_APP_IMAGE", "")
                != (tags[name] if source == "image" else "")
            )
            or config["volumes"][key]["name"] != volumes[key]
            or not any(
                m.get("type") == "volume"
                and m.get("source") == key
                and m.get("target") == destination
                for m in service.get("volumes", [])
            )
        ):
            raise BackupError(f"无法核对 {name} 的恢复镜像和卷")
    if config["services"][role]["environment"].get("LING_RUN_MIGRATIONS") != (
        "" if program else "0"
    ):
        raise BackupError("无法确认恢复启动时关闭自动迁移")
    if any(config["services"]["db"]["environment"].get(k) != v for k, v in postgres.items()):
        raise BackupError("恢复数据库配置与备份不一致")
    return target, program


def matching(stack: Stack, task: dict[str, Any], roles: tuple[str, ...]) -> dict[str, Any]:
    live = stack.running(roles)
    for name, container in live.items():
        volume = task["volumes"]["db-data" if name == "db" else "app-data"]
        if volume_identity(container, name) != (task["images"][name], volume):
            raise BackupError(f"{name} 未使用已核对的备份镜像和恢复卷")
    return live


def prepare_git_boot(task: dict[str, Any], root: Path, *, opening: bool) -> None:
    from types import SimpleNamespace

    snapshot = Path(task["program"])
    installed = snapshot.parent.parent
    boot = installed / "startup"
    if not opening:
        git_backup.install_boot(SimpleNamespace(boot=boot))
        for path in (installed / "deployment.json", boot / "permit.json"):
            if path.is_file() and not (root / path.name).exists():
                write_private(root / path.name, path.read_bytes())
    data = {**task["guard"], "task": task["id"], "commit": task["commit"]}
    if opening:
        deployment = dict(
            current=task["commit"],
            manifest=git_source.manifest(snapshot),
            guard=task["guard"],
            history=[],
            active_entry=dict(
                commit=task["commit"],
                activated_at=protocol.iso_now(),
                version=task["version"],
                subject="从整包恢复",
            ),
        )
        protocol.atomic_write_json(installed / "deployment.json", deployment, mode=0o600)
    protocol.atomic_write_json(
        boot / "permit.json", dict(data, mode="open" if opening else "check"), mode=0o644
    )


def promote(env: Path, journal: Journal, *, reviewed_gap: bool = False) -> dict[str, Any]:
    """Publish only the already prepared pair of volumes. Never re-import a dump here."""
    task = journal.record
    if task["fresh"] and not (task.get("reviewed_gap") or reviewed_gap):
        raise BackupError("请核对备份截止后的遗忘、授权和外发回执，再确认开放业务")
    root = Path(task["directory"])
    files = tuple(map(Path, task["files"]))
    candidate = root / "candidate.env"
    if (
        inputs_digest(files) != task["inputs"]
        or digest_file(candidate) != task["candidate"]
        or (digest_file(env) if env.exists() else None) not in (task["before"], task["candidate"])
    ):
        raise BackupError("部署配置发生变化，请核对记录中的原配置和恢复配置")
    target = Stack(ComposeGroup(task["project"], files, env))
    roles = tuple(task["roles"])
    role = roles[0]
    if task["program"]:
        portable.check_snapshot(Path(task["program"]), task["commit"], task["snapshot"])
    for name, tag in task["tags"].items():
        if local_image_id(tag) != task["images"][name]:
            raise BackupError(f"{name} 恢复镜像已变化")
    for key, volume in task["volumes"].items():
        meta = json.loads(docker("volume", "inspect", volume))[0]
        if (meta.get("Labels") or {}).get("local.ling.restore") != task["id"]:
            raise BackupError(f"{key} 不再属于原恢复任务")
    if not task["opened"]:
        journal.save("switching", reviewed_gap=task["fresh"])
        if not task["fresh"]:
            for name in roles:
                old = inspect_container(task["containers"][name])
                if old["State"]["Running"]:
                    raise BackupError("原业务重新启动，请停写并重新核对恢复副本")
            try:
                database = inspect_container(task["containers"]["db"])
            except BackupError:
                # Compose can already have replaced the old db. Accept only this task's volume.
                matching(target, task, ("db",))
            else:
                if database["State"]["Running"]:
                    docker("stop", "--time", "60", database["Id"], timeout=90)
        write_private(root / "install.env", candidate.read_bytes())
        os.replace(root / "install.env", env)
        if task["program"]:
            prepare_git_boot(task, root, opening=False)
        previous = read_runtime(env, task["project"])
        if previous.get("launcher"):
            from deploy.maintenance.layout import layout_permit

            layout_permit(previous, "closed")
        for key in ("files", "project", "env", "source", "layout", "restore", "git_root"):
            previous.pop(key, None)
        save_runtime(
            env,
            task["project"],
            files,
            source=task["source"],
            layout=task["layout"],
            restore=task["id"],
            git_root=str(Path(task["program"]).parent.parent) if task["program"] else "",
            **previous,
        )
    elif not env.exists() or digest_file(env) != task["candidate"]:
        raise BackupError("开放后配置已变化，保留当前数据，请先核对实例")
    target.run(
        "up",
        "-d",
        "--no-build",
        "--pull",
        "never",
        "--no-deps",
        *(["--no-recreate"] if task["opened"] else []),
        "db",
        timeout=180,
    )
    wait_for(lambda: target.migration(), "未能连接恢复数据库")
    db = matching(target, task, ("db",))["db"]
    if database_guard(db["Id"], task["migration"], bool(task["program"])) != task["guard"]:
        raise BackupError("恢复数据库与离线验证的集群、修订或结构不一致")
    runtime = read_runtime(env, task["project"])
    runtime.update({k: task[k] for k in ("version", "commit", "migration", "volumes")})
    if runtime.get("launcher"):
        from deploy.maintenance.layout import layout_permit

        runtime.update(guard=task["guard"], app_image=task["images"][role], database=db["Id"])
    protocol.atomic_write_json(runtime_file(env), runtime, mode=0o600)
    # This is the commit point even if the next Docker command loses its reply.
    journal.save("opening", opened=True)
    if task["program"]:
        prepare_git_boot(task, root, opening=True)
    if runtime.get("launcher"):
        layout_permit(runtime, "open")
    target.run("up", "-d", "--no-build", "--pull", "never", "--no-deps", *roles, timeout=180)
    matching(target, task, roles)
    verify_deployment(target, task, role)
    if runtime.get("launcher"):
        from deploy.maintenance.layout import require_roles

        wait_for(lambda: require_roles(target, runtime), "恢复后仍有业务进程未就绪")
    elif "worker" in roles:
        wait_for(lambda: check_worker(target, task), "Worker 未启动")
    journal.finish(verified_at=protocol.iso_now())
    return dict(
        id=task["id"],
        phase=task["phase"],
        version=task["version"],
        commit=task["commit"],
        verified_at=task["verified_at"],
        archive_id=task.get("archive_id"),
        volumes=task["volumes"],
    )


def check_worker(stack: Stack, task: dict[str, Any]) -> None:
    worker = matching(stack, task, ("worker",))["worker"]
    if worker["State"].get("Health", {}).get("Status", "healthy") != "healthy":
        raise BackupError("Worker 尚未就绪")


def resume_maintenance(stack: Stack, task_id: str, *, reviewed_gap: bool = False) -> dict[str, Any]:
    with stack.locked():
        journal = Journal(stack.group.env_file)
        action = journal.inspect().get("action", "")
        task = journal.resume(stack.group.project, action, task_id)
        if action == "backup" or (
            action == "restore"
            and task["phase"] in ("preparing", "stopping", "reconciling", "returning")
        ):
            # No database switch yet. Restart exactly the original writers, even
            # if the previous process disappeared between stop and its receipt.
            if task["restart"]:
                resume_writers(stack, task)
            journal.finish("interrupted")
            return dict(id=task_id, phase="interrupted", restored=task["restart"])
        if action != "restore":
            raise BackupError("请从原维护命令继续此任务")
        return promote(stack.group.env_file, journal, reviewed_gap=reviewed_gap)


def restore_snapshot(
    stack: Stack,
    snapshot: Path,
    *,
    task_id: str | None = None,
    port: str | None = None,
    archive_id: str | None = None,
) -> dict[str, Any]:
    env, project = stack.group.env_file, stack.group.project
    task_id = task_id or uuid4().hex
    if not re.fullmatch("[a-zA-Z0-9_-]{1,80}", task_id):
        raise BackupError("恢复任务编号无效")
    with stack.locked(), TemporaryDirectory(dir=env.parent, prefix=".restore-") as directory:
        journal = Journal(env)
        journal.require_idle()
        stack = stack.effective()
        fresh = is_empty(stack)
        stage = Path(directory)
        manifest = unpack_snapshot(snapshot, stage)
        identity = archive_identity(manifest)
        if archive_id and identity != archive_id:
            raise BackupError("备份内容在确认后发生了变化，请重新选择")
        archived, postgres = read_archived_settings(stage)
        if manifest["format"] == FORMAT and archived.get("LING_GIT_UPDATE_ENABLED") == "1":
            raise BackupError("旧 Git 整包缺少真实程序快照，先用 extract 离线取回数据")
        tags = import_images(stage, manifest)
        original = {} if fresh else stack.deployed()
        if original:
            if not original["db"]["State"]["Running"]:
                raise BackupError("原数据库离线，请先恢复连接以核对撤回和回执")
            verify_rollback_target(stack, original)
        root = env.parent / ".ling-restores" / task_id
        root.mkdir(mode=0o700, parents=True)
        volumes = {k: f"{project}_{k}-restore-{task_id}" for k in ("db-data", "app-data")}
        target, program = recovery_overlay(
            stack, root, stage, manifest, tags, volumes, archived, postgres, original, port
        )
        roles = ["app"] if "app" in original else ["api", "worker"]
        role = roles[0]
        source = manifest.get("source", "source" if "web.tar" in manifest["files"] else "image")
        images = manifest["images"].copy()
        if "app" in images:
            images.update(api=images["app"], worker=images["app"])
        if role == "app":
            images["app"] = images["api"]
        files = target.group.files
        journal.begin(
            project,
            "restore",
            task_id,
            source=source,
            fresh=fresh,
            directory=str(root),
            archive=snapshot.name,
            archive_id=identity,
            archive_digest=digest_file(snapshot),
            files=list(map(str, files)),
            inputs=inputs_digest(files),
            candidate=digest_file(target.group.env_file),
            before=None if fresh else digest_file(env),
            program=str(program) if program else "",
            snapshot=git_source.fingerprint(program) if program else "",
            roles=roles,
            layout="combined" if role == "app" else "split",
            restart=[r for r in roles if r in original and original[r]["State"]["Running"]],
            containers={r: meta["Id"] for r, meta in original.items()},
            previous={k: volume_identity(v, k) for k, v in original.items() if k != "maintainer"},
            volumes=volumes,
            tags={k: tags[k] for k in (*roles, "db")},
            images=images,
            **{
                k: manifest.get(k)
                for k in ("commit", "version", "migration", "created_at", "data_cutoff_at")
            },
        )

        def verify_copy(container: str) -> None:
            guard = database_guard(container, manifest["migration"], bool(program))
            if manifest.get("shape") and guard["shape"] != manifest["shape"]:
                raise BackupError("恢复数据库结构与备份不一致")
            if original:
                journal.save("stopping")
                stack.pause(original)
                journal.save("reconciling")
                replay_image = original[role]["Image"]
                replay_program = portable.read_only_mount(original[role], "/app")
                replay_memory_privacy(
                    container,
                    stage,
                    replay_image,
                    postgres,
                    collect_memory_privacy(stack),
                    program=replay_program,
                )
                quarantine_work(
                    container,
                    stage,
                    tags[role],
                    postgres,
                    stack,
                    replay_image=replay_image,
                    program=program,
                    replay_program=replay_program,
                )
                current.reconcile(stack, container, stage, docker)
            else:
                quarantine_work(container, stage, tags[role], postgres, None, program=program)
            journal.save(journal.record["phase"], guard=guard)

        try:
            for key, volume in volumes.items():
                docker(
                    "volume",
                    "create",
                    "--label",
                    f"com.docker.compose.project={project}",
                    "--label",
                    f"com.docker.compose.volume={key}",
                    "--label",
                    f"local.ling.restore={task_id}",
                    volume,
                )
                meta = json.loads(docker("volume", "inspect", volume))[0]
                if (meta.get("Labels") or {}).get("local.ling.restore") != task_id:
                    raise BackupError("候选卷已被其他任务占用")
            docker(
                "run",
                "--rm",
                "-i",
                "--pull",
                "never",
                "--network",
                "none",
                "--mount",
                f"type=volume,src={volumes['app-data']},dst=/data",
                "--entrypoint",
                "python",
                tags[role],
                "-c",
                UNPACK,
                source=stage / "data.tar",
            )
            prepare_database(
                stage,
                tags["db"],
                volumes["db-data"],
                postgres,
                f"{project}-restore-{task_id}",
                before_stop=verify_copy,
            )
        except (Exception, KeyboardInterrupt):
            if journal.record["phase"] in ("stopping", "reconciling"):
                journal.save("returning")
                resume_writers(stack, journal.record)
            journal.finish("failed")
            raise
        journal.save("review_data" if fresh else "verified")
        if fresh:
            return {
                **backup_details(snapshot),
                "id": task_id,
                "phase": "review_data",
                "volumes": volumes,
                "message": "已恢复到隔离卷，业务未开放。请核对备份截止后的遗忘、授权、会话和外发回执，确认后执行 resume <任务编号> --reviewed-gap",
            }
        try:
            return {**backup_details(snapshot), **promote(env, journal)}
        except (Exception, KeyboardInterrupt) as exc:
            if journal.record["opened"]:
                journal.save("held")
            raise BackupError(
                f"切换尚未完成，已保留原卷和恢复卷。核对任务 {task_id} 后用 resume 继续"
            ) from exc


def extract_data(snapshot: Path, output: Path) -> dict[str, Any]:
    output.mkdir(mode=0o700, parents=True)
    with TemporaryDirectory(dir=output) as directory:
        stage = Path(directory)
        manifest = unpack_snapshot(snapshot, stage)
        for name in ("database.dump", "data.tar", "settings.json"):
            os.replace(stage / name, output / name)
            (output / name).chmod(0o600)
    return dict(directory=str(output), migration=manifest["migration"], phase="offline")


def stack_from_args(args: argparse.Namespace) -> Stack:
    main = args.compose_file or [
        os.environ.get("LING_COMPOSE_FILE") or str(ROOT / "deploy" / "compose.yaml")
    ]
    override = os.environ.get("LING_COMPOSE_OVERRIDE")
    if override and not args.compose_file:
        main.append(override)
    files = tuple(Path(item).expanduser().absolute() for item in main)
    env = args.env_file or os.environ.get("LING_COMPOSE_ENV_FILE") or files[0].with_name(".env")
    path = Path(env).expanduser().resolve()
    if live := read_runtime(path, args.project):
        files = tuple(map(Path, live["files"]))
    elif not path.exists() and not args.compose_file and not os.getenv("LING_COMPOSE_FILE"):
        files = (ROOT / "deploy" / "compose.image.yaml", *files[1:])
    return Stack(ComposeGroup(args.project, files, path))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose-file", action="append")
    parser.add_argument("--env-file")
    parser.add_argument("--project", default=os.environ.get("LING_COMPOSE_PROJECT") or "ling")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "inspect", "restore", "extract"):
        command = commands.add_parser(action)
        command.add_argument("file", type=Path)
        if action == "restore":
            command.add_argument("--port", help="仅用于新机，如 127.0.0.1:6520")
        if action == "extract":
            command.add_argument("output", type=Path)
    resume = commands.add_parser("resume")
    resume.add_argument("id")
    resume.add_argument(
        "--reviewed-gap",
        action="store_true",
        help="已核实备份之后的授权、撤回和投递记录，可以开放业务",
    )
    commands.add_parser("status")
    commands.add_parser("serve")
    args = parser.parse_args()
    try:
        if args.action == "inspect":
            result = backup_details(args.file)
        elif args.action == "resume":
            result = resume_maintenance(
                stack_from_args(args), args.id, reviewed_gap=args.reviewed_gap
            )
        elif args.action == "status":
            journal = Journal(stack_from_args(args).group.env_file)
            result = journal.inspect() or protocol.read_json_file(journal.last) or {}
        elif args.action == "extract":
            result = extract_data(args.file, args.output)
        elif args.action == "serve":
            from deploy.backup.backup_restore_executor import serve

            serve(stack_from_args(args))
            return 0
        elif args.action == "create":
            if not args.file.name.endswith(SUFFIX):
                raise BackupError(f"备份文件应以 {SUFFIX} 结尾")
            result = create_snapshot(stack_from_args(args), args.file)
        else:
            result = restore_snapshot(stack_from_args(args), args.file, port=args.port)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (
        BackupError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        tarfile.TarError,
        protocol.ProtocolError,
    ) as exc:
        print(f"备份操作失败。{exc}", file=sys.stderr)
        return 1
    except LingError as exc:
        print(exc.message, file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
