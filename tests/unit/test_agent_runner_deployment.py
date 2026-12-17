"""The deployment passes declarations to both processes but no privileged host access."""

import json
from pathlib import Path

import pytest
import yaml

from ling.capabilities import agent_runners as runners
from ling.ports.agent import AgentRequest
from tests.unit.test_agent_runners import install


@pytest.mark.parametrize("config", ["compose.yaml", "compose.image.yaml"])
def test_declaration_propagates_without_implicit_execution_privileges(config):
    services = yaml.safe_load((Path("deploy") / config).read_text())["services"]
    for role in ("api", "worker"):
        env = services[role]["environment"]
        assert env["LING_WORK_RUNNERS"] == "${LING_WORK_RUNNERS:-}"
        assert not services[role].get("privileged")
        assert not any(
            "docker.sock" in str(v) or "podman.sock" in str(v)
            for v in services[role].get("volumes", [])
        )
        assert ("LING_WORK_RUNNER_DIR" in env) == (role == "worker")
    assert services["worker"]["environment"]["LING_WORK_RUNNER_DIR"] == "${LING_WORK_RUNNER_DIR:-}"
    assert "LING_WORK_RUNNERS" not in services["db"]["environment"]


@pytest.mark.parametrize(
    "value,reason",
    [
        (None, "unbound"),
        ("", "unbound"),
        (" \t ", "unbound"),
        ("{}", "unbound"),
        ("[]", "invalid"),
        ("not-json", "invalid"),
    ],
)
def test_the_empty_environment_default_is_not_a_configuration_error(monkeypatch, value, reason):
    if value is None:
        monkeypatch.delenv("LING_WORK_RUNNERS", raising=False)
    else:
        monkeypatch.setenv("LING_WORK_RUNNERS", value)
    assert runners.declaration("pi") == (None, reason)


@pytest.mark.parametrize(
    "directory", ["private", "none", "relative", "missing", "file", "shared", "link", "comma"]
)
async def test_each_invocation_mounts_only_a_fresh_child_of_the_selected_root(
    monkeypatch, tmp_path, directory
):
    base = tmp_path / "private"
    base.mkdir(mode=0o700)
    existing = base / "unrelated.txt"
    existing.write_text("private")
    root = base
    if directory == "relative":
        root = Path("relative")
    elif directory == "missing":
        root = tmp_path / "missing"
    elif directory == "file":
        root = existing
    elif directory == "shared":
        base.chmod(0o755)
    elif directory == "link":
        root = tmp_path / "link"
        root.symlink_to(base, target_is_directory=True)
    elif directory == "comma":
        root = tmp_path / "comma,path"
        root.mkdir(mode=0o700)
    monkeypatch.setenv("LING_WORK_RUNNER_DIR", "" if directory == "none" else str(root))
    spec = install(monkeypatch, "codex", "completed")
    monkeypatch.setenv("LING_WORK_RUNNERS", json.dumps({"codex": spec.model_dump(mode="json")}))
    monkeypatch.setattr(runners.shutil, "which", lambda *_: "/fixture/engine")
    original = runners.spawn
    mounted = []

    async def spawn(command):
        mount = next(a for a in command if a.startswith("--mount="))
        folder = Path(mount.split("src=")[1].split(",dst=")[0])
        assert folder.exists() and not list(folder.iterdir())
        assert folder.name == "work"
        if directory == "private":
            assert folder.parent.parent == base
        assert not folder.parent.stat().st_mode & 0o077
        assert str(existing) not in str(command)
        mounted.append(folder)
        return await original(command)

    async def log(*_):
        pass

    monkeypatch.setattr(runners, "spawn", spawn)
    enabled = directory in {"private", "none"}
    assert runners.declaration("codex")[0] == spec
    assert runners.host_issue(spec) == (None if enabled else "workspace_unavailable")
    for op in ("task1", "task2"):
        request = AgentRequest(op, "sample", "excerpt")
        if enabled:
            assert (await runners.execute("codex", spec, log, request))["report"] == "report"
        else:
            with pytest.raises(ValueError):
                await runners.execute("codex", spec, log, request)
    assert len(set(mounted)) == (2 if enabled else 0)
    assert all(not p.parent.exists() for p in mounted)
    assert list(base.iterdir()) == [existing] and existing.read_text() == "private"
