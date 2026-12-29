"""Linux PID 1 for a single Ling application. Only the two unprivileged children run app code.

Start the manager with python -I -S -B. The code and the layout permit are
mounted read-only. State belongs to root on a private tmpfs, never to /data.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import runpy
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = Path("/run/ling-state")
CHANNEL = Path("/run/ling-update")
PERMIT = HERE / "active.json"
GIT = Path("/run/ling-boot/git_boot.py")
ROLES = ("api", "worker")
BUSINESS = 10001
# The restart policy and grace period match the application Compose defaults.
RESTART_DELAY = 2
RESTART_LIMIT = 5
STOP_SECONDS = 60


def now() -> str:
    return datetime.now(UTC).isoformat()


def permit() -> dict:
    record = json.loads(PERMIT.read_bytes())
    if (
        record["generation"] != os.environ["LING_PROCESS_GENERATION"]
        or record["project"] != os.environ["LING_PROCESS_PROJECT"]
        or record["layout"] != os.environ["LING_PROCESS_LAYOUT"]
        or record["mode"] not in ("check", "open")
    ):
        raise RuntimeError("Inactive application layout")
    if not GIT.is_file() and record["commit"] != os.environ.get("LING_COMMIT", ""):
        raise RuntimeError("Application revision changed")
    return record


async def database(record: dict) -> None:
    import asyncpg

    url = os.environ["LING_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    db = await asyncpg.connect(url, timeout=5)
    try:
        observed = await db.fetchrow(
            "SELECT system_identifier::text, current_database(), "
            "(SELECT version_num FROM public.alembic_version) FROM pg_control_system()",
            timeout=5,
        )
        if tuple(observed) != (record["cluster"], "ling", record["schema"]):
            raise RuntimeError("Application database changed")
    finally:
        await db.close()


def role_environment(role: str, source: dict[str, str]) -> dict[str, str]:
    if role not in ROLES:
        raise ValueError("Invalid role")
    env = source.copy()
    if role == "worker":
        for key in tuple(env):
            if key.startswith(("LING_UPDATE_", "LING_GIT_UPDATE_")) or key in (
                "LING_RUN_MIGRATIONS",
                "LING_PORT",
                "LING_BACKUP_DIR",
                "LING_PROCESS_API_GROUPS",
            ):
                env.pop(key)
    else:
        env.pop("LING_WORK_RUNNER_DIR", None)
    return env


def run_role(role: str) -> None:
    if role not in ROLES or os.geteuid() != BUSINESS:
        raise RuntimeError("Unexpected application identity")
    # A root PID 1 receives HOME=/root from Docker. Restore the image
    # user's actual home before drivers search their per-user defaults.
    import pwd

    os.environ["HOME"] = pwd.getpwuid(BUSINESS).pw_dir
    # Both roles need the existing 0600 root key and OneBot socket. Only the
    # API inherits the group allowed to traverse the channel parent. Keep
    # another same-uid process from walking this process's open descriptors.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0):  # PR_SET_DUMPABLE
        raise RuntimeError("Cannot isolate application descriptors")
    if os.environ["LING_PROCESS_LAYOUT"] == "combined":
        write = os.access(CHANNEL / "requests", os.W_OK | os.X_OK)
        read = os.access(CHANNEL / "status", os.R_OK | os.X_OK)
        if (
            write != (role == "api")
            or read != (role == "api")
            or os.access(CHANNEL / "status", os.W_OK)
        ):
            raise RuntimeError("Wrong role access to maintenance channel")
        print("LING_ROLE_ACCESS", role, "requests" if write else "isolated", flush=True)
    record = permit()
    if record["mode"] == "check" or not GIT.is_file():
        asyncio.run(database(record))
    if record["mode"] == "check":
        print("LING_LAYOUT_CHECKED", role, record["generation"], flush=True)
        while True:
            current = permit()
            if current == {**record, "mode": "open"}:
                break
            if current != record:
                raise RuntimeError("Layout changed while checking")
            time.sleep(0.25)
        if not GIT.is_file():
            asyncio.run(database(record))
    if GIT.is_file():
        sys.argv = [str(GIT), role]
        runpy.run_path(str(GIT), run_name="__main__")
        return
    # Older source APIs also use the image entrypoint's migration flag to
    # infer the update channel. This launcher has already checked the database
    # and starts uvicorn directly. Keep the flag in Compose for offline checks.
    if os.environ.get("LING_PROCESS_SOURCE") == "source":
        os.environ.pop("LING_RUN_MIGRATIONS", None)
    # Match the image entrypoint. Migration belongs exclusively to maintenance.
    sys.path.insert(0, "/app")
    if role == "worker":
        sys.argv = ["ling.worker"]
        runpy.run_module("ling.worker", run_name="__main__")
    else:
        import uvicorn

        uvicorn.run(
            "ling.app:app",
            host="0.0.0.0",
            port=int(os.environ.get("LING_PORT", "6520")),
            proxy_headers=True,
            forwarded_allow_ips=os.environ.get(
                "LING_FORWARDED_ALLOW_IPS", "127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
            ),
            server_header=False,
        )


@dataclass
class Role:
    name: str
    process: subprocess.Popen | None = None
    generation: int = 0
    failures: int = 0
    started_at: str = ""
    started: float = 0
    retry: float = 0
    deadline: float = 0
    last_exit: int | None = None
    requested: bool = False
    forced: bool = False
    restart_task: str = ""

    def start(self) -> None:
        env = role_environment(self.name, dict(os.environ))
        groups = (
            [int(g) for g in env["LING_PROCESS_API_GROUPS"].split(",")]
            if self.name == "api"
            else []
        )
        self.started_at = now()
        self.started = time.monotonic()
        self.generation += 1
        self.process = subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "role", self.name],
            cwd="/app",
            env=env,
            user=BUSINESS,
            group=BUSINESS,
            extra_groups=groups,
            start_new_session=True,
        )
        self.retry = 0
        self.deadline = 0
        self.requested = False
        self.forced = False
        print("LING_ROLE_STARTED", self.name, self.generation, self.process.pid, flush=True)

    def stop(self, *, restart: bool) -> None:
        self.requested = restart
        if self.process and not self.deadline:
            self.deadline = time.monotonic() + STOP_SECONDS
            self.process.terminate()
        if restart:
            self.failures = 0
            self.retry = 0

    def tick(self, stopping: bool) -> bool:
        instant = time.monotonic()
        if self.process:
            code = self.process.poll()
            if code is None:
                if self.deadline and instant >= self.deadline:
                    self.forced = True
                    self.process.kill()
                return False
            self.last_exit = code
            print("LING_ROLE_EXITED", self.name, code, flush=True)
            self.process = None
            self.deadline = 0
            if not stopping and not self.requested:
                self.failures = (self.failures if instant - self.started < STOP_SECONDS else 0) + 1
                self.retry = instant + RESTART_DELAY
            return True
        if not stopping and self.failures <= RESTART_LIMIT and instant >= self.retry:
            self.start()
            return True
        return False

    def view(self) -> dict:
        return dict(
            pid=self.process.pid if self.process else None,
            generation=self.generation,
            started_at=self.started_at,
            last_exit=self.last_exit,
            stopping=bool(self.deadline),
            failures=self.failures,
            failed=self.failures > RESTART_LIMIT,
            forced=self.forced,
            restart_task=self.restart_task,
        )


def request_worker_restart(task: str, generation: int, started_at: str) -> None:
    """Publish a complete request on the supervisor's private tmpfs."""
    path = RUN / f"restart-{os.getpid()}.tmp"
    path.write_text(json.dumps([task, generation, started_at]))
    path.replace(RUN / "restart-worker.json")


