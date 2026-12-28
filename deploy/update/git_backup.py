"""Recovery point creation and isolated restore using the installed Ling backup tools."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ling.updates import protocol

from . import git_schema as schema
from .git_runtime import ComposeRuntime
from .git_source import Refused, run

TOOLS = Path(__file__).resolve().parents[1] / "backup"


def _digest(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sql(container: str, query: str, db: str = "ling") -> str:
    return run(
        "docker",
        "exec",
        container,
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "ling",
        "-d",
        db,
        "-tAc",
        query,
        timeout=20,
    )


def database(runtime: ComposeRuntime, cluster: str | None = None) -> tuple[str, str]:
    db = runtime._container("db")
    if run(
        "docker", "ps", "-q", "--filter", "name=^/ling-migrate-" + runtime.config["project"] + "$"
    ):
        raise Refused("maintenance")
    facts = json.loads(_sql(db["Id"], schema.FACTS))
    if facts["database"] != "ling" or (cluster and facts["cluster"] != cluster):
        raise Refused("database")
    if (
        getattr(runtime, "graph", None)
        and facts.get("segment_anchor") is False
        and any(h.startswith(("0179_", "018")) for h in facts.get("heads") or [])
    ):
        raise Refused("schema_incomplete")
    try:
        return facts["cluster"], schema.revision(facts, getattr(runtime, "shapes", {}))
    except ValueError as exc:
        raise Refused("database") from exc


def install_boot(runtime: ComposeRuntime) -> None:
    runtime.boot.mkdir(mode=0o755, exist_ok=True)
    if runtime.boot.is_symlink():
        raise Refused("bridge")
    # The first generation did not store launcher provenance. Accept only its
    # exact files or files previously installed by this trusted executor.
    receipt = runtime.boot / "installed.json"
    previous = protocol.read_json_file(receipt) or {
        "git_schema.py": "a74b0ea0df0018ac253723978fc484637426f0160d671a33f8edb10ab7189222",
        "git_boot.py": "1b5ecd339ca04143e29d389ce402a2a0f2b887bed3fe65d0f582da97bc7a4495",
    }
    installed = {}
    for name in ("git_schema.py", "git_boot.py"):
        target = runtime.boot / name
        source = Path(__file__).with_name(name)
        installed[name] = _digest(source)
        if target.is_symlink():
            raise Refused("host_tool")
        if target.exists():
            if _digest(target) == installed[name]:
                continue
            if previous.get(name) != _digest(target):
                raise Refused("host_tool")
        with tempfile.NamedTemporaryFile(dir=runtime.boot, delete=False) as stream:
            stream.write(source.read_bytes())
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        os.replace(stream.name, target)
        if _digest(target) != installed[name]:
            raise Refused("host_tool")
    protocol.atomic_write_json(receipt, installed, mode=0o600)
    runtime.boot.chmod(0o755)


class RecoveryPoint:
    """Keep credentials and recovery material out of status, arguments and logs."""

    def __init__(
        self,
        runtime: ComposeRuntime,
        current: str,
        *,
        deployment_files: tuple[Path, ...] | None = None,
    ):
        self.runtime = runtime
        cfg = runtime.config
        self.root = Path(cfg.get("backup_dir", ""))
        self.private = runtime.source.root / "recovery"
        self.captured: dict[Path, str] = {}
        self.verified = False
        self.chain = getattr(runtime, "chain", [])
        self.graph = getattr(runtime, "graph", None)
        self.before = ""
        self.expected = ""
        self.target = getattr(runtime, "next_commit", "")
        if (
            not self.root.is_absolute()
            or not protocol.directory_ready(self.root)
            or self.root.stat().st_mode & 0o077
            or not os.access(self.root, os.W_OK | os.X_OK)
            or self.private.resolve().is_relative_to(self.root.resolve())
            or self.root.resolve().is_relative_to(runtime.source.root.resolve())
            or any(
                self.root.resolve().is_relative_to(Path(cfg[k]).resolve())
                for k in ("status", "requests")
            )
            or not all((TOOLS / name).is_file() for name in ("backup.sh", "restore_drill.sh"))
        ):
            raise Refused("backup_dir")
        self.inputs = [
            Path(cfg["env_file"]),
            *(Path(f) for f in cfg["compose_files"]),
            *(
                deployment_files
                if deployment_files is not None
                else (runtime.overlay(current), runtime.source.root / "deployment.json")
            ),
        ]
        self.hashes = [_digest(path) for path in self.inputs]
        self.db = runtime._container("db")
        api = runtime._container("api")
        self.image = api["Image"]
        runtime.progress_address()
        self.volume = next(m["Name"] for m in api["Mounts"] if m["Destination"] == "/data")
        env = dict(s.split("=", 1) for s in api["Config"]["Env"] if "=" in s)
        self.url = env["LING_DATABASE_URL"]
        parts = urlsplit(self.url)
        if (
            env.get("LING_ENV") != "production"
            or parts.scheme != "postgresql+asyncpg"
            or parts.hostname != "db"
            or parts.username != "ling"
            or parts.port != 5432
            or parts.path != "/ling"
            or parts.query
            or parts.fragment
        ):
            raise Refused("database")
        self.key = env.get("LING_ROOT_KEY", "")
        worker = runtime._container("worker")
        worker_env = dict(s.split("=", 1) for s in worker["Config"]["Env"] if "=" in s)
        if worker_env.get("LING_DATABASE_URL") != self.url or not any(
            m["Destination"] == "/data" and m.get("Name") == self.volume for m in worker["Mounts"]
        ):
            raise Refused("database")
        self.project = cfg["project"]
        # Use the exact already-mounted volume and image IDs even after both writers stop.
        self.compose = {
            "services": {
                "api": {"image": self.image, "volumes": ["app-data:/data:ro"]},
                "db": {"image": self.db["Image"]},
            },
            "volumes": {"app-data": {"external": True, "name": self.volume}},
        }
        if shutil.disk_usage(self.root).free < int(
            _sql(self.db["Id"], "SELECT pg_database_size('ling')")
        ):
            raise Refused("backup_dir")

    def _previous(self) -> dict[str, str]:
        candidates = [
            f
            for f in self.root.iterdir()
            if protocol.is_request_id(f.name)
            and f.is_dir()
            and not f.is_symlink()
            and (f / "verified.json").is_file()
        ]
        if not candidates:
            return {}
        folder = max(candidates, key=lambda d: (d / "verified.json").stat().st_mtime_ns)
        receipt = protocol.read_json_file(folder / "verified.json") or {}
        files = receipt.get("files")
        if receipt.get("task") != folder.name or not isinstance(files, dict):
            return {}
        previous = {}
        for name in files:
            if re.fullmatch(r"ling-[0-9]{8}-[0-9]{6}\.dump", name):
                previous["LING_PREVIOUS_DUMP"] = str(folder / name)
            if re.fullmatch(r"media-[0-9]{8}-[0-9]{6}\.tar", name):
                previous["LING_PREVIOUS_MEDIA"] = str(folder / name)
        return previous

    def stopped(self) -> None:
        self.runtime.check_stopped()
        if self.runtime._container("db")["Id"] != self.db["Id"]:
            raise Refused("database")
        if [_digest(f) for f in self.inputs] != self.hashes:
            raise Refused("deployment")

    def _script(self, name: str, compose: Path, project: str, *args: str) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LING_", "COMPOSE_"))}
        env.update(
            LING_COMPOSE_PROJECT=project,
            LING_COMPOSE_FILE=str(compose),
            LING_BACKUP_VIA_COMPOSE="1",
            LING_BACKUP_APP_IMAGE=self.image,
        )
        if name == "backup.sh":
            env.update(self._previous())
            env["LING_BACKUP_FAST"] = "1"
            env["LING_ROOT_KEY"] = self.key
        else:
            env["LING_DRILL_PARALLEL"] = "2"
            env["LING_DRILL_ROOT_KEY_FILE"] = str(self.private / compose.parent.name / "root.key")
        subprocess.run(
            ["bash", str(TOOLS / name), *args],
            env=env,
            check=True,
            timeout=3600,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def save(self, task: str) -> None:
        self.stopped()
        self.private.mkdir(mode=0o700, exist_ok=True)
        if self.private.is_symlink() or self.private.stat().st_mode & 0o077:
            raise Refused("backup_dir")
        private = self.private / task
        private.mkdir(mode=0o700)
        if private.stat().st_mode & 0o077:
            raise Refused("backup_dir")
        folder = self.root / task
        folder.mkdir(mode=0o700)
        if folder.stat().st_mode & 0o077:
            raise Refused("backup_dir")
        compose = folder / "backup.json"
        protocol.atomic_write_json(compose, self.compose, mode=0o600)
        for i, (src, digest) in enumerate(zip(self.inputs, self.hashes, strict=True)):
            dst = private / f"{i}-{src.name}"
            shutil.copyfile(src, dst)
            dst.chmod(0o600)
            if _digest(dst) != digest:
                raise Refused("backup")
        if self.key:
            key = private / "root-key.env"
            key.write_text(self.key)
            key.chmod(0o600)
            if key.read_text() != self.key:
                raise Refused("backup")
        try:
            self._script("backup.sh", compose, self.project, str(folder))
        finally:
            key = folder / "keys/root.key"
            if key.is_file():
                archived = private / "root.key"
                shutil.copyfile(key, archived)
                archived.chmod(0o600)
                if _digest(archived) != _digest(key):
                    raise Refused("backup")
                key.unlink()
        (manifest,) = folder.glob("manifest-*.txt")
        info = dict(line.split("=", 1) for line in manifest.read_text().splitlines())
        if (
            info.get("app_data_read") != "oneshot"
            or info.get("tombstones_state") != "ok"
            or info.get("media_state") not in ("present", "absent")
            or info.get("keys_env_set") != str(bool(self.key)).lower()
            or (not self.key and info.get("keys_root") != "present")
        ):
            raise Refused("backup")
        stamp = manifest.stem.removeprefix("manifest-")
        captured = {
            private / f"{i}-{src.name}": digest
            for i, (src, digest) in enumerate(zip(self.inputs, self.hashes, strict=True))
        }
        captured[manifest] = _digest(manifest)
        if self.key:
            captured[private / "root-key.env"] = hashlib.sha256(self.key.encode()).hexdigest()
        if info.get("keys_root") == "present":
            captured[private / "root.key"] = info["keys_root_sha256"]
        captured[folder / f"ling-{stamp}.dump"] = info["dump_sha256"]
        captured[folder / f"tombstones-{stamp}.txt"] = info["tombstones_sha256"]
        if info["media_state"] == "present":
            captured[folder / f"media-{stamp}.tar"] = info["media_sha256"]
        self.captured = captured

    def _check_files(self) -> None:
        if not self.captured or any(
            not path.is_file() or path.is_symlink() or _digest(path) != digest
            for path, digest in self.captured.items()
        ):
            raise Refused("backup")

    def drill(self, task: str) -> None:
        self._check_files()
        folder = self.root / task
        (dump,) = folder.glob("ling-*.dump")
        project = "ling-drill-" + task
        file = folder / "drill.json"
        service = {
            "image": self.db["Image"],
            "network_mode": "none",
            "environment": {"POSTGRES_USER": "ling", "POSTGRES_HOST_AUTH_METHOD": "trust"},
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "ling"],
                "interval": "1s",
                "timeout": "3s",
                "retries": 60,
            },
        }
        protocol.atomic_write_json(file, {"services": {"db": service}}, mode=0o600)
        plan = ["docker", "compose", "-p", project, "-f", str(file)]
        try:
            run(
                *plan, "up", "--wait", "--wait-timeout", "90", "--pull", "never", "--no-build", "db"
            )
            other = run(*plan, "ps", "-q", "db")
            if not other or other == self.db["Id"]:
                raise Refused("backup")
            self._script("restore_drill.sh", file, project, str(dump), "ling_drill")
            restored = json.loads(_sql(other, schema.FACTS, "ling_drill"))
            origin = self.chain[0]["previous"] if self.chain else schema.BEFORE
            if schema.revision(restored, getattr(self.runtime, "shapes", {})) != origin:
                raise Refused("backup")
            if self.chain:
                self.before = restored["shape"]
                self._chain_run(self.target, other, restored["cluster"], "ling_drill")
                result = json.loads(_sql(other, schema.FACTS, "ling_drill"))
                self.expected = result["shape"]
                head = self.chain[-1]["revision"]
                if not self.expected or schema.revision(result, {head: self.expected}) != head:
                    raise Refused("backup")
        finally:
            run(*plan, "down", "--volumes")
        self.stopped()
        self._check_files()
        for location in (folder, self.private / task):
            files = {}
            for path, digest in self.captured.items():
                if path.parent == location:
                    with path.open("rb") as stream:
                        os.fsync(stream.fileno())
                    files[path.name] = digest
            if not files:
                raise Refused("backup")
            receipt = location / "verified.json"
            protocol.atomic_write_json(receipt, {"files": files, "task": task}, mode=0o600)
            self.captured[receipt] = _digest(receipt)
        self.verified = True

    def _chain_run(self, target: str, container: str, cluster: str, db: str) -> None:
        self.runtime.source.verify(target)
        steps = self.runtime.path(target) / "migrations/versions"
        if self.graph and schema.graph_digest(steps) != self.graph["digest"]:
            raise Refused("schema")
        for step in [] if self.graph else self.chain:
            if _digest(steps / (step["revision"] + ".py")) != step["digest"] or (
                step["sql"] is None
                and self.runtime.config.get("approved_migrations", {}).get(step["revision"] + ".py")
                != step["digest"]
            ):
                raise Refused("schema")
        if db == "ling" and (not self.expected or not self.before):
            raise Refused("backup")
        self._migrate(
            container,
            steps,
            "/steps",
            dict(
                url=self.url if db == "ling" else "postgresql+asyncpg://ling@db:5432/ling",
                cluster=cluster,
                database=db,
                chain=self.chain,
                graph=self.graph,
                before=self.before,
                expected=self.expected or None,
            ),
        )

    def migrate(self, target: str, cluster: str) -> None:
        self.stopped()
        if not self.verified:
            raise Refused("backup")
        self._check_files()
        if self.chain:
            if (
                target != self.target
                or database(self.runtime, cluster)[1] != self.chain[0]["previous"]
            ):
                raise Refused("database")
            self._chain_run(target, self.db["Id"], cluster, "ling")
            return
        step = self.runtime.path(target) / schema.STEP
        if (
            _digest(step) != schema.STEP_SHA256
            or database(self.runtime, cluster)[1] != schema.BEFORE
        ):
            raise Refused("database")
        self._migrate(self.db["Id"], step, "/step.py", dict(url=self.url, cluster=cluster))

    def _migrate(self, container: str, step: Path, location: str, settings: dict[str, Any]) -> None:
        run_migration(self.image, self.project, container, step, location, settings)


def run_migration(
    image: str, project: str, container: str, step: Path, location: str, settings: dict[str, Any]
) -> None:
    """Stream the installed script. Its container path need not exist on the Docker host."""
    tool = Path(schema.__file__).read_bytes()
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--name",
            "ling-migrate-" + project,
            "--pull",
            "never",
            "--network",
            "container:" + container,
            "--read-only",
            "--security-opt",
            "no-new-privileges",
            "--cap-drop",
            "ALL",
            "--entrypoint",
            "python",
            "-v",
            f"{step}:{location}:ro",
            image,
            "-I",
            "-B",
            "-c",
            "import sys; exec(compile(sys.stdin.buffer.read(int(sys.argv[1])), '/migrate.py', 'exec'))",
            str(len(tool)),
        ],
        check=True,
        timeout=600,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        input=tool + json.dumps(settings).encode(),
    )
