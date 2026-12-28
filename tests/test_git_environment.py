"""Exercise combined Git plans and the image adapter without a Docker daemon."""

import json
from pathlib import Path

import pytest
from deploy.update import git_environment as environment
from deploy.update import git_plan, git_runtime
from deploy.update.git_source import WEB, Refused

from tests.test_git_executor import Installation

IMAGE = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64
BUILDER = "sha256:" + "1" * 64
NEW_BUILDER = "sha256:" + "2" * 64


def versions(inst):
    inst.commit("src/ling/__init__.py", '__version__="0.5.4"')
    inst.commit("pyproject.toml", '[project]\nname="ling"\nversion="0.5.4"')
    inst.commit(WEB + "/package.json", '{"name":"test","version":"0.5.4"}')
    target = inst.commit(WEB + "/pnpm-lock.yaml", "lock")
    assert inst.source.fetch() == target
    return target


def test_combined_changes_and_pinned_overlays(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    target = versions(inst)
    inst.commit("migrations/versions/0173_a.py", "step")
    mixed = inst.source.fetch()
    info, kind = git_plan.managed(inst.source, inst.base, mixed)
    assert kind == "schema" and info == dict(
        builder_changed=True, runtime_changed=True, target_version="0.5.4"
    )
    assert git_plan.managed(inst.source, inst.base, target) == (info, "fast")
    runtime = inst.runtime
    runtime._container = lambda role: {"Image": IMAGE}
    runtime.config = {}
    monkeypatch.setattr(
        inst.source,
        "builder_identity",
        lambda: NEW_BUILDER if inst.source.builder == NEW_BUILDER else BUILDER,
    )
    builds = []

    def build(recipe, context, *args):
        builds.append((recipe.name, args))
        if recipe.name == "Dockerfile.git-web":
            assert sorted(p.name for p in context.rglob("*") if p.is_file()) == [
                "package.json",
                "pnpm-lock.yaml",
            ]
            return NEW_BUILDER
        assert "RUN pnpm build" not in recipe.read_text()
        assert "COPY web/ /web/dist/" in recipe.read_text()
        assert context == inst.source.path(target) and "LING_COMMIT=" + target in args
        return NEW

    monkeypatch.setattr(environment, "_build", build)
    monkeypatch.setattr(
        environment,
        "_inspect",
        lambda image: {
            "Config": {
                "User": "ling",
                "Labels": {
                    "org.opencontainers.image.revision": target,
                    "org.opencontainers.image.version": "0.5.4",
                },
            }
        },
    )
    probes = []

    def probe(*args):
        probes.append(args)
        return "0.5.4"

    monkeypatch.setattr(environment, "run", probe)
    for _ in range(2):
        environment.prepare(runtime, inst.base, target, dict(info, web_changed=True))
    assert [name for name, _ in builds] == ["Dockerfile.git-web", "Dockerfile.api"]
    assert len(probes) == 2 and all(NEW in call and "none" in call for call in probes)
    assert runtime.live == inst.base
    assert environment.record(inst.source, inst.base)["image"] == IMAGE
    assert environment.record(inst.source, target)["image"] == NEW
    compose = git_runtime.ComposeRuntime(
        dict(
            inst.config,
            project="test",
            env_file="/etc/env",
            compose_files=["/base"],
            initial_commit=inst.old,
            initial_snapshot="/base",
            port=6520,
        ),
        inst.source,
    )
    compose.guarded = True
    for rev, expected in ((target, NEW), (inst.base, IMAGE)):
        plan = compose.plan(rev)
        data = json.loads(Path(plan[-1]).read_text())
        assert [data["services"][r]["image"] for r in ("api", "worker")] == [expected, expected]
    runtime.config["runtime_images"] = {target: "registry.example.org/ling@" + IMAGE}
    with pytest.raises(Refused, match="dependencies"):
        environment.prepare(runtime, inst.base, target, dict(info, web_changed=True))
    assert len(probes) == 2
    runtime.config.clear()
    monkeypatch.setattr(environment, "run", lambda *args: "0.5.3")
    with pytest.raises(Refused, match="version"):
        environment.prepare(runtime, inst.base, target, dict(info, web_changed=True))


def test_probe_imports_api_and_worker_without_deployment_settings(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from urllib.parse import urlsplit

    from ling import __version__

    root = Path(__file__).resolve().parents[1]
    rev = "c" * 40
    labels = {
        "org.opencontainers.image.revision": rev,
        "org.opencontainers.image.version": __version__,
    }
    spec = {"Config": {"User": "ling", "Labels": labels}}
    monkeypatch.setattr(environment, "_inspect", lambda image: spec)

    # 镜像按当前源码安装。用对应版本的包元数据隔离宿主的可编辑安装。
    dist = tmp_path / f"ling-{__version__}.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(f"Name: ling\nVersion: {__version__}\n")

    def execute(*args):
        assert args[:2] == ("docker", "run")
        assert args[args.index("--network") + 1] == "none" and "--read-only" in args
        assert args[args.index("-v") + 1] == f"{root}:/app:ro"
        env = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "--env")
        # 只传试载命令显式提供的配置，避免继承测试机的数据库地址。
        env["PYTHONPATH"] = os.pathsep.join(map(str, (root / "src", root)))
        version = subprocess.check_output(
            [sys.executable, *args[args.index(NEW) + 1 :]], cwd=tmp_path, env=env, text=True
        )
        url = urlsplit(env["LING_DATABASE_URL"])
        assert url.hostname.endswith(".invalid") and url.username is None and url.password is None
        return version.strip()

    run = Mock(side_effect=execute)
    monkeypatch.setattr(environment, "run", run)
    runtime = SimpleNamespace(source=SimpleNamespace(path=lambda sha: root))
    environment.probe(runtime, rev, dict(image=NEW, origin=rev, version=__version__), IMAGE)
    run.assert_called_once()


@pytest.mark.parametrize("changed", ["Architecture", "User", "version", "commit"])
def test_reject_wrong_platform_privilege_or_metadata(changed, monkeypatch):
    def inspect(image):
        new = image == NEW
        return {
            "Architecture": "arm64" if new and changed == "Architecture" else "amd64",
            "Config": {
                "User": "root" if new and changed == "User" else "ling",
                "Labels": {
                    "org.opencontainers.image.revision": "moved"
                    if changed == "commit"
                    else "expected",
                    "org.opencontainers.image.version": "bad" if changed == "version" else "0.5.4",
                },
            },
        }

    monkeypatch.setattr(environment, "_inspect", inspect)
    with pytest.raises(Refused, match="dependencies"):
        environment.probe(
            None, "c" * 40, dict(image=NEW, origin="expected", version="0.5.4"), IMAGE
        )


def test_partial_version_bump_and_unknown_deployment_stay_blocked(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    versions(inst)
    inst.commit(WEB + "/package.json", '{"version":"0.5.3"}')
    with pytest.raises(Refused, match="version"):
        git_plan.managed(inst.source, inst.base, inst.source.fetch())
    inst.commit("deploy/compose.yaml", "modified")
    assert git_plan.managed(inst.source, inst.base, inst.source.fetch())[1] == "deployment"


def test_actual_worker_image_required_before_opening_gate(tmp_path, monkeypatch):
    from types import SimpleNamespace

    source = SimpleNamespace(root=tmp_path, path=lambda rev: tmp_path / rev)
    sha = "a" * 40
    environment._store(source, sha, {"image": IMAGE, "builder": BUILDER})
    runtime = git_runtime.ComposeRuntime(
        dict(
            project="test",
            env_file="/etc/env",
            compose_files=["/base"],
            initial_commit="b" * 40,
            initial_snapshot="/base",
            port=6520,
        ),
        source,
    )
    images = {"api": IMAGE, "worker": IMAGE}
    runtime._container = lambda role: {
        "Id": role,
        "Image": images[role],
        "Config": {"Labels": {"local.ling.source.commit": sha}},
        "Mounts": [
            {"Source": str(runtime.boot), "Destination": "/run/ling-boot", "RW": False},
            {"Source": str(runtime.path(sha)), "Destination": "/app", "RW": False},
        ],
    }
    monkeypatch.setattr(
        git_runtime, "run", lambda *args: f"LING_SOURCE_CHECKED {args[-1]} {sha} task"
    )
    runtime.wait_checked(sha, "task")
    images["worker"] = NEW
    with pytest.raises(Refused, match="dependencies"):
        runtime.wait_checked(sha, "task")


def test_local_probe_builds_runtime_from_prepared_snapshot(tmp_path, monkeypatch):
    from scripts import check_git_runtime

    inst = Installation(tmp_path, monkeypatch)
    target = versions(inst)
    probes = []

    def build(recipe, context, *args):
        assert (context / ".revision").read_text().strip() == target
        assert (context / "web/index.html").is_file()
        assert "LING_COMMIT=" + target in args and "LING_VERSION=0.5.4" in args
        return IMAGE

    monkeypatch.setattr(environment, "_builder", lambda *_: BUILDER)
    monkeypatch.setattr(check_git_runtime.GitSource, "_build", staticmethod(inst.source._build))
    monkeypatch.setattr(check_git_runtime.GitSource, "builder_identity", lambda self: BUILDER)
    monkeypatch.setattr(environment, "_build", build)
    monkeypatch.setattr(environment, "probe", lambda *args: probes.append(args))
    check_git_runtime.check(inst.repo, None)
    assert len(probes) == 1 and probes[0][1:] == (
        target,
        {"image": IMAGE, "origin": target, "version": "0.5.4"},
        IMAGE,
    )


@pytest.mark.parametrize("corrupt", [False, True])
def test_release_probe_archives_committed_inputs_and_verifies_real_manifest(
    tmp_path, monkeypatch, corrupt
):
    import shutil
    import subprocess

    from scripts import check_git_runtime

    inst = Installation(tmp_path, monkeypatch)
    target = versions(inst)
    inst.source.prepare(target, None)
    (inst.repo / "src/app.py").write_text("uncommitted")
    calls = []
    real = check_git_runtime.run

    def docker(*args):
        if args[0] != "docker":
            return real(*args)
        calls.append(args[1])
        if args[1] == "create":
            assert "none" in args and args[-1] == IMAGE
            return "existing"
        if args[1] == "cp":
            assert args[2] == "existing:/app/web"
            web = Path(args[-1])
            shutil.copytree(inst.source.path(target) / "web", web)
            if corrupt:
                (web / "index.html").write_text("modified")
        else:
            assert args[1:] == ("rm", "-v", "existing")
        return ""

    def probe(rt, rev, details, base):
        calls.append("probe")
        assert base == IMAGE and details == dict(image=IMAGE, origin=target, version="0.5.4")
        assert rev == target and (rt.source.path(rev) / "src/app.py").read_text() == "base"

    monkeypatch.setattr(check_git_runtime, "run", docker)
    monkeypatch.setattr(environment, "probe", probe)
    if corrupt:
        with pytest.raises(subprocess.CalledProcessError):
            check_git_runtime.check(inst.repo, IMAGE)
        assert calls == ["create", "cp", "rm"]
    else:
        check_git_runtime.check(inst.repo, IMAGE)
        assert calls == ["create", "cp", "rm", "probe"]


def test_inactive_maintenance_tools_cannot_hold_up_a_fixed_deployment(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    inst.commit("ling", "new host entry")
    inst.commit("deploy/maintenance/program.py", "managed service")
    target = inst.source.fetch()
    assert git_plan.managed(inst.source, inst.base, target)[1] == "host_tool"
    assert git_plan.managed(inst.source, inst.base, target, fixed_layout=True) == ({}, "fast")
    inst.commit("deploy/update/git_protocol", "future protocol")
    info, reason = git_plan.managed(inst.source, inst.base, inst.source.fetch(), fixed_layout=True)
    assert reason == "host_tool" and info["blockers"] == ["host_tool"]


def test_local_runtime_is_probed_by_full_id_without_pull(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    target = versions(inst)
    runtime = inst.runtime
    runtime._container = lambda role: {"Image": IMAGE}
    runtime.config = {"runtime_images": {target: NEW}}
    calls = []

    def docker(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("docker", "run"):
            assert "never" in args and NEW in args
            return "0.5.4"
        assert args[:3] == ("docker", "image", "inspect")
        return json.dumps(
            [
                {
                    "Id": args[-1],
                    "Config": {
                        "User": "ling",
                        "Labels": {
                            "org.opencontainers.image.revision": target,
                            "org.opencontainers.image.version": "0.5.4",
                        },
                    },
                }
            ]
        )

    monkeypatch.setattr(environment, "run", docker)
    environment.prepare(
        runtime,
        inst.base,
        target,
        dict(web_changed=True, runtime_changed=True, target_version="0.5.4"),
    )
    saved = environment.record(inst.source, target)
    assert saved["reference"] == saved["image"] == NEW
    assert any(c[:2] == ("docker", "run") for c in calls)
    assert inst.runtime.live == inst.base


@pytest.mark.parametrize(
    "reference", ["latest", "registry.example.org/app:current", NEW[:23], 7, NEW]
)
def test_bad_pin_explained_before_build_and_only_for_runtime_change(
    tmp_path, monkeypatch, reference
):
    import subprocess

    inst = Installation(tmp_path, monkeypatch)
    target = versions(inst)
    inst.worker.guard = {"schema": "0173_intention_window"}
    inst.config["runtime_images"] = {target: reference}

    def missing(*args, **kwargs):
        assert args[:3] == ("docker", "image", "inspect") and args[-1] == NEW
        raise subprocess.CalledProcessError(1, "docker")

    monkeypatch.setattr(environment, "run", missing)
    info, kind = inst.worker._plan(inst.base, target)
    expected = "runtime_missing" if reference == NEW else "runtime_reference"
    assert kind == expected and expected in info["blockers"]
    assert len(inst.built) == 1 and inst.runtime.live == inst.base
    unrelated = inst.commit("src/app.py", "fix")
    assert inst.source.fetch() == unrelated
    inst.config["runtime_images"][unrelated] = reference
    assert inst.worker._plan(target, unrelated)[1] == "fast"


@pytest.mark.parametrize("cached", [False, True])
def test_registry_digest_can_be_used_offline_or_pulled_if_absent(cached, monkeypatch):
    import subprocess

    target = "e" * 40
    reference = "registry.example.org/app@" + IMAGE
    pinned = environment.runtime_reference({"runtime_images": {target: reference}}, target)
    calls = []

    def docker(*args, **kwargs):
        calls.append(args[1])
        assert args[-1] == reference
        if not cached and len(calls) == 1:
            raise subprocess.CalledProcessError(1, "docker")
        return NEW

    monkeypatch.setattr(environment, "run", docker)
    assert environment._runtime(None, target, "0.5.4", pinned) == NEW
    assert calls == (["image"] if cached else ["image", "pull", "image"])