def take_worker_restart(worker: Role) -> bool:
    request = RUN / "restart-worker.json"
    if not request.exists():
        return False
    claimed = RUN / "claimed-worker.json"
    request.replace(claimed)
    try:
        task, generation, started_at = json.loads(claimed.read_bytes())
    finally:
        claimed.unlink()
    if (
        task == worker.restart_task
        or generation != worker.generation
        or started_at != worker.started_at
    ):
        return False
    worker.restart_task = task
    worker.stop(restart=True)
    return True


def supervise() -> int:
    if os.geteuid() != 0 or os.environ["LING_PROCESS_LAYOUT"] != "combined":
        raise RuntimeError("Unexpected supervisor identity")
    roles = {r: Role(r) for r in ROLES}
    stopping = False
    stopping_roles: set[str] = set()
    restart = set()

    def handle(sig: int, _frame: object) -> None:
        nonlocal stopping
        if sig in (signal.SIGINT, signal.SIGTERM):
            stopping = True
        else:
            restart.add("worker" if sig == signal.SIGUSR1 else "api")

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1, signal.SIGUSR2):
        signal.signal(sig, handle)
    permit()
    closed = False
    while True:
        changed = False
        if stopping and not closed:
            for role in roles.values():
                if role.process:
                    stopping_roles.add(role.name)
                role.stop(restart=False)
            closed = changed = True
        if not stopping and take_worker_restart(roles["worker"]):
            changed = True
        while restart and not stopping:
            roles[restart.pop()].stop(restart=True)
            changed = True
        for role in roles.values():
            changed = role.tick(stopping) or changed
        # Reap adopted grandchildren after their direct parent exited.
        if os.getpid() == 1:
            while True:
                try:
                    child = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                except ChildProcessError:
                    break
                if not child or any(
                    r.process and child.si_pid == r.process.pid for r in roles.values()
                ):
                    break
                os.waitpid(child.si_pid, os.WNOHANG)
        if changed:
            tmp = RUN / "state.tmp"
            tmp.write_text(
                json.dumps(dict(observed_at=now(), roles={k: v.view() for k, v in roles.items()}))
            )
            tmp.replace(RUN / "state.json")
        if stopping and not any(r.process for r in roles.values()):
            return int(
                any(
                    r.forced or r.last_exit not in (0, -signal.SIGTERM, 143, None)
                    for r in roles.values()
                    if r.name in stopping_roles
                )
            )
        time.sleep(0.2)


if __name__ == "__main__":
    if sys.argv[1:] == ["supervise"]:
        sys.exit(supervise())
    if len(sys.argv) == 5 and sys.argv[1] == "restart-worker":
        request_worker_restart(sys.argv[2], int(sys.argv[3]), sys.argv[4])
        sys.exit(0)
    if len(sys.argv) == 3 and sys.argv[1] == "role":
        run_role(sys.argv[2])
    else:
        sys.exit("Expected supervise or role api|worker")
