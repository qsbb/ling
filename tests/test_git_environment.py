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
