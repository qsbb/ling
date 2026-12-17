"""Operator-bound local OCI host. Per-run resource limits and no shared agent home."""

import asyncio
import contextlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ling.capabilities.agent_protocol import ADAPTERS, ProtocolError, Stream, require
from ling.ports.agent import AgentRequest


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    engine: Literal["podman", "docker"] = "podman"
    image: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}$")
    provider: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,80}$")
    model: str = Field(pattern=r"^[a-zA-Z0-9_.:/-]{1,120}$")
    network: str = Field(default="none", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")
    credentials: Path | None = None
    headless: bool = False


def binding(name):
    if name not in {"codex", "pi", "dsh"}:
        return None
    try:
        raw = json.loads(os.environ.get("LING_WORK_RUNNERS", "{}"))
        spec = Binding.model_validate(raw[name])
        if spec.network in {"host", "bridge", "default"} or not shutil.which(spec.engine):
            return None
        if spec.credentials and (
            not spec.credentials.is_absolute() or not spec.credentials.is_file()
        ):
            return None
        return spec
    except (KeyError, TypeError, ValidationError, ValueError, OSError):
        return None


def protocol(name, spec):
    return "headless" if name == "dsh" and spec.headless else name


def command(name, spec, container, folder, *, version=False):
    native = {
        "codex": ["app-server"],
        "pi": [
            "--mode",
            "rpc",
            "--no-extensions",
            "--no-skills",
            "--no-prompt-templates",
            "--provider",
            spec.provider,
            "--model",
            spec.model,
            "--tools",
            "read,write,edit",
        ],
        "dsh": ["--profile", "headless", "--patch", "/work/.ling-route.yml", "--json", "-"]
        if spec.headless
        else ["--profile", "sdk"],
    }
    args = [
        spec.engine,
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--name",
        container,
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--pids-limit=96",
        "--memory=1g",
        "--cpus=1",
        "--read-only",
        "--tmpfs=/tmp:rw,nosuid,nodev,size=128m",
        "--env=HOME=/tmp",
        "--env=CODEX_HOME=/tmp/codex",
        "--env=DSH_HOME=/tmp/dsh",
        "--network=" + spec.network,
        "--workdir=/work",
        "--mount=type=bind,src=" + folder + ",dst=/work",
    ]
    if spec.credentials:
        args.extend(["--env-file", str(spec.credentials)])
    return [*args, "--entrypoint", name, spec.image, *(["--version"] if version else native[name])]


def collect(folder):
    # The process has exited. Read a single fixed regular file as data, never execute or render HTML.
    try:
        fd = os.open(
            os.path.join(folder, "result.txt"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 64000)
        data = stream.read(64001).decode()
        require(len(data) <= 16000 and "\x00" not in data)
        return data


async def spawn(args):
    return await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        limit=524288,
    )


async def dispose(s, spec, container):
    proc = s.io
    if proc.returncode is None:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1):
                await s.stop()
        proc.stdin.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 2)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        async with asyncio.timeout(8):
            rm = await spawn([spec.engine, "rm", "-f", container])
            require(await rm.wait() == 0)
        return False
    return proc.returncode == 0


async def execute(name, spec, emit, request: AgentRequest | None = None):
    container = "ling-" + (request.operation if request else uuid.uuid4().hex)
    require(re.fullmatch("[a-zA-Z0-9_-]{1,80}", container))
    kind = protocol(name, spec)
    with tempfile.TemporaryDirectory(prefix="ling-agent-") as root:
        folder = os.path.join(root, "work")
        os.mkdir(folder)
        os.chmod(folder, 0o777)
        if kind == "headless":
            overrides = [
                {
                    "id": "agent-default-model",
                    "config": {"provider": spec.provider, "model": spec.model},
                },
                {"id": "session-title-llm", "disabled": True},
            ]
            path = Path(folder, ".ling-route.yml")
            path.write_text(json.dumps(overrides), encoding="utf-8")
            path.chmod(0o444)
        version = None
        if request is None:
            version_proc = await spawn(command(name, spec, container, folder, version=True))
            try:
                async with asyncio.timeout(12):
                    version = (await version_proc.stdout.readline()).decode().strip()[:120]
                    require(await version_proc.wait() == 0 and version)
            finally:
                if version_proc.returncode is None:
                    await dispose(Stream(version_proc, emit), spec, container)
            if kind == "headless":
                return {"version": version, "protocol": "headless", "handshake": False}
        prompt = (
            None
            if not request
            else json.dumps(
                {
                    "assignment": request.task,
                    "input": request.material,
                    "output": "Write the requested text to /work/result.txt or return it as your final answer. No other outputs.",
                },
                ensure_ascii=False,
            )
        )
        proc = await spawn(command(name, spec, container, folder))
        s = Stream(proc, emit)
        s.kind = kind
        try:
            async with asyncio.timeout(60 if request else 15):
                reply = await ADAPTERS[kind](s, spec, prompt)
                if kind in {"codex", "pi"}:
                    proc.stdin.close()
                if kind in {"dsh", "headless"}:
                    require(await proc.wait() == 0)
        finally:
            clean = await dispose(s, spec, container)
        if not request:
            return {
                "version": version,
                "protocol": kind,
                "handshake": True,
                "interface": str(reply)[:100],
            }
        if kind in {"headless", "dsh"} and not clean:
            raise ProtocolError()
        material = collect(folder)
        report = material or reply
        require(
            isinstance(report, str)
            and report.strip()
            and len(report) <= 16000
            and "\x00" not in report
        )
        return {
            "report": report,
            "file": bool(material),
            "session": s.sid,
            "turn": s.turn,
            "usage": "reported" if s.tokens is not None else "unknown",
            "tokens": s.tokens,
        }


async def probe(name):
    spec = binding(name)
    if not spec:
        return {"available": False, "reason": "unbound"}

    async def ignore(*args):
        pass

    try:
        return {"available": True, **await execute(name, spec, ignore)}
    except Exception:
        return {"available": False, "reason": "probe_failed"}
