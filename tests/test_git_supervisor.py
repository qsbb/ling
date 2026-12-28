"""Real Git tar packages and subprocess handoff. No Docker or network."""

import hashlib
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

import pytest
from deploy.update import git_supervisor as supervisor
from deploy.update.git_source import Refused, run

from ling.updates import protocol


@pytest.fixture
def package(tmp_path):
    root = tmp_path / "host"
    repo = tmp_path / "bundle"
    root.mkdir()
    repo.mkdir()
    run("git", "init", str(repo))

    def create(body, version="1"):
        for name, text in {
            "deploy/update/git_executor.py": body,
            "deploy/update/git_protocol": version,
            "deploy/update/git_supervisor.py": "",
            "deploy/backup/backup.sh": "",
            "src/ling/updates/git_channel.py": "",
        }.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            run("git", "-C", str(repo), "add", name)
        run(
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=deploy",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--no-gpg-sign",
            "-m",
            "package",
        )
        rev = run("git", "-C", str(repo), "rev-parse", "HEAD")
        archive = tmp_path / "bundle.tar"
        subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", "-o", str(archive), rev], check=True
        )
        return archive, rev, hashlib.sha256(archive.read_bytes()).hexdigest()

    return root, create


def test_only_approved_immutable_package_can_run(package, monkeypatch):
    root, create = package
    data, rev, digest = create("def main(): pass")
    with pytest.raises(Refused):
        supervisor.stage(root, data, rev, "1" * 64)
    with pytest.raises(Refused):
        supervisor.stage(root, data, "b" * 40, digest)
    assert not supervisor.available(root, rev)
    supervisor.stage(root, data, rev, digest)
    monkeypatch.setenv("LING_SUPERVISED", "1")
    assert supervisor.available(root, rev)
    executor = supervisor.resolve(root, rev) / "deploy/update/git_executor.py"
    executor.write_text("changed")
    assert not supervisor.available(root, rev)
    with pytest.raises(Refused):
        supervisor.resolve(root, rev)
    with pytest.raises(Refused):
        supervisor.stage(root, *create("", "2"))


@pytest.mark.parametrize("mode", ["ok", "failed", "during_install", "drift"])
def test_trial_needs_handshake_and_idle_deployment(package, mode):
    root, create = package
    config = root / "config"
    config.write_text("config")
    body = """import os,socket,sys
def main():
    assert len(sys.argv)==2
    with socket.socket(fileno=int(os.environ['LING_TRIAL_FD'])) as channel:
        channel.sendall(b'R')
        assert channel.recv(1)==b'A'
"""
    data, rev, digest = create(body if mode != "failed" else "def main(): raise SystemExit(2)")
    supervisor.stage(root, data, rev, digest)
    protocol.atomic_write_json(root / "deployment.json", {"current": "a" * 40})
    intent = {"current": "a" * 40, "target": rev, "tree": supervisor.resolve(root, rev).name}
    if mode == "during_install":
        (root / "transition.json").write_text("{}")
    if mode == "drift":
        intent["current"] = "b" * 40
    if mode == "ok":
        assert supervisor.activate(root, config, intent).wait(timeout=5) == 0
        assert protocol.read_json_file(root / "active-tool.json") == intent
    else:
        with pytest.raises(Refused):
            supervisor.activate(root, config, intent)
        assert not (root / "active-tool.json").exists()


def test_web_handoff_requires_approved_offer_and_current_generation(tmp_path, monkeypatch):
    from ling.updates import git_channel, git_repository
    from tests.test_git_executor import Installation

    inst = Installation(tmp_path, monkeypatch)
    rev = inst.commit("deploy/update/git_executor.py", "next tool")
    monkeypatch.setattr(supervisor, "available", lambda root, commit: "approved")
    assert not inst.step("check", "blocked")["can_tools"]
    inst.source.fetch()
    # Simulate the official remote with only the already fetched local objects.
    inst.source.remote = git_repository.DEFAULT
    monkeypatch.setattr(inst.source, "check_tip", lambda: rev)
    monkeypatch.setattr(inst.source, "branch_tip", lambda: rev)
    assert inst.step("check", "blocked")["can_tools"]
    body = {**inst.body("apply"), "action": "tools"}
    assert git_channel.matches(body, inst.view()) and git_channel.matches(body, inst.worker.view)
    assert not git_channel.matches({**body, "generation": protocol.new_request_id()}, inst.view())
    git_channel.submit(inst.requests, body)
    assert inst.worker.once() and inst.worker.handoff and not inst.worker.request.exists()
    assert protocol.read_json_file(inst.root / "tool-request.json") == dict(
        target=rev, current=inst.base, tree="approved"
    )
    assert inst.runtime.live == inst.base and inst.runtime.switches == [inst.base]


