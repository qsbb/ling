"""Exercise real Git history, archives and Web manifests with a stand-in for Compose."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from deploy.update import git_runtime
from deploy.update.git_executor import Executor
from deploy.update.git_source import MANIFEST, VERIFY, WEB, GitSource, Refused, manifest, run

from ling.updates import git_channel as channel
from ling.updates import protocol


class Runtime:
    def __init__(self, source, initial):
        self.original = initial
        self.source = source
        self.live = initial
        self.switches = []
        self.unhealthy = set()

    def deployment_id(self, *, images=False):
        return "deployment"

    def path(self, rev):
        return self.source.path(rev)

    def preflight(self, rev):
        if rev != self.original:
            self.source.verify(rev)

    def verify(self, rev):
        if rev != self.live or rev in self.unhealthy:
            raise Refused("runtime")
        if rev != self.original:
            self.source.verify(rev)

    def switch(self, rev):
        self.live = rev
        self.switches.append(rev)

    wait_ready = verify


class Installation:
    def __init__(self, base: Path, monkeypatch):
        self.repo = base / "repo"
        self.root = base / "private"
        self.status = base / "status"
        self.requests = base / "requests"
        for directory in (self.repo, self.root, self.status, self.requests):
            directory.mkdir(parents=True)
        self.git("init", "--initial-branch=main")
        self.git("config", "user.name", "deploy")
        self.git("config", "user.email", "deploy@example.org")
        for name in (
            "src/app.py",
            "connectors/base.txt",
            "deploy/install.sh",
            "alembic.ini",
            "README.md",
            "pyproject.toml",
            "migrations/001.py",
            *(
                WEB + "/" + f
                for f in (
                    "src/app.ts",
                    "index.html",
                    "vite.config.ts",
                    "tsconfig.json",
                    "package.json",
                    "pnpm-lock.yaml",
                )
            ),
        ):
            f = self.repo / name
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("base")
            self.git("add", name)
        self.old = self.commit("README.md", "initial")
        self.base = self.commit("deploy/update/git_executor.py", "enable")
        self.source = GitSource(self.root, str(self.repo), "main", "web-builder")
        self.built = []

        def build(root):
            self.built.append(root)
            web = root / "web"
            web.mkdir()
            (web / "index.html").write_text("content")
            (web / "app.js").write_bytes((root / WEB / "src/app.ts").read_bytes())
            run(sys.executable, str(VERIFY), "create", str(root), WEB, str(web), MANIFEST)

        monkeypatch.setattr(self.source, "_build", build)
        monkeypatch.setattr(self.source, "builder_identity", lambda: "sha256:" + "1" * 64)
        self.runtime = Runtime(self.source, self.old)
        self.config = dict(
            requests=str(self.requests),
            status=str(self.status),
            install_lock=str(base / "install.lock"),
        )
        self.worker = Executor(self.config, self.source, self.runtime)
        self.worker.bootstrap(self.base)
        self.worker.start()

    def git(self, *args):
        return run("git", "-C", str(self.repo), *args)

    def commit(self, name, text):
        path = self.repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
        self.git("add", name)
        self.git("commit", "--no-gpg-sign", "-m", text)
        return self.git("rev-parse", "HEAD")

    def view(self):
        rev = self.runtime.live
        return channel.status_view(self.status, self.requests, rev, manifest(self.source.path(rev)))

    def body(self, action):
        view = self.view()
        target = None if action == "check" else view["target" if action == "apply" else "previous"]
        return dict(
            action=action, current=view["current"], target=target, generation=view["generation"]
        )

    def step(self, action, expected):
        assert self.view()["can_" + action], self.view()
        channel.submit(self.requests, self.body(action))
        assert self.worker.once() and not self.worker.once()
        assert self.view()["state"] == expected, self.view()
        return self.view()


@pytest.fixture
def inst(tmp_path, monkeypatch):
    return Installation(tmp_path, monkeypatch)


def test_backend_then_web_then_rollback(inst):
    assert not inst.view()["can_rollback"]
    inst.step("check", "current")
    backend = inst.commit("src/app.py", "后端修复")
    available = inst.step("check", "available")
    assert available["subjects"] == ["后端修复"] and available["count"] == 1
    assert not available["web_changed"] and inst.runtime.switches == [inst.base]
    success = inst.step("apply", "succeeded")
    assert success["current"] == backend and success["previous"] == inst.base and success["matches"]
    assert len(inst.built) == 1
    new = inst.commit(WEB + "/src/app.ts", "新版页面")
    assert inst.step("check", "available")["web_changed"]
    assert inst.step("apply", "succeeded")["current"] == new and len(inst.built) == 2
    assert (inst.source.path(new) / "web/app.js").read_text() == "新版页面"
    inst.repo.rename(inst.repo.with_name("offline"))
    assert inst.step("rollback", "rolled_back")["current"] == backend
    assert inst.runtime.switches == [inst.base, backend, new, backend]
    assert (inst.source.path(backend) / "web/app.js").read_text() == "base"
    assert inst.step("check", "failed")["message"] == channel.REASONS["fetch"]


def test_confirmed_commit_survives_branch_advances_before_and_during_prepare(inst, monkeypatch):
    checked = inst.commit("src/app.py", "step1")
    inst.step("check", "available")
    second = inst.commit("src/app.py", "step2")
    view = inst.step("apply", "succeeded")
    assert view["current"] == checked and view["newer_available"]
    inst.step("check", "available")
    prepare = inst.source.prepare

    def move(*args):
        prepare(*args)
        inst.commit("README.md", "step3")

    monkeypatch.setattr(inst.source, "prepare", move)
    view = inst.step("apply", "succeeded")
    assert view["current"] == second and view["newer_available"]
    assert inst.runtime.switches == [inst.base, checked, second]


@pytest.mark.parametrize("when", ["before", "during"])
def test_removed_commit_is_never_installed(inst, monkeypatch, when):
    inst.commit("src/app.py", "withdrawn")
    inst.step("check", "available")
    prepare = inst.source.prepare

    def replace():
        inst.git("checkout", "-B", "main", inst.base)
        inst.commit("src/app.py", "replacement")

    def move(*args):
        prepare(*args)
        replace()

    if when == "before":
        replace()
    else:
        monkeypatch.setattr(inst.source, "prepare", move)
    assert inst.step("apply", "failed")["message"] == channel.REASONS["changed"]
    assert inst.runtime.switches == [inst.base]


def test_discovery_and_preparation_do_not_need_healthy_old_service(inst):
    target = inst.commit("src/app.py", "repair")
    configure(inst, action="preparation", enabled=True)
    inst.runtime.unhealthy.add(inst.base)
    view = inst.step("check", "available")
    assert view["target"] == target and view["prepared"]
    assert inst.step("apply", "failed")["message"] == channel.REASONS["runtime"]
    assert inst.runtime.switches == [inst.base]


def test_unchanged_real_web_output_does_not_restart(inst):
    inst.commit(WEB + "/src/app.test.ts", "another test")
    inst.step("check", "available")
    assert inst.step("apply", "current")["unchanged"]
    assert inst.runtime.switches == [inst.base]
    inst.commit(WEB + "/src/app.ts", "real fix")
    inst.step("check", "available")
    assert inst.step("apply", "succeeded")["current"] != inst.base


def test_forward_tag_is_independent_of_branch_discovery(inst, monkeypatch):
    release = inst.commit("src/app.py", "stable")
    inst.git("tag", "-a", "v1.0.1", release, "-m", "release")
    inst.git("checkout", "-B", "main", inst.base)
    inst.commit("src/app.py", "different track")
    monkeypatch.setattr(inst.source, "check_tip", lambda: (_ for _ in ()).throw(Refused("fetch")))
    view = configure(inst, action="catalog", target=None)
    assert view["can_stage"] and view["releases"][0]["forward"]
    view = configure(inst, action="stage", target=release)
    assert view["can_apply"] and view["release_tag"] == "v1.0.1" and not view["can_restore"]
    inst.commit("src/app.py", "next")
    assert inst.step("apply", "succeeded")["current"] == release


def test_forward_tag_move_invalidates_confirmation(inst):
    release = inst.commit("src/app.py", "stable")
    inst.git("tag", "v1.0.1", release)
    configure(inst, action="catalog", target=None)
    configure(inst, action="stage", target=release)
    inst.git("tag", "-f", "v1.0.1", inst.base)
    assert inst.step("apply", "failed")["message"] == channel.REASONS["tag_changed"]
    assert inst.runtime.switches == [inst.base]


def test_only_download_once_but_still_check_both_branch_boundaries(inst, monkeypatch):
    target = inst.commit("src/app.py", "backend")
    commands = []
    git = inst.source.git

    def observe(*args):
        if args[0] in ("fetch", "ls-remote"):
            commands.append(args[0])
        return git(*args)

    monkeypatch.setattr(inst.source, "git", observe)
    assert inst.step("check", "available")["target"] == target
    assert inst.step("apply", "succeeded")["current"] == target
    assert commands == ["fetch", "ls-remote", "ls-remote"]


def test_local_install_ahead_of_remote_is_current_until_remote_advances(inst):
    inst.worker.auto_prepare = True
    inst.git("checkout", "-B", "main", inst.old)
    builds = len(inst.built)
    ahead = inst.step("check", "current")
    assert ahead["target"] == inst.old and ahead["current"] == inst.base
    assert ahead["message"] == channel.REASONS["local_ahead"]
    assert not ahead["can_apply"] and not ahead["can_upgrade"] and not ahead["plan_id"]
    assert len(inst.built) == builds and inst.runtime.switches == [inst.base]
    inst.git("checkout", "-B", "main", inst.base)
    assert inst.step("check", "current")["message"] is None
    target = inst.commit("src/app.py", "next")
    assert inst.step("check", "available")["target"] == target
    assert inst.step("apply", "succeeded")["current"] == target


def test_incompatible_and_diverged(inst):
    for name in (
        "migrations/002.py",
        "pyproject.toml",
        "deploy/compose.yaml",
        WEB + "/pnpm-lock.yaml",
        "deploy/update/git_executor.py",
        "src/ling/__init__.py",
    ):
        inst.git("checkout", "-B", "main", inst.base)
        inst.commit(name, "change")
        assert not inst.step("check", "blocked")["can_apply"]
    inst.git("checkout", "-B", "main", inst.old)
    inst.commit("src/app.py", "unrelated")
    assert inst.step("check", "failed")["message"] == channel.REASONS["diverged"]
    assert inst.runtime.switches == [inst.base]


def test_failed_build_and_tampered_rollback(inst, monkeypatch):
    new = inst.commit("src/app.py", "change")
    inst.step("check", "available")
    inst.step("apply", "succeeded")
    (inst.source.path(inst.base) / "src/app.py").write_text("corrupted")
    inst.step("rollback", "failed")
    inst.commit(WEB + "/src/app.ts", "changed")
    inst.step("check", "available")

    def fail(root):
        raise RuntimeError("private-detail")

    monkeypatch.setattr(inst.source, "_build", fail)
    assert inst.step("apply", "failed")["message"] == channel.REASONS["build"]
    assert "private-detail" not in (inst.status / channel.STATE).read_text()
    assert inst.runtime.live == new and inst.runtime.switches == [inst.base, new]


@pytest.mark.parametrize("recovery", [True, False])
def test_unhealthy_or_unverifiable_switch(inst, monkeypatch, recovery):
    target = inst.commit("src/app.py", "broken")
    inst.step("check", "available")
    inst.runtime.unhealthy.add(target)
    if not recovery:

        def fail(rev):
            raise Refused("runtime")

        monkeypatch.setattr(inst.runtime, "wait_ready", fail)
    view = inst.step("apply", "failed" if recovery else "interrupted")
    assert view["message"] == channel.REASONS["recovered" if recovery else "recovery"]
    assert inst.runtime.switches == [inst.base, target, inst.base]
    assert protocol.read_json_file(inst.worker.record)["current"] == inst.base


def test_queue_lock_generation_and_restart(inst):
    inst.commit("src/app.py", "new")
    inst.step("check", "available")
    body = inst.body("apply")
    channel.submit(inst.requests, body)
    with pytest.raises(FileExistsError):
        channel.submit(inst.requests, body)
    restarted = Executor(inst.config, inst.source, inst.runtime)
    restarted.start()
    assert inst.view()["state"] == "interrupted" and not restarted.once()
    channel.submit(inst.requests, body)
    restarted.once()
    assert inst.view()["message"] == channel.REASONS["request"]
    with protocol.FileLock(inst.worker.lock):
        channel.submit(inst.requests, inst.body("check"))
        restarted.once()
        assert inst.view()["message"] == channel.REASONS["busy"]
    assert inst.runtime.switches == [inst.base]


def test_identical_recheck_keeps_plan_but_requires_fresh_request(inst):
    inst.commit("src/app.py", "repair")
    first = inst.step("check", "available")
    stale = inst.body("apply")
    second = inst.step("check", "available")
    assert second["generation"] != first["generation"]
    assert second["plan_id"] and second["plan_id"] == first["plan_id"]
    assert not channel.matches(stale, second)
    inst.commit("src/app.py", "different")
    assert inst.step("check", "available")["plan_id"] != first["plan_id"]


def test_no_switch_without_verified_live_commit(inst, monkeypatch):
    inst.commit("src/app.py", "candidate")
    inst.step("check", "available")
    monkeypatch.setattr(inst.runtime, "switch", lambda rev: None)
    assert inst.step("apply", "failed")["message"] == channel.REASONS["recovered"]
    assert inst.view()["current"] == inst.base
    pulse = inst.status / channel.HEARTBEAT
    protocol.atomic_write_json(
        pulse, {"at": "2000-01-01T00:00:00Z", "instance": inst.worker.instance}
    )
    assert not inst.view()["online"] and not inst.view()["can_check"]


def test_compose_overlay_and_switch_scope(inst, monkeypatch):
    config = dict(
        inst.config,
        project="test",
        env_file="/etc/ling/test.env",
        compose_files=["/srv/compose.yaml"],
        port=6520,
        initial_commit=inst.old,
        initial_snapshot="/srv/initial",
    )
    runtime = git_runtime.ComposeRuntime(config, inst.source)
    overlay = Path(runtime.plan(inst.base)[-1])
    services = json.loads(overlay.read_text())["services"]
    assert set(services) == {"api", "worker"}
    assert services["api"]["environment"]["LING_GIT_UPDATE_ENABLED"] == "1"
    assert services["worker"]["volumes"] == [f"{inst.source.path(inst.base)}:/app:ro"]
    assert services["api"]["volumes"][-1].endswith(":/run/ling-update/status:ro")
    calls = []
    monkeypatch.setattr(git_runtime, "run", lambda *args, **kwargs: calls.append(args))
    runtime.switch(inst.base)
    assert all(call[-2:] == ("api", "worker") for call in calls)
    assert "--no-deps" in calls[-1] and "--no-build" in calls[-1] and "never" in calls[-1]
    assert runtime.plan(inst.old) == runtime.base


def test_preflight_refuses_config_volume_port_or_runtime_drift(inst, monkeypatch):
    config = dict(
        inst.config,
        project="test",
        env_file="/etc/ling/test.env",
        compose_files=["/srv/compose.yaml"],
        port=6520,
        initial_commit=inst.old,
        initial_snapshot="/srv/initial",
    )
    runtime = git_runtime.ComposeRuntime(config, inst.source)
    spec = {
        "environment": {"LING_DATA_DIR": "/data", "LING_COMMIT": inst.base},
        "entrypoint": ["python", "/source-boot.py"],
        "command": ["api"],
        "volumes": [
            {"target": "/data", "source": "data"},
            {"target": "/app", "source": str(inst.source.path(inst.base)), "read_only": True},
        ],
        "image": "fixed",
        "ports": [{"published": "6520", "target": 6520}, {"published": "6799", "target": 6799}],
    }
    plan = {"volumes": {"data": {"name": "live-data"}}, "services": {"api": spec, "worker": spec}}
    live = {
        "Config": {
            "Image": "fixed",
            "Env": ["LING_DATA_DIR=/data", "LING_COMMIT=" + inst.old],
            "Entrypoint": spec["entrypoint"],
            "Cmd": spec["command"],
        },
        "Image": "fixed-image-id",
        "Mounts": [{"Name": "live-data", "Destination": "/data"}],
        "HostConfig": {
            "PortBindings": {"6520/tcp": [{"HostPort": "6520"}], "6799/tcp": [{"HostPort": "6799"}]}
        },
    }

    def command(*args):
        return "fixed-image-id" if args[1] == "image" else json.dumps(plan)

    monkeypatch.setattr(git_runtime, "run", command)
    monkeypatch.setattr(runtime, "_container", lambda role: live)
    runtime.preflight(inst.base)
    for item, key, value in [
        (spec, "ports", spec["ports"][:1]),
        (spec, "entrypoint", ["other"]),
        (spec, "image", "different"),
        (live, "Image", "different"),
        (spec, "environment", {}),
        (live, "Mounts", []),
        (spec["volumes"][1], "read_only", False),
    ]:
        with monkeypatch.context() as patch:
            patch.setitem(item, key, value)
            with pytest.raises(Refused):
                runtime.preflight(inst.base)


def test_runtime_requires_worker_and_web_to_match_live_commit(inst, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    root = inst.source.path(inst.base)
    files = {
        "/": (root / "web/index.html").read_bytes(),
        "/app.js": (root / "web/app.js").read_bytes(),
        "/readyz": b"ok",
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(files[self.path])

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = dict(
                inst.config,
                project="test",
                env_file="/etc/ling/test.env",
                compose_files=["/srv/compose.yaml"],
                port=server.server_port,
                initial_commit=inst.old,
                initial_snapshot="/srv/initial",
            )
            runtime = git_runtime.ComposeRuntime(config, inst.source)

            def container(role):
                return {
                    "State": {"Running": True, "Health": {"Status": "healthy"}},
                    "Id": role,
                    "Config": {"Labels": {"local.ling.source.commit": inst.base}},
                    "Mounts": [
                        {"Destination": "/app", "Source": str(root), "RW": False},
                        {
                            "Destination": "/run/ling-update/status",
                            "Source": config["status"],
                            "RW": False,
                        },
                        {
                            "Destination": "/run/ling-update/requests",
                            "Source": config["requests"],
                            "RW": True,
                        },
                    ],
                }

            commits = {"worker": inst.base, "api": inst.base}
            probes = []

            def command(*args):
                probes.append((args[2], args[-1]))
                return json.dumps(
                    [
                        commits[args[2]],
                        "/app/src/ling/__init__.py",
                        "/app/src/ling/worker.py",
                        inst.base,
                        manifest(root),
                    ]
                )

            monkeypatch.setattr(runtime, "_container", container)
            monkeypatch.setattr(git_runtime, "run", command)
            runtime.verify(inst.base)
            assert ("api", git_runtime.CHANNEL_PROBE) in probes
            for role in ("worker", "api"):
                commits[role] = inst.old
                with pytest.raises(Refused):
                    runtime.verify(inst.base)
                commits[role] = inst.base
            files["/app.js"] = b"old asset"
            with pytest.raises(Refused):
                runtime.verify(inst.base)
        finally:
            server.shutdown()
            thread.join()


def test_request_expiry_and_archive_reject_links(inst):
    req = inst.requests / channel.REQUEST
    protocol.atomic_write_json(req, {**inst.body("check"), "created_at": "2000-01-01T00:00:00Z"})
    inst.worker.once()
    assert inst.view()["message"] == channel.REASONS["request"]
    (inst.repo / "src/link").symlink_to("app.py")
    inst.git("add", "src/link")
    inst.commit("src/app.py", "add link")
    inst.step("check", "available")
    assert inst.step("apply", "failed")["message"] == channel.REASONS["prepare"]
    assert inst.runtime.switches == [inst.base]


def test_bootstrap_accepts_only_the_optional_git_mode_contract(inst):
    path = "contracts/v1/ImageUpdateView.schema.json"
    original = {"properties": {"image_mode": {"type": "boolean"}}, "required": ["image_mode"]}
    old = inst.commit(path, json.dumps(original))
    props = {
        **original["properties"],
        "git_mode": {"title": "Git Mode", "type": "boolean", "default": False},
    }
    updated = {**original, "properties": props}
    candidate = inst.commit(path, json.dumps(updated))
    assert inst.source.fetch() == candidate
    assert not inst.source.compatible(old, candidate)
    assert inst.source.compatible(old, candidate, bootstrap=True)
    for invalid in (
        {**updated, "required": ["image_mode", "git_mode"]},
        {**updated, "properties": {**props, "image_mode": {"type": "string"}}},
        {**updated, "properties": {**props, "git_mode": {**props["git_mode"], "default": True}}},
    ):
        candidate = inst.commit(path, json.dumps(invalid))
        assert inst.source.fetch() == candidate
        assert not inst.source.compatible(old, candidate, bootstrap=True)
    inst.commit(path, json.dumps(updated))
    another = inst.commit("contracts/v1/Other.schema.json", "{}")
    assert inst.source.fetch() == another
    assert not inst.source.compatible(old, another, bootstrap=True)


def configure(inst, **fields):
    body = dict(current=inst.view()["current"], generation=inst.view()["generation"], **fields)
    channel.submit(inst.requests, body)
    assert inst.worker.once()
    return inst.view()


def test_switch_manual_repository_and_restore(inst, monkeypatch, tmp_path):
    import socket
    import threading
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    from ling.updates import git_repository

    target = inst.commit("src/app.py", "manual repository")
    inst.step("check", "available")
    stale = inst.body("apply")
    assert inst.view()["source_url"] is None and inst.view()["can_configure"]
    assert str(inst.repo) not in (inst.status / channel.STATE).read_text()
    server_root = tmp_path / "http"
    server_root.mkdir()
    mirror = server_root / "ling.git"
    run("git", "clone", "--bare", str(inst.repo), str(mirror))
    run("git", "-C", str(mirror), "update-server-info")
    requests = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            super().do_GET()

    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(server_root))
    ) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://git.example.org:{http.server_port}/ling.git"
            view = configure(inst, action="source", url=url + "/", trusted=True)
            assert view["source_url"] == url and view["source_changed"]
            assert view["checked_at"] is None and view["subjects"] == []
            assert view["target"] is None and not view["can_apply"]
            assert not requests and inst.runtime.live == inst.base
            assert not channel.matches(stale, inst.worker.view)
            # Restart with the original host configuration. The Web setting wins.
            source = GitSource(inst.root, str(inst.repo), "main", "web-builder")
            monkeypatch.setattr(source, "builder_identity", inst.source.builder_identity)
            inst.worker = Executor(inst.config, source, inst.runtime)
            inst.worker.start()
            assert inst.view()["source_url"] == url and source.remote == url
            assert not requests
            addr = socket.getaddrinfo("127.0.0.1", http.server_port, type=socket.SOCK_STREAM)
            monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: addr)
            assert inst.step("check", "failed")["message"] == channel.REASONS["fetch"]
            assert not requests
            # The test server substitutes for a LAN Gitea, never contact an external host.
            monkeypatch.setattr(git_repository, "allowed_address", lambda ip: ip == "127.0.0.1")
            monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
            monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.extraHeader")
            monkeypatch.setenv("GIT_CONFIG_VALUE_0", "Authorization: test-only")
            assert inst.step("check", "available")["target"] == target
            assert requests and all(header is None for _, header in requests)
            assert inst.step("apply", "succeeded")["current"] == target
        finally:
            http.shutdown()
            thread.join(timeout=3)
    view = configure(inst, action="source", url=None, trusted=False)
    assert source.remote == view["source_url"] == "https://github.com/qsbb/ling.git"
    assert view["can_rollback"] and view["previous"] == inst.base
    assert inst.step("rollback", "rolled_back")["current"] == inst.base


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://example.org",
        "git@example.org:team/ling.git",
        "file:///tmp/ling",
        "https://user:pass@example.org/ling",
        "https://example.org/ling?key=private",
        "https://example.org/a#main",
        "http://[::1]/repo",
        "http://127.0.0.1/repo",
        "http://localhost:3000/demo/ling",
        "http://169.254.0.1/a",
        "https://example.org/a/../repo",
        "https://example.org/a/%2f",
        "https://example.org/a b",
        "https://example.org/a\nb",
        "https://example.org:99999/repo",
        "https://example.org/" + "a" * 400,
        True,
    ],
)
def test_invalid_source_rejected(url):
    from ling.updates.git_repository import normalize

    assert normalize(url) is None


def test_host_revalidates_source_and_does_not_fallback(inst):
    from ling.updates.git_repository import normalize

    url = "http://192.0.2.18:3000/team/ling.git"
    assert normalize(url) == url
    assert (
        normalize("HTTPS://GIT.EXAMPLE.ORG:443/group/ling/") == "https://git.example.org/group/ling"
    )
    for fields in (
        dict(url=url, trusted=False),
        dict(url=url, trusted=1),
        dict(url=url, trusted=True, target=inst.old),
        dict(url="http://localhost:3000/ling", trusted=True),
    ):
        assert configure(inst, action="source", **fields)["state"] == "failed"
        assert inst.source.remote == str(inst.repo)
    assert configure(inst, action="source", url=url, trusted=True)["source_url"] == url
    inst.worker.settings_file.write_text("{}")
    with pytest.raises(Refused):
        Executor(inst.config, inst.source, inst.runtime).start()


def test_select_verified_history_after_restart_without_git(inst):
    second = inst.commit("src/app.py", "second")
    inst.step("check", "available")
    inst.step("apply", "succeeded")
    third = inst.commit("src/app.py", "third")
    inst.step("check", "available")
    inst.step("apply", "succeeded")
    cached = inst.commit("src/app.py", "cached only")
    inst.step("check", "available")
    inst.source.prepare(cached, third)
    inst.worker = Executor(inst.config, inst.source, inst.runtime)
    inst.worker.start()
    inst.repo.rename(inst.repo.with_name("offline"))
    view = inst.view()
    assert [r["commit"] for r in view["history"]] == [second, inst.base]
    assert view["history"][0]["subject"] == "second"
    assert view["jobs"][0]["target"] == third
    for target in [inst.old, third, cached]:
        assert not channel.matches({**inst.body("rollback"), "target": target}, inst.worker.view)
    channel.submit(inst.requests, {**inst.body("rollback"), "target": inst.base})
    assert inst.worker.once()
    view = inst.view()
    assert inst.runtime.live == view["current"] == inst.base
    assert view["previous"] == third
    assert [r["commit"] for r in view["history"]] == [third, second]
    job = view["jobs"][0]
    assert job["current"] == third and job["target"] == inst.base
    assert job["duration_ms"] > 0 and job["state"] == "rolled_back"
    inst.step("rollback", "rolled_back")
    assert inst.runtime.live == third
    assert inst.view()["history"][0]["commit"] == inst.base


def test_rollback_recovery_preserves_history(inst):
    for name in ("second", "third"):
        latest = inst.commit("src/app.py", name)
        inst.step("check", "available")
        inst.step("apply", "succeeded")
    before = inst.view()
    inst.runtime.unhealthy.add(inst.base)
    channel.submit(inst.requests, {**inst.body("rollback"), "target": inst.base})
    assert inst.worker.once()
    failed = inst.view()
    assert failed["state"] == "failed" and inst.runtime.live == latest
    assert failed["history"] == before["history"]
    assert failed["jobs"][0]["message"] == channel.REASONS["recovered"]
    assert inst.runtime.switches[-2:] == [inst.base, latest]


def test_preparation_is_opt_in_and_never_switches(inst):
    target = inst.commit(WEB + "/src/app.ts", "new web")
    inst.worker.next_check = 0
    assert not inst.worker.once()
    assert not inst.step("check", "available")["prepared"]
    assert len(inst.built) == 1
    assert configure(inst, action="preparation", enabled=True)["auto_prepare"]
    inst.worker = Executor(inst.config, inst.source, inst.runtime)
    inst.worker.start()
    assert inst.view()["auto_prepare"]
    inst.worker.next_check = 0
    assert inst.worker.once()
    view = inst.view()
    assert view["prepared"] and view["can_apply"] and view["target"] == target
    assert view["jobs"][0]["action"] == "check"
    assert len(inst.built) == 2 and inst.runtime.switches == [inst.base]
    assert not inst.worker.once()
    inst.step("apply", "succeeded")
    assert len(inst.built) == 2 and inst.runtime.switches == [inst.base, target]
    assert not configure(inst, action="preparation", enabled=False)["auto_prepare"]
    inst.worker.next_check = 0
    assert not inst.worker.once()


def test_source_switch_cancels_preparation_consent(inst):
    inst.commit("src/app.py", "prepared")
    assert configure(inst, action="preparation", enabled=True)["auto_prepare"]
    inst.step("check", "available")
    assert inst.view()["prepared"]
    stale = inst.body("apply")
    view = configure(inst, action="source", url="https://git.example.org/ling.git", trusted=True)
    assert not view["auto_prepare"] and not view["prepared"] and not view["can_apply"]
    inst.worker.next_check = 0
    assert not inst.worker.once()
    channel.submit(inst.requests, stale)
    inst.worker.once()
    assert inst.view()["message"] == channel.REASONS["request"]
    assert inst.runtime.switches == [inst.base]
    inst.worker = Executor(inst.config, inst.source, inst.runtime)
    inst.worker.start()
    assert not inst.view()["auto_prepare"]


def test_prepare_failed_after_branch_moved(inst, monkeypatch):
    inst.commit("src/app.py", "one")
    configure(inst, action="preparation", enabled=True)
    prepare = inst.source.prepare

    def move(*args):
        prepare(*args)
        inst.commit("src/app.py", "two")

    monkeypatch.setattr(inst.source, "prepare", move)
    view = inst.step("check", "failed")
    assert not view["can_apply"] and not view["prepared"]
    assert view["message"] == channel.REASONS["changed"]
    assert inst.runtime.live == inst.base


def tagged_installation(inst):
    older = inst.commit("src/app.py", "first")
    inst.git("tag", "v0.1.9", older)
    release = inst.commit(WEB + "/src/app.ts", "previous web")
    inst.git("tag", "-a", "v0.1.10", release, "-m", "stable")
    inst.git("tag", "v0.1.8", release)
    inst.git("tag", "v0.2.0-rc.1", release)
    inst.git("tag", "v0.1.7", inst.old)
    inst.git("tag", "v0.1.6", inst.base)
    latest = inst.commit(WEB + "/src/app.ts", "latest web")
    inst.git("tag", "v0.2.0", latest)
    inst.step("check", "available")
    inst.step("apply", "succeeded")
    mismatch = inst.commit("migrations/002.py", "change schema")
    inst.git("tag", "v0.3.0", mismatch)
    return latest, release, older, mismatch


def test_release_catalog_requires_preparation_and_confirmation(inst):
    latest, release, older, mismatch = tagged_installation(inst)
    assert inst.view()["can_catalog"] and inst.view()["releases"] is None
    result = configure(inst, action="catalog", target=None)
    assert result["state"] == "blocked" and result["can_stage"] and not result["can_restore"]
    assert result["releases"] == [
        {"tag": "v0.3.0", "commit": mismatch, "eligible": False},
        {"tag": "v0.1.10", "commit": release, "eligible": True},
        {"tag": "v0.1.9", "commit": older, "eligible": True},
        {"tag": "v0.1.7", "commit": inst.old, "eligible": False},
    ]
    body = inst.body("check")
    for action, target in (("stage", mismatch), ("stage", inst.old), ("restore", release)):
        assert not channel.matches({**body, "action": action, "target": target}, inst.worker.view)
    ready = configure(inst, action="stage", target=release)
    assert ready["state"] == "staged" and ready["can_restore"] and not ready["can_apply"]
    assert inst.runtime.switches == [inst.base, latest]
    assert (inst.source.path(release) / "web/app.js").read_text() == "previous web"
    assert not channel.matches({**inst.body("check"), "action": "restore", "target": older}, ready)
    done = configure(inst, action="restore", target=release)
    assert done["state"] == "rolled_back" and inst.runtime.live == release
    assert done["previous"] == latest and done["releases"] is None
    assert [row["action"] for row in done["jobs"][:2]] == ["restore", "stage"]
    inst.repo.rename(inst.repo.with_name("offline"))
    assert inst.step("rollback", "rolled_back")["current"] == latest


@pytest.mark.parametrize("when", ["before", "during", "after"])
def test_moved_tag_never_switches(inst, monkeypatch, when):
    latest, release, older, _ = tagged_installation(inst)
    configure(inst, action="catalog", target=None)

    def move():
        inst.git("tag", "-f", "v0.1.10", older)

    if when == "before":
        move()
    if when == "during":
        prepare = inst.source.prepare

        def prepare_then_move(*args):
            prepare(*args)
            move()

        monkeypatch.setattr(inst.source, "prepare", prepare_then_move)
    view = configure(inst, action="stage", target=release)
    if when == "after":
        assert view["can_restore"]
        move()
        view = configure(inst, action="restore", target=release)
    assert view["state"] == "failed" and not view["can_restore"]
    assert inst.worker.view["reason"] == "tag_changed"
    assert inst.runtime.switches == [inst.base, latest]


@pytest.mark.parametrize("healthy", [True, False])
def test_enable_channel_on_same_commit_distinguishes_initial_mount(inst, monkeypatch, healthy):
    # Same commit, different mounts. Never treat the original Compose plan as managed.
    config = dict(
        inst.config,
        project="test",
        env_file="/etc/ling/test.env",
        compose_files=["/srv/compose.yaml"],
        port=6520,
        initial_commit=inst.base,
        initial_snapshot="/srv/initial",
    )
    runtime = git_runtime.ComposeRuntime(config, inst.source)
    worker = Executor(config, inst.source, runtime)
    worker.record.unlink()
    initial = Path(config["initial_snapshot"])
    managed = inst.source.path(inst.base)
    switches = []
    checked = []
    monkeypatch.setattr(runtime, "verify", lambda rev: checked.append(runtime.path(rev)))
    monkeypatch.setattr(runtime, "preflight", lambda rev: checked.append(runtime.path(rev)))

    def switch(rev):
        switches.append((runtime.path(rev), runtime.plan(rev) == runtime.base))

    def ready(rev):
        if runtime.path(rev) == managed and not healthy:
            raise Refused("runtime")

    monkeypatch.setattr(runtime, "switch", switch)
    monkeypatch.setattr(runtime, "wait_ready", ready)
    if not healthy:
        with pytest.raises(Refused, match="recovered"):
            worker.bootstrap(inst.base)
        assert switches == [(managed, False), (initial, True)]
        assert runtime.path(inst.base) == initial and not worker.record.exists()
        return
    worker.bootstrap(inst.base)
    assert checked[0] == initial and checked[-1] == managed
    assert switches == [(managed, False)]
    assert not channel.history(worker.view)
    restarted = git_runtime.ComposeRuntime(config, inst.source)
    monkeypatch.setattr(restarted, "verify", lambda rev: checked.append(restarted.path(rev)))
    worker = Executor(config, inst.source, restarted)
    worker.start()
    assert checked[-1] == managed and restarted.plan(inst.base) != restarted.base
    assert worker.view["state"] == "idle"


def test_docs_only_keeps_actual_runtime_and_has_no_install_action(inst):
    target = inst.commit("docs/usage.md", "docs")
    result = inst.step("check", "current")
    assert result["unchanged"] and result["current"] == inst.base and result["target"] == target
    assert not result["can_apply"] and not channel.matches(inst.body("apply"), inst.worker.view)
    inst.commit("src/app.py", "work")
    assert not inst.step("check", "available")["unchanged"]
    assert inst.runtime.switches == [inst.base]


def test_web_cache_across_commits_and_builder_identity(inst, monkeypatch):
    first = inst.commit(WEB + "/src/app.ts", "web1")
    inst.step("check", "available")
    assert not inst.step("apply", "succeeded")["cache_hit"]
    inst.commit(WEB + "/src/app.ts", "web2")
    inst.step("check", "available")
    inst.step("apply", "succeeded")
    same = inst.commit(WEB + "/src/app.ts", "web1")
    inst.step("check", "available")
    assert inst.step("apply", "succeeded")["cache_hit"] and len(inst.built) == 3
    assert manifest(inst.source.path(same)) == manifest(inst.source.path(first))
    monkeypatch.setattr(inst.source, "builder_identity", lambda: "sha256:" + "2" * 64)
    inst.commit("src/app.py", "backend")
    inst.step("check", "available")
    assert not inst.step("apply", "succeeded")["cache_hit"] and len(inst.built) == 4


def test_corrupt_remote_web_cache_never_activates(inst):
    newer = inst.commit(WEB + "/src/app.ts", "other")
    inst.source.fetch()
    inst.source.prepare(newer, None)
    (inst.source.path(newer) / "web/app.js").write_text("corrupted")
    target = inst.commit("src/app.py", "new")
    inst.step("check", "available")
    assert not inst.step("apply", "succeeded")["cache_hit"] and len(inst.built) == 3
    assert (inst.source.path(target) / "web/app.js").read_text() == "other"


def test_phase_measurements_use_host_clock_and_record_only_known_fields(inst, monkeypatch):
    from itertools import count
    from types import SimpleNamespace

    from deploy.update import git_executor

    inst.commit("src/app.py", "timed")
    inst.step("check", "available")
    clock = count(10, 1)
    monkeypatch.setattr(git_executor, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    updated = inst.step("apply", "succeeded")
    job = updated["jobs"][0]
    assert job["timings_ms"] == {"preparing": 2000, "switching": 1000, "verifying": 1000}
    assert job["duration_ms"] >= sum(job["timings_ms"].values())
    protocol.atomic_write_json(
        inst.status / channel.JOBS,
        {
            "items": [
                {
                    **job,
                    "timings_ms": {
                        "switching": 1,
                        "other": 2,
                        "backing_up": -1,
                        "checking": True,
                        "starting": job["duration_ms"] + 1,
                    },
                }
            ]
        },
    )
    assert inst.view()["jobs"][0]["timings_ms"] == {"switching": 1}
    assert inst.step("rollback", "rolled_back")["jobs"][0]["timings_ms"]["preparing"] == 1000


def test_history_uses_snapshot_version_and_omits_unknown_versions(inst, monkeypatch):
    old = inst.worker._version(inst.base)
    assert old == {}
    original = inst.runtime.path

    def version_path(rev):
        if rev != inst.base:
            return original(rev)
        snapshot = inst.repo / "local-old"
        snapshot.mkdir(exist_ok=True)
        (snapshot / "pyproject.toml").write_text('[project]\nversion="0.5.2"')
        return snapshot

    monkeypatch.setattr(inst.runtime, "path", version_path)
    inst.commit("src/app.py", "history")
    inst.step("check", "available")
    view = inst.step("apply", "succeeded")
    assert view["history"][0]["version"] == "0.5.2"
    row = {**view["history"][0], "version": "0.5.3 custom"}
    assert "version" not in channel.history({"history": [row]})[0]


def test_managed_inputs_and_all_blockers_are_reported_together(inst):
    inst.worker.guard = {"schema": "0186_merge_voice_video"}
    inst.config["compose_files"] = ["site.yaml"]
    inst.commit("contracts/v1/response.json", "snapshot only")
    inst.commit("deploy/compose.yaml", "unapplied template")
    assert inst.step("check", "current")["unchanged"]
    inst.commit("src/ling/contracts/example.py", "runtime")
    inst.commit("deploy/update/git_protocol", "2")
    inst.commit("deploy/site.sh", "custom")
    inst.commit("migrations/versions/0187_invalid.py", "unknown")
    view = inst.step("check", "blocked")
    assert set(view["blockers"]) == {
        channel.REASONS[r] for r in ("host_tool", "deployment", "schema", "checks_required")
    }
    assert view["effects"] == [channel.EFFECTS[k] for k in ("clients", "configuration")]
    assert not view["can_apply"] and not view["can_upgrade"]


def test_preparation_preference_keeps_the_confirmed_graph_and_effects(inst):
    inst.commit("src/app.py", "new")
    inst.step("check", "available")
    inst.worker.guard = {"schema": "0185_video_review"}
    steps = ["0175_voice_calls", "0186_merge_voice_video"]
    inst.worker.emit(
        "upgrade_ready",
        migration=steps[-1],
        migration_steps=steps,
        migration_count=2,
        effects=["drafts"],
        checks="passed",
    )
    previous = inst.view()
    assert previous["can_upgrade"] and previous["migration_steps"] == steps
    next_view = configure(inst, action="preparation", enabled=True)
    assert next_view["generation"] != previous["generation"]
    for key in ("plan_id", "migration", "migration_steps", "can_upgrade", "effects"):
        assert next_view[key] == previous[key]
    for bad in ([], steps[:1], steps[::-1], [None, steps[-1]], [steps[-1], steps[-1]]):
        assert not channel.matches(
            {**inst.body("apply"), "action": "upgrade"},
            {**inst.worker.view, "migration_steps": bad},
        )


def test_operator_can_unpin_a_target_even_if_the_remote_is_offline(inst):
    target = inst.commit("src/app.py", "new")
    protocol.atomic_write_json(
        inst.worker.consent,
        dict(current=inst.base, target=target, scope=inst.worker._scope(), token="approved"),
    )
    inst.repo.rename(inst.repo.with_name("offline"))
    assert inst.worker._approval(inst.base)
    channel.submit(inst.requests, inst.body("check"))
    with pytest.raises(Refused, match="busy"):
        inst.worker.clear_plan()
    assert inst.worker.once()
    inst.worker.clear_plan()
    assert not inst.worker._approval(inst.base) and inst.runtime.live == inst.base


def test_handoff_rechecks_previously_accepted_update_and_executes_it_once(inst):
    target = inst.commit("src/app.py", "queued")
    offer = inst.step("check", "available")
    channel.submit(inst.requests, inst.body("apply"))
    resumed = Executor(inst.config, inst.source, inst.runtime)
    resumed.start(preserve_queued=True)
    assert inst.view()["online"] and inst.view()["queued"]
    assert resumed.once() and not resumed.once()
    assert inst.view()["task_id"] == offer["generation"]
    assert inst.runtime.switches == [inst.base, target]


def test_publishing_a_new_generation_cannot_erase_a_new_request(inst, monkeypatch):
    resumed = Executor(inst.config, inst.source, inst.runtime)
    original = resumed.emit

    def submit_after_publish(*args, **kwargs):
        original(*args, **kwargs)
        resumed.heartbeat()
        channel.submit(inst.requests, inst.body("check"))

    monkeypatch.setattr(resumed, "emit", submit_after_publish)
    resumed.start(preserve_queued=True)
    monkeypatch.setattr(resumed, "emit", original)
    assert resumed.once() and inst.view()["state"] == "current"


def test_handoff_rejects_a_different_or_missing_private_plan(inst):
    inst.commit("src/app.py", "queued")
    inst.step("check", "available")
    channel.submit(inst.requests, inst.body("apply"))
    inst.worker.offer.unlink()
    resumed = Executor(inst.config, inst.source, inst.runtime)
    resumed.start(preserve_queued=True)
    assert resumed.once()
    assert resumed.view["reason"] == "changed"
    assert inst.runtime.switches == [inst.base]


def test_completed_receipt_survives_handoff_before_queue_file_removed(inst):
    target = inst.commit("src/app.py", "queued")
    inst.step("check", "available")
    request = inst.body("apply")
    inst.step("apply", "succeeded")
    # Death after publishing success and before unlinking the old queue item.
    channel.submit(inst.requests, request)
    resumed = Executor(inst.config, inst.source, inst.runtime)
    resumed.start(preserve_queued=True)
    assert not resumed.once()
    assert inst.view()["state"] == "succeeded"
    assert inst.view()["task_id"] == request["generation"]
    assert inst.runtime.switches == [inst.base, target]
