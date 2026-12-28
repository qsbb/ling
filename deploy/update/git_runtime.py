"""Docker Compose adapter for a single source-mounted API and worker."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from ling.updates import protocol

from . import git_environment
from .git_source import MANIFEST, GitSource, Refused, manifest, run

# Probe the same working directory and module resolution used at boot.
PROBE = """import hashlib, importlib.util, json, os, pathlib, ling
root=pathlib.Path("/app")
print(json.dumps([os.getenv("LING_COMMIT"),str(pathlib.Path(ling.__file__).resolve()),
    importlib.util.find_spec("ling.worker").origin, (root/".revision").read_text().strip(),
    hashlib.sha256((root/"web/.ling-web-manifest.json").read_bytes()).hexdigest()]))"""


# Run as the API user. Check that the shared group, mount flags and settings
# really let this container use the channel after Compose has merged overlays.
CHANNEL_PROBE = """import os, pathlib, sys
req=pathlib.Path(os.environ['LING_UPDATE_REQUESTS_DIR'])
status=pathlib.Path(os.environ['LING_UPDATE_STATUS_DIR'])
sys.exit(0 if (req.is_dir() and os.access(req, os.W_OK | os.X_OK)
    and os.access(status/"git-update.json", os.R_OK) and not os.access(status, os.W_OK)
    and not (status/"status.json").exists()
    and not os.environ.get("LING_APP_IMAGE") and os.environ.get("LING_RUN_MIGRATIONS")!="0"
    and os.environ.get("LING_UPDATE_ENABLED")=="0"
    and os.environ.get("LING_GIT_UPDATE_ENABLED")=="1"
    and os.environ.get("LING_WEB_DIST")=="/app/web") else 1)"""


class ComposeRuntime:
    def __init__(self, config: dict[str, Any], source: GitSource):
        self.source = source
        self.config = config
        self.base = ["docker", "compose", "-p", config["project"], "--env-file", config["env_file"]]
        for path in config["compose_files"]:
            self.base.extend(["-f", path])
        self.original = config["initial_commit"]
        self.managed = False
        self.guarded = False
        self.chain: list[dict[str, Any]] = []
        self.graph: dict[str, Any] | None = None
        self.shapes: dict[str, str] = {}
        self.next_commit = ""
        self.boot = source.root / "startup"
        self.initial = Path(config["initial_snapshot"])
        self.api_url = config.get("api_url") or f"http://127.0.0.1:{int(config['port'])}"
        self.layout = config.get("managed_layout")
        self.services = ("app",) if self.layout == "combined" else ("api", "worker")

    def overlay(self, rev: str) -> Path:
        suffix = "-" + self.layout if self.layout else ""
        return self.source.root / (rev + suffix + ".compose.json")

    def publish(self, rev: str, guard: dict, version: str) -> None:
        from deploy.maintenance.installation import read_runtime, runtime_file
        from deploy.maintenance.layout import layout_permit

        env = Path(self.config["env_file"])
        runtime = read_runtime(env, self.config["project"])
        if (
            not runtime
            or runtime.get("git_root") != str(self.source.root)
            or runtime.get("layout") != self.layout
        ):
            raise Refused("deployment")
        overlay = str(self.overlay(rev))
        runtime.update(
            commit=rev,
            guard=guard,
            migration=guard["schema"],
            version=version or runtime["version"],
            files=[*self.config["compose_files"], overlay],
            git_overlay=overlay,
            app_image=self._container("api")["Image"],
        )
        protocol.atomic_write_json(runtime_file(env), runtime, mode=0o600)
        layout_permit(runtime, "open")

    def _service(self, role: str) -> str:
        return "app" if self.layout == "combined" and role in ("api", "worker") else role

    def _exec(self, container: str, *args: str) -> str:
        user = ["--user", "10001:10001"] if self.layout == "combined" else []
        return run("docker", "exec", *user, container, *args)

    def deployment_id(self, *, images: bool = False) -> str:
        identity = hashlib.sha256(self.config["project"].encode())
        for name in [self.config["env_file"], *self.config["compose_files"]]:
            identity.update(
                os.fsencode(name) + b"\0" + hashlib.sha256(Path(name).read_bytes()).digest()
            )
        for role in (*self.services, "db"):
            live = self._container(role)
            if images:
                identity.update(live["Image"].encode())
            for mount in sorted(live["Mounts"], key=lambda item: item["Destination"]):
                if mount.get("Type") == "volume":
                    identity.update(mount["Name"].encode() + b"\0" + mount["Destination"].encode())
        return identity.hexdigest()

    def _initial_mount(self, rev: str) -> bool:
        # A bootstrap may replace only the Compose overlay, keeping the same commit.
        return not self.managed and rev == self.original

    def path(self, rev: str) -> Path:
        return self.initial if self._initial_mount(rev) else self.source.path(rev)

    def plan(self, rev: str) -> list[str]:
        if self._initial_mount(rev):
            return self.base
        snap = self.source.path(rev)
        environment = git_environment.record(self.source, rev)
        overrides = {}
        for role in self.services:
            service: dict[str, Any] = {
                "working_dir": "/app",
                "labels": {"local.ling.source.commit": rev},
                "environment": {
                    "LING_COMMIT": rev,
                    "PYTHONPATH": "/app/src:/app",
                    "LING_APP_IMAGE": "",
                },
                "volumes": [f"{snap}:/app:ro"],
            }
            if environment:
                service["image"] = environment["image"]
            if self.guarded:
                if not self.layout:
                    service["entrypoint"] = ["python", "-I", "-B", "/run/ling-boot/git_boot.py"]
                    service["command"] = [role]
                service["volumes"].append(f"{self.boot}:/run/ling-boot:ro")
            if role in ("api", "app"):
                service["environment"].update(
                    LING_GIT_UPDATE_ENABLED="1",
                    LING_WEB_DIST="/app/web",
                    LING_UPDATE_ENABLED="0",
                    LING_RUN_MIGRATIONS="",
                    LING_UPDATE_REQUESTS_DIR="/run/ling-update/requests",
                    LING_UPDATE_STATUS_DIR="/run/ling-update/status",
                )
                service["volumes"].extend(
                    [
                        self.config["requests"] + ":/run/ling-update/requests:rw",
                        self.config["status"] + ":/run/ling-update/status:ro",
                    ]
                )
            overrides[role] = service
        overlay = self.overlay(rev)
        protocol.atomic_write_json(overlay, {"services": overrides}, mode=0o600)
        return [*self.base, "-f", str(overlay)]

    def _container(self, role: str) -> dict[str, Any]:
        # A failed candidate is intentionally stopped. Inspect its identity
        # and mounts as well. Callers that require health check State explicitly.
        ids = run(*self.base, "ps", "-a", "-q", self._service(role)).splitlines()
        if len(ids) != 1:
            raise Refused("runtime")
        return json.loads(run("docker", "inspect", ids[0]))[0]

    def progress_address(self) -> tuple[str, int] | None:
        address = self.config.get("maintenance_bind")
        if not address:
            return None
        bind = (address, int(self.config["port"]))
        ports = self._container("api")["HostConfig"]["PortBindings"]
        if not any(
            (binding["HostIp"] or "0.0.0.0", int(binding["HostPort"])) == bind
            for binding in ports.get("6520/tcp") or []
        ):
            raise Refused("deployment")
        return bind

    def preflight(self, rev: str, *, attaching: bool = False) -> None:
        # Compose resolution can depend on the environment and file locations.
        # A changed image/volume or service configuration must be reviewed separately.
        plan = json.loads(run(*self.plan(rev), "config", "--format", "json"))
        for role in self.services:
            live = self._container(role)
            spec = plan["services"][role]
            data = next(m for m in spec["volumes"] if m["target"] == "/data")
            volume = plan["volumes"][data["source"]]["name"]
            if not any(
                m.get("Name") == volume and m["Destination"] == "/data" for m in live["Mounts"]
            ):
                raise Refused("runtime")
            env = git_environment.record(self.source, rev)
            if (
                spec["image"] != (env["image"] if env else live["Config"]["Image"])
                or run("docker", "image", "inspect", "--format", "{{.Id}}", spec["image"])
                != (env["image"] if env else live["Image"])
                or (not attaching and spec["entrypoint"] != live["Config"]["Entrypoint"])
                or (not attaching and (spec.get("command") or []) != (live["Config"]["Cmd"] or []))
            ):
                raise Refused("incompatible")
            if self.guarded and (
                (
                    not self.layout
                    and (
                        spec["entrypoint"] != ["python", "-I", "-B", "/run/ling-boot/git_boot.py"]
                        or spec["command"] != [role]
                    )
                )
                or not any(
                    v["target"] == "/run/ling-boot"
                    and v.get("read_only")
                    and v["source"] == str(self.boot)
                    for v in spec["volumes"]
                )
            ):
                raise Refused("bridge")
            if role in ("api", "app"):
                planned = {(int(p["published"]), int(p["target"])) for p in spec["ports"]}
                bound = {
                    (int(binding["HostPort"]), int(key.split("/")[0]))
                    for key, bindings in live["HostConfig"]["PortBindings"].items()
                    for binding in bindings or []
                }
                if planned != bound:
                    raise Refused("incompatible")
            live_env = dict(item.split("=", 1) for item in live["Config"]["Env"] if "=" in item)
            mutable = {
                "LING_COMMIT",
                "LING_WEB_DIST",
                "LING_UPDATE_ENABLED",
                "LING_GIT_UPDATE_ENABLED",
                "LING_UPDATE_STATUS_DIR",
                "LING_UPDATE_REQUESTS_DIR",
                "LING_RUN_MIGRATIONS",
                "LING_APP_IMAGE",
                "PYTHONPATH",
            }
            keys = set(spec["environment"]) | {k for k in live_env if k.startswith("LING_")}
            if any(live_env.get(k) != spec["environment"].get(k) for k in keys - mutable):
                raise Refused("incompatible")
            if not any(
                v["target"] == "/app" and v.get("read_only") and v["source"] == str(self.path(rev))
                for v in spec["volumes"]
            ):
                raise Refused("runtime")

    def switch(self, rev: str) -> None:
        plan = self.plan(rev)
        run(*plan, "stop", "--timeout", "75" if self.layout else "60", *self.services, timeout=150)
        run(
            *plan,
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            *self.services,
            timeout=150,
        )

    def stop_writers(self) -> None:
        run(
            *self.base,
            "stop",
            "--timeout",
            "75" if self.layout else "60",
            *self.services,
            timeout=150,
        )
        self.check_stopped()

    def check_stopped(self, *, require_clean_exit: bool = True) -> None:
        for role in self.services:
            ids = run(*self.base, "ps", "-a", "-q", role).splitlines()
            if len(ids) != 1:
                raise Refused("stopped")
            state = json.loads(run("docker", "inspect", ids[0]))[0]["State"]
            if state["Status"] != "exited" or (
                require_clean_exit and state["ExitCode"] not in (0, 143)
            ):
                raise Refused("stopped")

    def wait_checked(self, rev: str, task: str) -> None:
        environment = git_environment.record(self.source, rev)
        for role in ("api", "worker"):
            deadline = time.monotonic() + 45
            marker = f"LING_SOURCE_CHECKED {role} {rev} {task}"
            while True:
                container = self._container(role)
                if environment and container["Image"] != environment["image"]:
                    raise Refused("dependencies")
                if container["Config"]["Labels"].get("local.ling.source.commit") != rev or not any(
                    m["Destination"] == "/app"
                    and m["Source"] == str(self.path(rev))
                    and not m["RW"]
                    for m in container["Mounts"]
                ):
                    raise Refused("runtime")
                if not any(
                    m["Destination"] == "/run/ling-boot"
                    and not m["RW"]
                    and m["Source"] == str(self.boot)
                    for m in container["Mounts"]
                ):
                    raise Refused("bridge")
                if marker in run("docker", "logs", "--tail", "20", container["Id"]).splitlines():
                    break
                if time.monotonic() >= deadline:
                    raise Refused("runtime")
                time.sleep(0.5)

    def verify(self, rev: str) -> None:
        snap = self.path(rev)
        if not self._initial_mount(rev):
            self.source.verify(rev)
        env = git_environment.record(self.source, rev)
        expected = [
            rev,
            "/app/src/ling/__init__.py",
            "/app/src/ling/worker.py",
            rev,
            manifest(snap),
        ]
        for role in self.services:
            c = self._container(role)
            if env and c["Image"] != env["image"]:
                raise Refused("dependencies")
            if (
                env.get("version")
                and self._exec(
                    c["Id"],
                    "python",
                    "-c",
                    "import importlib.metadata as m,ling; print(m.version('ling'),ling.__version__)",
                )
                != env["version"] + " " + env["version"]
            ):
                raise Refused("version")
            if not c["State"]["Running"] or c["State"].get("Health", {}).get("Status") != "healthy":
                raise Refused("runtime")
            if not any(
                m["Destination"] == "/app" and m["Source"] == str(snap) and not m["RW"]
                for m in c["Mounts"]
            ):
                raise Refused("runtime")
            if json.loads(self._exec(c["Id"], "python", "-c", PROBE)) != expected:
                raise Refused("runtime")
            if not self._initial_mount(rev):
                if self.guarded and not any(
                    m["Destination"] == "/run/ling-boot"
                    and m["Source"] == str(self.boot)
                    and not m["RW"]
                    for m in c["Mounts"]
                ):
                    raise Refused("bridge")
                if c["Config"]["Labels"].get("local.ling.source.commit") != rev:
                    raise Refused("runtime")
                if role in ("api", "app"):
                    for key, rw in (("status", False), ("requests", True)):
                        if not any(
                            m["Destination"] == "/run/ling-update/" + key
                            and m["Source"] == self.config[key]
                            and m["RW"] is rw
                            for m in c["Mounts"]
                        ):
                            raise Refused("runtime")
                    if self.layout == "combined":
                        run(
                            "docker",
                            "exec",
                            c["Id"],
                            "python",
                            "-I",
                            "-S",
                            "-c",
                            "import os; os.setgroups(list(map(int,os.environ['LING_PROCESS_API_GROUPS'].split(',')))); "
                            "os.setgid(10001); os.setuid(10001); " + CHANNEL_PROBE,
                        )
                    else:
                        run("docker", "exec", c["Id"], "python", "-c", CHANNEL_PROBE)
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with client.open(self.api_url + "/readyz", timeout=4) as response:
            if response.status != 200:
                raise Refused("runtime")
        files = json.loads((snap / "web" / MANIFEST).read_bytes())["dist_files"]
        for name, digest in files.items():
            with client.open(
                self.api_url + ("/" if name == "index.html" else "/" + name), timeout=6
            ) as response:
                if hashlib.sha256(response.read()).hexdigest() != digest:
                    raise Refused("runtime")

    def worker_started(self) -> bool:
        """Require this worker's startup event, not just its database health check."""
        worker = self._container("worker")
        started = protocol.parse_iso_timestamp(worker["State"].get("StartedAt"))
        if self.layout == "combined":
            detail = json.loads(
                run("docker", "exec", worker["Id"], "cat", "/run/ling-state/state.json")
            )["roles"]["worker"]
            if not detail.get("pid") or detail.get("stopping"):
                return False
            started = protocol.parse_iso_timestamp(detail.get("started_at"))
        if not started or not worker["State"]["Running"]:
            return False
        query = f"""SELECT EXISTS (SELECT FROM public.console_events
            WHERE diag_time >= '{started.isoformat()}'::timestamptz
            AND payload->>'process' = 'worker' AND payload->>'domain' = 'service'
            AND payload->>'action' = 'worker'
            AND ((payload->>'stage' = 'startup' AND payload->>'outcome' = 'started') OR
                 (payload->>'stage' = 'main_poll' AND payload->>'outcome' = 'running')))"""
        return (
            run(
                "docker",
                "exec",
                self._container("db")["Id"],
                "psql",
                "-X",
                "-U",
                "ling",
                "-d",
                "ling",
                "-tAc",
                query,
                timeout=10,
            )
            == "t"
        )

    def wait_ready(self, rev: str) -> None:
        deadline = time.monotonic() + 90
        while True:
            try:
                self.verify(rev)
                self.preflight(rev)
                if self.guarded and not self.worker_started():
                    raise Refused("runtime")
                if self.config.get("require_boot_marker"):
                    expected = hashlib.sha256(
                        (self.path(rev) / "src/ling/kernel/turn.py").read_bytes()
                    ).hexdigest()
                    for role in ("api", "worker"):
                        container = self._container(role)
                        marker = (
                            f"LING_SOURCE_READY {role} {rev} /app/src/ling/__init__.py {expected}"
                        )
                        logs = run("docker", "logs", "--since", "180s", container["Id"])
                        if marker not in logs.splitlines():
                            raise Refused("runtime")
                return
            except (Refused, OSError, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)
