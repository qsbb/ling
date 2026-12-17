"""Ephemeral mounts owned by a single launch. The lease is outside the mount."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ling.capabilities.agent_protocol import require

logger = logging.getLogger(__name__)
PREFIX = "ling-agent-"
CLI_TIMEOUT = 2.5


def _private_dir(path: Path) -> bool:
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.geteuid()
        and os.access(path, os.R_OK | os.W_OK | os.X_OK)
    )


def scratch_root(*, create=False) -> Path:
    value = os.environ.get("LING_WORK_RUNNER_DIR", "")
    if os.name != "posix":
        raise ValueError("workspace_unavailable")
    root = Path(value) if value else Path(tempfile.gettempdir()) / f"ling-workers-{os.geteuid()}"
    if not root.is_absolute() or "," in str(root) or "\x00" in str(root):
        raise ValueError("workspace_unavailable")
    try:
        if not value:
            if create:
                root.mkdir(mode=0o700, exist_ok=True)
            elif not root.exists():
                return root
        if _private_dir(root):
            return root
    except OSError:
        pass
    raise ValueError("workspace_unavailable")


async def finish(proc, timeout: float) -> bool:
    """Drain while waiting. A full stdout pipe can otherwise block wait even after exit."""
    proc.stdin.close()
    try:
        async with asyncio.timeout(timeout):
            while await proc.stdout.read(65536):
                await asyncio.sleep(0)
            await proc.wait()
            return True
    except TimeoutError:
        return False


async def kill(proc) -> bool:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    return await finish(proc, 2)


async def _control(spawn, args) -> str:
    """Only tiny local runtime replies are needed. Never persist their text."""
    proc = None
    try:
        async with asyncio.timeout(CLI_TIMEOUT):
            proc = await spawn(args)
            proc.stdin.close()
            response = bytearray()
            while chunk := await proc.stdout.read(1024):
                response.extend(chunk)
                require(len(response) <= 1024)
            require(await proc.wait() == 0)
            return response.decode("ascii").strip()
    finally:
        if proc and proc.returncode is None:
            await kill(proc)


def _endpoint(engine: str) -> str:
    # Recheck in the original CLI context. An empty list on another host proves nothing.
    keys = (
        ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")
        if engine == "docker"
        else (
            "CONTAINER_HOST",
            "CONTAINER_CONNECTION",
            "PODMAN_CONNECTIONS_CONF",
            "XDG_RUNTIME_DIR",
        )
    )
    return hashlib.sha256(json.dumps([os.environ.get(k) for k in keys]).encode()).hexdigest()


@dataclass
class Workspace:
    root: Path
    engine: str
    operation: str | None
    endpoint: str
    closed: bool = True

    @property
    def label(self):
        return "io.ling.launch=" + self.root.name.removeprefix(PREFIX)

    @property
    def cidfile(self):
        return self.root / "container.id"

    def start(self):
        # A version query and a protocol probe run in sequence. Each needs a new CID.
        require(self.closed)
        self.cidfile.unlink(missing_ok=True)
        self.closed = False
        return ["--label=" + self.label, "--cidfile=" + str(self.cidfile)]

    async def stop(self, spawn) -> bool:
        if self.endpoint != _endpoint(self.engine):
            return False
        check = [
            self.engine,
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            "label=" + self.label,
        ]
        try:
            cid = await _control(spawn, check)
            if cid:
                # A container name alone cannot establish which instance we own.
                with _open(self.cidfile) as observed:
                    if not re.fullmatch("[0-9a-f]{64}", cid) or _read(observed).strip() != cid:
                        return False
                await _control(spawn, [self.engine, "rm", "-f", cid])
                if await _control(spawn, check):
                    return False
            self.closed = True
            return True
        except Exception:
            return False

    def clear(self):
        work = self.root / "work"
        if work.exists():
            shutil.rmtree(work)

    def retire(self):
        self.cidfile.unlink(missing_ok=True)
        (self.root / "lease").unlink()
        self.root.rmdir()


def _open(path: Path):
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")


def _read(source) -> str:
    info = os.fstat(source.fileno())
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and info.st_size <= 512
    )
    return source.read(513).decode("ascii")


@contextlib.contextmanager
def allocate(
    engine: str, operation: str | None, on_stop: Callable[[], None] | None
) -> Iterator[Workspace]:
    import fcntl

    launch = uuid.uuid4().hex
    workspace = Workspace(
        scratch_root(create=True) / (PREFIX + launch), engine, operation, _endpoint(engine)
    )
    workspace.root.mkdir(mode=0o700)
    with (workspace.root / "lease").open("x") as marker:
        fcntl.flock(marker, fcntl.LOCK_EX)
        json.dump([1, launch, engine, operation, workspace.endpoint], marker)
        marker.flush()
        try:
            yield workspace
        finally:
            workspace.clear()
            if workspace.closed:
                workspace.retire()
                if on_stop:
                    on_stop()


@contextlib.contextmanager
def _orphan(root: Path) -> Iterator[Workspace]:
    """A second worker cannot collect a live launch, even during a long invocation."""
    import fcntl

    require(_private_dir(root))
    path = root / "lease"
    with _open(path) as marker:
        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        version, launch, engine, operation, endpoint = json.loads(_read(marker))
        require(version == 1 and root.name == PREFIX + launch and engine in {"docker", "podman"})
        require(operation is None or re.fullmatch("[a-zA-Z0-9_-]{1,75}", operation))
        require(re.fullmatch("[0-9a-f]{64}", endpoint))
        yield Workspace(root, engine, operation, endpoint, closed=False)


async def recover(spawn, notify) -> int:
    """Retry only local teardown. Never submit work or infer the outcome of an assignment."""
    base = scratch_root()
    if not base.exists():
        return 0
    count = pending = 0
    for root in base.iterdir():
        if not re.fullmatch(PREFIX + "[0-9a-f]{32}", root.name):
            continue
        try:
            with _orphan(root) as lease:
                try:
                    stopped = await lease.stop(spawn)
                finally:
                    lease.clear()
                if not stopped:
                    pending += 1
                    continue
                if lease.operation:
                    await notify(lease.operation)
                lease.retire()
                count += 1
        except (BlockingIOError, FileNotFoundError):
            continue
        except Exception:
            # Malformed, unavailable or unconfirmed records stay isolated for inspection.
            pending += 1
    if pending:
        logger.warning("还有 %s 处助手工作目录待核对", pending)
    return count
