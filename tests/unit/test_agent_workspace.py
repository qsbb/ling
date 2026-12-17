"""Local process loss must leave a recoverable, operation-specific cleanup receipt."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ling.capabilities import agent_runners as runners
from ling.ports.agent import AgentRequest
from tests.unit.test_agent_runners import PEER

IDENTITY = "a" * 64
SPEC = runners.Binding(image="example/worker@sha256:" + "1" * 64, model="test", provider="fixture")


class Engine:
    """A separate CLI process simulates run, checking one lease, and removing its instance."""

    def __init__(self, base, mode):
        self.base = Path(base)
        self.mode = mode
        self.real = runners.spawn
        self.actions = []
        self.processes = []

    async def spawn(self, args):
        self.actions.append(args)
        live = self.base / "running"
        if args[1] == "run":
            mount = next(v for v in args if v.startswith("--mount="))
            work = Path(mount.split("src=")[1].split(",dst=")[0])
            lease = next((v.split("=", 1)[1] for v in args if v.startswith("--label=")), "")
            (self.base / "request").write_text(json.dumps([str(work), lease]))
            assert "sample" not in str(args) and "excerpt" not in str(args)
            (work / "result.txt").write_text("unfinished")
            for arg in args:
                if arg.startswith("--cidfile="):
                    cid = Path(arg.split("=", 1)[1])
                    assert cid.parent == work.parent
                    cid.write_text(IDENTITY)
            live.write_text(IDENTITY)
            peer = PEER
            if self.mode == "ignore":
                peer = peer.replace(
                    'assert read()["method"]=="turn/interrupt"',
                    "import time;time.sleep(45)",
                )
            proc = await self.real([sys.executable, "-I", "-c", peer, "codex", "hang"])
        elif args[1] == "ps":
            _, lease = json.loads((self.base / "request").read_text())
            assert lease and "label=" + lease in " ".join(args)
            assert "--no-trunc" in args
            found = live.read_text() if live.exists() else ""
            if self.mode == "offline":
                raise FileNotFoundError()
            if self.mode == "changed":
                found = "b" * 64
            if self.mode == "multiple":
                found += "\n" + "c" * 64
            proc = await self.real([sys.executable, "-I", "-c", "print(" + repr(found) + ")"])
        else:
            assert args == [SPEC.engine, "rm", "-f", IDENTITY]
            if self.mode == "stalled":
                cmd = "import time;time.sleep(45)"
            elif self.mode == "failure":
                cmd = "raise SystemExit(1)"
            else:
                if self.mode != "lying":
                    live.unlink()
                cmd = "print('done')"
            proc = await self.real([sys.executable, "-I", "-c", cmd])
        self.processes.append(proc)
        return proc


async def abandon(base, operation):
    engine = Engine(base, "abandon")
    runners.spawn = engine.spawn

    async def drop(*_):
        os._exit(23)

    await runners.execute("codex", SPEC, drop, AgentRequest(operation, "sample", "excerpt"))


async def crash(base, operation="run1"):
    code = (
        "import asyncio,sys;from tests.unit.test_agent_workspace import abandon;"
        "asyncio.run(abandon(sys.argv[1],sys.argv[2]))"
    )
    child = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-c", code, str(base), operation], timeout=15
    )
    assert child.returncode == 23
    workspace, _ = json.loads((base / "request").read_text())
    return Path(workspace)


@pytest.fixture
def scratch(monkeypatch, tmp_path):
    root = tmp_path / "selected"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("LING_WORK_RUNNER_DIR", str(root))
    (root / "existing").write_text("unrelated")
    return root


@pytest.mark.parametrize(
    "mode", ["running", "gone", "offline", "multiple", "changed", "failure", "lying"]
)
async def test_recover_only_the_abandoned_run(monkeypatch, tmp_path, scratch, mode):
    work = await crash(tmp_path)
    root = work.parent
    assert root.parent == scratch and (work / "result.txt").read_text() == "unfinished"
    other = scratch / "ling-agent-unrelated"
    other.mkdir(mode=0o700)
    (other / "work").write_text("keep")
    released = []

    async def done(op):
        released.append(op)

    engine = Engine(tmp_path, mode)
    monkeypatch.setattr(runners, "spawn", engine.spawn)
    if mode == "gone":
        (tmp_path / "running").unlink()
    await runners.recover(done)
    assert not (work / "result.txt").exists()
    assert bool(released) == (mode in {"running", "gone"})
    assert root.exists() == (not released)
    assert bool([a for a in engine.actions if a[1] == "rm"]) == (
        mode in {"running", "failure", "lying"}
    )
    engine.mode = "running"
    await runners.recover(done)
    await runners.recover(done)
    assert released == ["run1"]
    assert not root.exists() and not (tmp_path / "running").exists()
    assert (scratch / "existing").read_text() == "unrelated"
    assert (other / "work").read_text() == "keep"


async def test_a_second_worker_leaves_an_active_lease_alone(monkeypatch, tmp_path, scratch):
    engine = Engine(tmp_path, "ignore")
    monkeypatch.setattr(runners, "spawn", engine.spawn)
    started = asyncio.Event()
    recovered = []

    async def record(op):
        recovered.append(op)

    async def log(*_):
        started.set()

    task = asyncio.create_task(
        runners.execute("codex", SPEC, log, AgentRequest("run1", "sample", "excerpt"))
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        work = Path(json.loads((tmp_path / "request").read_text())[0])
        await runners.recover(record)
        assert (work / "result.txt").exists() and not recovered
        assert [a[1] for a in engine.actions] == ["run"]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 15)
    assert [a[1] for a in engine.actions] == ["run", "ps", "rm", "ps"]
    assert not (tmp_path / "running").exists() and not work.parent.exists()
    assert all(p.returncode is not None for p in engine.processes)
    assert list(scratch.iterdir()) == [scratch / "existing"]


async def test_unresponsive_cleanup_is_bounded_and_retried(monkeypatch, tmp_path, scratch):
    work = await crash(tmp_path)
    engine = Engine(tmp_path, "stalled")
    monkeypatch.setattr(runners, "spawn", engine.spawn)
    recovered = []

    async def record(op):
        recovered.append(op)

    await asyncio.wait_for(runners.recover(record), 15)
    assert all(p.returncode is not None for p in engine.processes)
    assert work.parent.exists() and not recovered
    engine.mode = "running"
    await runners.recover(record)
    assert not work.parent.exists() and recovered == ["run1"]


async def test_another_host_cannot_confirm_an_absent_instance(monkeypatch, tmp_path, scratch):
    monkeypatch.setenv("CONTAINER_CONNECTION", "local-1")
    work = await crash(tmp_path)
    engine = Engine(tmp_path, "running")
    monkeypatch.setattr(runners, "spawn", engine.spawn)
    recovered = []

    async def record(op):
        recovered.append(op)

    monkeypatch.setenv("CONTAINER_CONNECTION", "local-2")
    await runners.recover(record)
    assert not engine.actions and not recovered and work.parent.exists()
    assert "local-1" not in (work.parent / "lease").read_text()
    monkeypatch.setenv("CONTAINER_CONNECTION", "local-1")
    await runners.recover(record)
    assert not work.parent.exists() and recovered == ["run1"]


async def test_local_file_error_does_not_prevent_stopping_an_orphan(monkeypatch, tmp_path, scratch):
    from ling.capabilities import agent_workspace

    work = await crash(tmp_path)
    engine = Engine(tmp_path, "running")
    monkeypatch.setattr(runners, "spawn", engine.spawn)
    recorded = []

    async def release(op):
        recorded.append(op)

    def read_only(_):
        raise OSError("workspace busy")

    with monkeypatch.context() as partial:
        partial.setattr(agent_workspace.Workspace, "clear", read_only)
        await runners.recover(release)
    assert [a[1] for a in engine.actions] == ["ps", "rm", "ps"]
    assert not (tmp_path / "running").exists() and work.parent.exists() and not recorded
    assert await runners.recover(release) == 1
    assert recorded == ["run1"] and not work.parent.exists()