@pytest.mark.parametrize("mode", ["success", "failed", "queued"])
def test_select_staged_tool_leaves_no_worker_or_dropped_request(package, mode):
    root, create = package
    config = root / "config"
    requests = root / "requests"
    requests.mkdir()
    config.write_text(f'requests = "{requests}"')
    body = """import os,socket
def main():
    assert os.environ["LING_TOOL_SELECT_ONLY"]=="1"
    with socket.socket(fileno=int(os.environ["LING_TRIAL_FD"])) as s:
        s.sendall(b"R")
        assert s.recv(1)==b"A"
"""
    if mode == "failed":
        body += "    raise SystemExit(3)\n"
    data, rev, digest = create(body)
    supervisor.stage(root, data, rev, digest)
    active = root / "active-tool.json"
    previous = {"current": "a" * 40, "target": "b" * 40, "tree": "c" * 64}
    protocol.atomic_write_json(active, previous)
    protocol.atomic_write_json(root / "deployment.json", {"current": "a" * 40})
    queued = requests / "git-request.json"
    if mode == "queued":
        queued.write_text("pending")
    if mode == "success":
        supervisor.select_installed(config, root, rev)
        assert protocol.read_json_file(active)["target"] == rev
    else:
        with pytest.raises(Refused):
            supervisor.select_installed(config, root, rev)
        assert protocol.read_json_file(active) == previous
        if mode == "queued":
            assert queued.read_text() == "pending"
    assert not (root / "transition.json").exists()


@pytest.mark.parametrize("switching", [False, True])
def test_stopping_supervisor_reaps_executor_and_keeps_active_package(package, switching):
    root, create = package
    config = root / "config.toml"
    config.write_text(f'root = "{root}"')
    idle = """import fcntl,os,signal,sys
from pathlib import Path
def main():
    root = Path(sys.argv[1]).parent
    with (root / "executor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (root / "child").write_text(str(os.getpid()))
        signal.pause()
"""
    current = "a" * 40
    protocol.atomic_write_json(root / "deployment.json", {"current": current})

    def staged(code):
        data, rev, digest = create(code)
        supervisor.stage(root, data, rev, digest)
        return dict(current=current, target=rev, tree=supervisor.resolve(root, rev).name)

    initial = staged(idle)
    if switching:
        protocol.atomic_write_json(root / "test-target", initial)
        initial = staged("""import sys
from pathlib import Path
def main():
    root = Path(sys.argv[1]).parent
    if (root / "test-target").exists():
        (root / "test-target").rename(root / "tool-request.json")
        raise SystemExit(75)
    (root / "unexpected-restart").touch()
""")
    protocol.atomic_write_json(root / "active-tool.json", initial)
    parent = subprocess.Popen(
        [sys.executable, "-B", "-m", "deploy.update.git_supervisor", str(config)],
        cwd=supervisor.HERE,
        start_new_session=True,
    )
    try:
        until = time.monotonic() + 8
        while not (root / "child").exists():
            assert parent.poll() is None and time.monotonic() < until
            time.sleep(0.03)
        parent.terminate()
        assert parent.wait(timeout=5) == 0
        with protocol.FileLock(root / "executor.lock", blocking=False):
            assert not (root / "unexpected-restart").exists()
            assert protocol.read_json_file(root / "active-tool.json") == initial
    finally:
        with suppress(ProcessLookupError):
            os.killpg(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)


def test_stop_does_not_drop_inflight_task_or_claim_next():
    code = """
import os, signal
from deploy.update.git_executor import Executor

class Worker:
    handoff = False
    view = {"state": "idle"}
    completed = False

    def start(self):
        pass

    def once(self):
        assert not self.completed
        os.kill(os.getpid(), signal.SIGTERM)
        self.completed = True
        return True

worker = Worker()
Executor.serve(worker)
assert worker.completed
"""
    subprocess.run([sys.executable, "-B", "-c", code], check=True, timeout=10, cwd=supervisor.HERE)
