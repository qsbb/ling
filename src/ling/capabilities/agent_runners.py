"""Operator-bound local OCI host. Per-run resource limits and no shared agent home."""

import asyncio
import contextlib
import json
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ling.capabilities import agent_workspace
from ling.capabilities.agent_protocol import ADAPTERS, Stream, require
from ling.ports.agent import AgentRequest


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    engine: Literal["podman", "docker"] = "podman"
    image: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}$")
    provider: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,80}$")
    model: str = Field(pattern=r"^[a-zA-Z0-9_.:/-]{1,120}$")
    network: str = Field(default="none", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")
    credentials: Path | None = None
    headless: bool = Field(default=False, strict=True)


NAMES = ("codex", "dsh", "pi")


def declaration(name):
    """The API and worker can share a manifest without sharing executable access."""
    if name not in NAMES:
        return None, "unbound"
    try:
        raw = json.loads(os.environ.get("LING_WORK_RUNNERS", "").strip() or "{}")
        if not isinstance(raw, dict):
            return None, "invalid"
        if name not in raw:
            return None, "unbound"
        spec = Binding.model_validate(raw[name])
    except (TypeError, ValueError):
        return None, "invalid"
    if (
        spec.network in {"host", "bridge", "default"}
        or (spec.headless and name != "dsh")
        or (spec.credentials and not spec.credentials.is_absolute())
    ):
        return None, "invalid"
    return spec, None


def host_issue(spec):
    if not shutil.which(spec.engine):
        return "engine_missing"
    try:
        agent_workspace.scratch_root()
    except (OSError, ValueError):
        return "workspace_unavailable"
    if spec.credentials:
        try:
            if not spec.credentials.is_file() or not os.access(spec.credentials, os.R_OK):
                return "credentials_unavailable"
        except (OSError, ValueError):
            return "credentials_unavailable"
    return None


def binding(name):
    spec, _ = declaration(name)
    return spec if spec and not host_issue(spec) else None


def protocol(name, spec):
    return "headless" if name == "dsh" and spec.headless else name


def valid_version(name, version):
    prefix = "codex-cli" if name == "codex" else name
    return (
        isinstance(version, str)
        and len(version) <= 80
        and re.fullmatch(
            rf"(?:{re.escape(prefix)} )?v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?", version
        )
        is not None
    )


def command(name, spec, workspace, folder, *, version=False):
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
        workspace.root.name + ("-version" if version else ""),
        *workspace.start(),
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
        require(data.strip() and len(data) <= 16000 and "\x00" not in data)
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


async def dispose(s, workspace):
    proc = s.io
    if proc.returncode is None:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1):
                await s.stop()
        if not await agent_workspace.finish(proc, 2):
            if await agent_workspace.kill(proc):
                await workspace.stop(spawn)
            return False
    if proc.returncode != 0:
        await workspace.stop(spawn)
        return False
    workspace.closed = True
    return True


async def recover(notify):
    return await agent_workspace.recover(spawn, notify)


async def execute(name, spec, emit, request: AgentRequest | None = None):
    operation = request.operation if request else None
    require(operation is None or re.fullmatch("[a-zA-Z0-9_-]{1,75}", operation))
    kind = protocol(name, spec)
    with agent_workspace.allocate(
        spec.engine, operation, request.on_local_stop if request else None
    ) as workspace:
        folder = str(workspace.root / "work")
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
            version_proc = await spawn(command(name, spec, workspace, folder, version=True))
            try:
                async with asyncio.timeout(12):
                    version = (await version_proc.stdout.readline()).decode().strip()
                    require(await version_proc.wait() == 0 and valid_version(name, version))
            finally:
                await dispose(Stream(version_proc, emit), workspace)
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
        proc = await spawn(command(name, spec, workspace, folder))
        s = Stream(proc, emit, request.release_input if request else None)
        s.kind = kind
        try:
            async with asyncio.timeout(60 if request else 15):
                reply = await ADAPTERS[kind](s, spec, prompt)
                if kind in {"codex", "pi"}:
                    proc.stdin.close()
                if kind in {"dsh", "headless"}:
                    require(await proc.wait() == 0)
        finally:
            clean = await dispose(s, workspace)
        # A completed event cannot certify a process that failed while finalizing its output.
        require(clean)
        if not request:
            return {
                "version": version,
                "protocol": kind,
                "handshake": True,
                "interface": "get_state" if kind == "pi" else "initialize",
            }
        material = collect(folder)
        # The file is read back from the workspace. An assistant's separate
        # description must neither replace it nor be presented as another file.
        require(isinstance(reply, str) and len(reply) <= 16000 and "\x00" not in reply)
        require(all(not 0xD800 <= ord(c) <= 0xDFFF for c in reply))
        report = material or reply
        require(report.strip())
        explanation = reply if material and reply.strip() and reply != material else None
        return {
            "report": report,
            "file": bool(material),
            "output_kind": "file" if material else "message",
            **({"assistant_reply": explanation} if explanation else {}),
            "session": s.sid,
            "turn": s.turn,
            "usage": "reported" if s.tokens is not None else "unknown",
            "tokens": s.tokens,
        }


async def probe(name):
    spec = binding(name)
    if not spec:
        manifest, reason = declaration(name)
        return {"available": False, "reason": reason or host_issue(manifest) or "unbound"}

    async def ignore(*args):
        pass

    try:
        offline = spec.model_copy(update={"network": "none", "credentials": None})
        return {"available": True, **await execute(name, offline, ignore)}
    except Exception:
        return {"available": False, "reason": "probe_failed"}
