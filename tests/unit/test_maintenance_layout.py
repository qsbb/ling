"""Single-instance maintenance must preserve the live deployment and isolate both roles."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from deploy.backup.restore_full import Stack
from deploy.cli.ling import ComposeGroup
from deploy.maintenance import cli, layout, operations, processes, repair
from deploy.maintenance.installation import read_runtime, save_runtime
from deploy.maintenance.journal import Journal, PendingOperation

from ling.backup_restore import BackupError
from ling.updates import protocol


def test_layout_after_restore_keeps_verified_volumes_db_and_program():
    old = {
        "services": {
            "api": {"image": "old", "volumes": [{"target": "/app/web", "source": "/old-web"}]},
            "worker": {"image": "old", "command": ["worker"]},
            "db": {"image": "postgres:old"},
        },
        "volumes": {"app-data": {"name": "site_app-data"}, "db-data": {"name": "site_db-data"}},
    }
    current = {
        "services": {
            "app": {
                "image": "recovered",
                "volumes": [{"target": "/app/web", "source": "/new-web"}],
            },
            "db": {"image": "postgres:local", "environment": {"PGDATA": "/data/custom"}},
        },
        "volumes": {"app-data": {"name": "app-recovered"}, "db-data": {"name": "db-recovered"}},
    }
    layout.apply_active_model(old, current)
    assert old["volumes"] == current["volumes"]
    assert old["services"]["db"] == current["services"]["db"]
    for name in ("api", "worker"):
        assert old["services"][name]["image"] == "recovered"
    assert old["services"]["api"]["volumes"][0]["source"] == "/new-web"
    assert old["services"]["worker"]["command"] == ["worker"]
    assert "volumes" not in old["services"]["worker"]


@pytest.fixture
def site(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LING_PORT=7730\n")
    base = tmp_path / "compose.json"
    base.write_text("{}")
    extra = tmp_path / "maintenance.json"
    extra.write_text("{}")
    project = "custom"
    save_runtime(
        env,
        project,
        (base, extra),
        layout="combined",
        generation="current",
        maintainer="original",
        source="image",
    )
    return Stack(ComposeGroup(project, (base, extra), env))


def test_host_cli_uses_registered_project_and_ordered_files_when_stopped(site):
    env = site.group.env_file
    for argv in (["--dir", str(env.parent), "status"], ["logs", "-f", "--env-file", str(env)]):
        assert cli.instance(cli.parse(argv)).group == site.group
    with pytest.raises(ValueError, match="不一致"):
        cli.instance(cli.parse(["status", "--env-file", str(env), "--project", "another"]))


def test_offline_status_keeps_public_task_fields_without_waiting_on_lock(site, monkeypatch):
    env = site.group.env_file

    def offline(*args, **kwargs):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(operations, "docker", offline)
    with site.locked():
        j = Journal(env)
        j.begin(site.group.project, "restore", "active", raw="sensitive")
        result = operations.observe(site)
        assert "Docker" in result["problem"]
        assert result["active"]["id"] == "active"
        assert "sensitive" not in json.dumps(result)


def test_only_maintainer_gets_docker_and_active_role_has_channel(site, tmp_path, monkeypatch):
    import socket

    req, status = tmp_path / "requests", tmp_path / "status"
    req.mkdir()
    status.mkdir()
    record = read_runtime(site.group.env_file, site.group.project)
    record.update(requests=str(req), status=str(status), launcher=str(tmp_path / "launcher"))
    data = {
        "services": {
            "api": {
                "environment": {},
                "networks": {"internal": {}},
                "volumes": [
                    {"type": "bind", "target": "/run/ling-update/requests", "source": str(req)},
                    {
                        "type": "bind",
                        "target": "/run/ling-update/status",
                        "source": str(status),
                        "read_only": True,
                    },
                    {"type": "volume", "source": "app-data", "target": "/data"},
                ],
            },
            "worker": {
                "volumes": [{"target": "/data"}],
                "environment": {"LING_WORK_RUNNER_DIR": "/data/work"},
            },
            "db": {},
        }
    }
    layout.make_application(data, record)
    assert set(data["services"]) == {"app", "db"}
    app = data["services"]["app"]
    assert app["entrypoint"] == layout.SUPERVISOR and app["read_only"]
    assert app["cap_drop"] == ["ALL"] and "SYS_ADMIN" not in app["cap_add"]
    assert not any("docker.sock" in v.get("source", "") for v in app["volumes"])
    assert app["environment"]["LING_RUN_MIGRATIONS"] == "0"
    assert any(v.startswith("/run/ling-update:mode=0710") for v in app["tmpfs"])
    assert layout.channel_paths(app) == (req, status)
    # Keep the Unix socket path below the macOS path length limit.
    monkeypatch.chdir(tmp_path)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("docker.sock")
        svc = layout.maintainer_spec(record, app, {}, tmp_path / "docker.sock")
    assert any(v.endswith(":/var/run/docker.sock") for v in svc["volumes"])
    assert svc["read_only"] and not svc.get("ports")
    assert svc["command"] == ["serve", str(site.group.env_file), "custom", "current"]


def test_role_access_is_dropped_before_application_code_starts(monkeypatch):
    seen = {}

    def launch(args, **kwargs):
        role = args[-1]
        assert args[1:3] == ["-I", "-B"]
        seen[role] = kwargs
        return SimpleNamespace(pid=7)

    monkeypatch.setattr(processes.subprocess, "Popen", launch)
    monkeypatch.setenv("LING_PROCESS_API_GROUPS", "10002,10003")
    monkeypatch.setenv("LING_UPDATE_ENABLED", "1")
    monkeypatch.setenv("LING_GIT_UPDATE_ENABLED", "1")
    monkeypatch.setenv("LING_WORK_RUNNER_DIR", "/data/work")
    for name in processes.ROLES:
        processes.Role(name).start()
        assert seen[name]["user"] == seen[name]["group"] == 10001
    assert seen["api"]["extra_groups"] == [10002, 10003]
    assert seen["worker"]["extra_groups"] == []
    assert "LING_WORK_RUNNER_DIR" not in seen["api"]["env"]
    assert seen["worker"]["env"]["LING_WORK_RUNNER_DIR"] == "/data/work"
    assert not set(
        ("LING_GIT_UPDATE_ENABLED", "LING_UPDATE_ENABLED", "LING_PROCESS_API_GROUPS")
    ) & set(seen["worker"]["env"])


def test_worker_crash_only_restarts_worker_and_stop_blocks_new_starts(monkeypatch):
    now = [0]
    monkeypatch.setattr(processes.time, "monotonic", lambda: now[0])
    monkeypatch.setenv("LING_PROCESS_API_GROUPS", "10002")

    class Child:
        code = None
        pid = 8

        def poll(self):
            return self.code

        def terminate(self):
            self.code = -signal.SIGTERM

        def kill(self):
            self.code = -signal.SIGKILL

    monkeypatch.setattr(processes.subprocess, "Popen", lambda *args, **kwargs: Child())
    api, worker = processes.Role("api"), processes.Role("worker")
    for role in (api, worker):
        role.tick(False)
    original = api.process
    for _ in range(processes.RESTART_LIMIT + 1):
        worker.process.kill()
        worker.tick(False)
        now[0] += processes.RESTART_DELAY
        worker.tick(False)
        api.tick(False)
    assert worker.view()["failed"] and not worker.process
    assert api.process is original and api.generation == 1
    worker.stop(restart=True)
    worker.tick(False)
    assert worker.process and not worker.view()["failed"]
    for role in (api, worker):
        role.stop(restart=False)
        role.tick(True)
        now[0] += 100
        role.tick(True)
        assert not role.process


def test_retired_and_mismatched_generations_cannot_reopen(site, monkeypatch):
    env = site.group.env_file
    rec = read_runtime(env, site.group.project)
    rec.update(
        launcher=str(env.parent),
        commit="a" * 40,
        guard={"cluster": "123", "schema": "0186"},
        volumes={},
    )
    monkeypatch.setattr(processes, "PERMIT", env.parent / "active.json")
    monkeypatch.setattr(processes, "GIT", env.parent / "absent")
    for key in ("generation", "layout", "project"):
        monkeypatch.setenv("LING_PROCESS_" + key.upper(), rec[key])
    monkeypatch.setenv("LING_COMMIT", rec["commit"])
    layout.layout_permit(rec, "check")
    assert processes.permit()["mode"] == "check"
    layout.layout_permit(rec, "closed")
    with pytest.raises(RuntimeError):
        processes.permit()
    layout.layout_permit(rec, "open")
    monkeypatch.setenv("LING_PROCESS_GENERATION", "other")
    with pytest.raises(RuntimeError):
        processes.permit()


def test_worker_restart_is_one_signal_and_needs_new_generation(site, monkeypatch):
    calls = []
    app = {
        "Id": "app-id",
        "Config": {"Labels": {"local.ling.generation": "current"}},
        "State": {"Running": True},
    }
    monkeypatch.setattr(operations, "get_roles", lambda stack, names: {
        "app": app, "db": {"Id": "database", "State": {"Running": True}}
    })
    monkeypatch.setattr(Stack, "run", lambda *args, **kwargs: "t")
    monkeypatch.setattr(
        operations,
        "role_state",
        lambda cid: {"worker": {
            "generation": 1 + len(calls), "pid": 10, "started_at": "2026-02-03T13:01:00Z",
        }},
    )
    monkeypatch.setattr(Stack, "running", lambda self, names: {"app": app})
    monkeypatch.setattr(operations, "docker", lambda *args: calls.append(args))
    monkeypatch.setattr(operations, "worker_observed", lambda stack, since: since == "2026-02-03T13:01:00Z")
    with pytest.raises(BackupError):
        operations.expect_launch(site, ("app",), worker_only=True, before=1)
    assert operations.lifecycle(site, "restart", worker_only=True)["phase"] == "succeeded"
    assert calls == [("kill", "--signal", "USR1", "app-id")]


def test_repair_handoff_returns_to_original_owner_and_does_not_touch_business(site, monkeypatch):
    env = site.group.env_file
    calls = []
    monkeypatch.setattr(repair, "checked_image", lambda name: name)

    def launch(stack, record, image):
        assert repair.swap_file(env).is_file()
        calls.append(image)
        if image == "broken":
            raise BackupError("cannot take ownership")

    monkeypatch.setattr(repair, "launch", launch)
    with pytest.raises(BackupError, match="上一个"):
        repair.repair(site, "broken")
    assert calls == ["broken", "original"]
    assert not repair.swap_file(env).exists()


def test_interrupted_work_permits_same_maintainer_repair_only(site, monkeypatch):
    env = site.group.env_file
    j = Journal(env)
    j.begin(site.group.project, "restore", "restore-job")
    calls = []
    monkeypatch.setattr(repair, "checked_image", lambda name: name)
    monkeypatch.setattr(repair, "launch", lambda stack, record, image: calls.append(image))
    with pytest.raises(PendingOperation):
        repair.repair(site, "replacement")
    assert repair.repair(site)["active"] == "restore-job"
    assert calls == ["original"] and j.inspect()["phase"] == "preparing"


def test_git_and_layout_operations_have_single_owner(site):
    env = site.group.env_file
    save_runtime(
        env, site.group.project, site.group.files, layout="split", git_root=str(env.parent)
    )
    protocol.atomic_write_json(env.parent / "transition.json", {"task": "git-job", "phase": "held"})
    with pytest.raises(PendingOperation, match="git-job"):
        operations.lifecycle(site, "restart", worker_only=True)


def test_portable_cli_entrypoint_loads_without_site_packages(tmp_path):
    cli_script = Path(cli.__file__).resolve()
    result = subprocess.run(
        [sys.executable, "-ISB", str(cli_script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "restart" in result.stdout and "repair" in result.stdout


def test_a_new_worker_does_not_inherit_the_old_polls():
    info = {
        "services": {},
        "processes": {"worker": {"started_at": "2026-01-02T12:00:03+00:00"}},
        "queues": [
            {"name": "worker_main", "state": "stalled", "last_poll_at": "2026-01-02T12:00:01Z"},
            {"name": "worker_media", "state": "idle", "last_poll_at": "2026-01-02T12:00:05Z"},
        ],
    }
    operations.current_polls(info)
    assert info["queues"][0] == {"name": "worker_main", "state": "stalled", "last_poll_at": None}
    assert info["queues"][1]["last_poll_at"].endswith("05Z")


def test_log_options_keep_compose_order_and_reject_empty_follow_loop(tmp_path):
    argv = ["-f", "first.yaml", "-f", "local.yaml", "--dir", str(tmp_path), "logs", "-f"]
    args = cli.parse(argv)
    assert args.compose_file == ["first.yaml", "local.yaml"] and args.follow
    with pytest.raises(BackupError):
        operations.logs(cli.instance(args), 0, True)


def test_git_repair_requires_matching_task_and_the_private_host_channel(site, monkeypatch):
    from deploy.maintenance import service

    env = site.group.env_file
    private = env.parent / "private"
    private.mkdir(mode=0o700)
    transition = private / "transition.json"
    task = protocol.new_request_id()
    old, fix = "a" * 40, "b" * 40
    protocol.atomic_write_json(transition, dict(task=task, phase="held", target=old))
    record = read_runtime(env, site.group.project)
    record.update(git_root=str(private), git_config=str(private / "git.toml"))
    protocol.atomic_write_json(env.parent / ".ling-runtime.json", record)
    monkeypatch.setattr(service, "healthy", lambda *args: True)
    with pytest.raises(BackupError, match="编号"):
        cli.git_repair(site, record, "other-task", fix)
    calls = []
    executor = SimpleNamespace(
        source=SimpleNamespace(root=private),
        transition=SimpleNamespace(path=transition),
        maintain=lambda target, *, resume: calls.append((target, resume)),
    )
    assert cli.git_repair(site, record, task, fix)["target"] == fix
    assert cli.git_repair(site, record, task, fix)["phase"] == "queued"
    with pytest.raises(BackupError, match="待处理"):
        cli.git_repair(site, record, task, None)
    assert service.resume_git(executor) and not service.resume_git(executor)
    assert calls == [(fix, False)]
    # An old selection cannot be applied to a new incarnation of the job.
    cli.git_repair(site, record, task, None)
    protocol.atomic_write_json(transition, dict(task=task, phase="held", target=fix))
    assert not service.resume_git(executor) and calls == [(fix, False)]


def test_split_layout_deduplicates_resolved_installation_group(site, monkeypatch):
    class Group:
        st_gid = 4555

    record = read_runtime(site.group.env_file, site.group.project)
    record.update(requests="/req", status="/state", launcher="/launcher", layout="split")
    data = {
        "services": {
            "api": {
                "group_add": ["${LING_UPDATE_SHARED_GID:?required}", "4555", "1234"],
                "volumes": [],
            },
            "worker": {"volumes": []},
        }
    }
    real_stat = Path.stat
    monkeypatch.setattr(
        Path, "stat", lambda self: Group() if str(self) in ("/req", "/state") else real_stat(self)
    )
    layout.make_application(data, record)
    assert data["services"]["api"]["group_add"] == ["1234", "4555"]
    assert "group_add" not in data["services"]["worker"]


@pytest.mark.parametrize("file_owner,extra", [(0, []), (10002, ["DAC_OVERRIDE", "FOWNER"])])
def test_root_maintenance_can_open_private_journal_and_old_image_channel(
    tmp_path, site, monkeypatch, file_owner, extra
):
    import socket

    env = site.group.env_file
    record = read_runtime(env, site.group.project)
    req, status = tmp_path / "requests", tmp_path / "status"
    req.mkdir()
    status.mkdir()
    record.update(requests=str(req), status=str(status))
    monkeypatch.chdir(tmp_path)
    real_stat = Path.stat

    def ownership(path, *args, **kwargs):
        if path in (env, req, status):
            return SimpleNamespace(st_uid=file_owner, st_gid=10002)
        if path == env.parent:
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=0o40700)
        return real_stat(path, *args, **kwargs)

    with socket.socket(socket.AF_UNIX) as sock, monkeypatch.context() as edit:
        sock.bind("docker.sock")
        edit.setattr(Path, "stat", ownership)
        spec = layout.maintainer_spec(record, {"networks": {}}, {}, tmp_path / "docker.sock")
    assert spec["user"] == "0:10002"
    assert spec["cap_drop"] == ["ALL"] and spec.get("cap_add", []) == extra


def test_logs_db_keeps_registered_files_and_host_options(site, monkeypatch):
    calls = []
    monkeypatch.setattr(
        operations.subprocess, "run", lambda command, **kwargs: calls.append(command)
    )
    operations.logs(site, 8, True, "db")
    assert calls == [[*site.group.argv(), "logs", "--tail", "8", "--follow", "db"]]


def test_cli_distinguishes_unchanged_content_and_newly_queued_git_task(tmp_path, monkeypatch):
    from ling.updates import git_channel

    repo = dict.fromkeys(("status", "requests", "git_root"), str(tmp_path))
    current = "1" * 40
    deployed = dict(current=current, manifest="a" * 64)
    instance = protocol.new_request_id()
    old_task = protocol.new_request_id()
    generation = protocol.new_request_id()
    state = dict(
        **deployed,
        instance=instance,
        generation=generation,
        state="current",
        task_id=old_task,
        target=current,
    )
    protocol.atomic_write_json(tmp_path / "deployment.json", deployed)
    protocol.atomic_write_json(tmp_path / git_channel.STATE, state)
    protocol.atomic_write_json(
        tmp_path / git_channel.HEARTBEAT, dict(instance=instance, at=protocol.iso_now())
    )
    body = dict(action="check", current=current, target=None, generation=generation)
    git_channel.submit(tmp_path, body)
    pending = cli.git_upgrade(repo, None)
    assert pending == dict(id=generation, state="queued", queued=True)
    assert protocol.read_json_file(tmp_path / git_channel.REQUEST)["generation"] == generation
    protocol.remove_file(tmp_path / git_channel.REQUEST)

    # The old offer must not be presented as the result of an unanswered check.
    with monkeypatch.context() as patch:
        clock = iter([0, 31])
        patch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: next(clock)))
        timeout = cli.git_upgrade(repo, None)
        assert timeout["state"] == "unknown" and timeout["id"] == generation
        assert "confirm" not in timeout
    protocol.remove_file(tmp_path / git_channel.REQUEST)

    def publish(directory, request):
        assert request == body
        state.update(
            generation=protocol.new_request_id(),
            task_id=generation,
            target="2" * 40,
            unchanged=True,
        )
        protocol.atomic_write_json(directory / git_channel.STATE, state)

    monkeypatch.setattr(git_channel, "submit", publish)
    result = cli.git_upgrade(repo, None)
    assert result["current"] != result["target"] and result["unchanged"]
    assert "无需重启" in result["message"]
    assert "confirm" not in result


def test_read_only_git_check_exposes_original_request_without_reporting_downtime(site):
    from ling.updates import git_channel

    env = site.group.env_file
    root = env.parent
    save_runtime(
        env,
        site.group.project,
        site.group.files,
        source="git",
        status=str(root),
        requests=str(root),
        git_root=str(root),
        layout="combined",
    )
    job, previous = protocol.new_request_id(), protocol.new_request_id()
    state = dict(state="current", generation=job, task_id=previous, current="1" * 40)
    protocol.atomic_write_json(root / git_channel.STATE, state)
    git_channel.submit(root, dict(action="check", generation=job, current="1" * 40, target=None))
    info = operations.local_status(site)
    assert not info["active"]
    assert info["update"]["state"] == "queued" and info["update"]["task_id"] == job

    state.update(
        action="check", state="checking", task_id=job, generation=protocol.new_request_id()
    )
    protocol.atomic_write_json(root / git_channel.STATE, state)
    info = operations.local_status(site)
    assert not info["active"]
    assert info["update"]["state"] == "checking" and info["update"]["task_id"] == job

    state.update(action="apply", state="stopping")
    protocol.atomic_write_json(root / git_channel.STATE, state)
    assert operations.local_status(site)["active"]["phase"] == "stopping"


@pytest.mark.parametrize("worker_only", [True, False])
@pytest.mark.parametrize("layout_name", ["split", "combined"])
def test_restart_with_stopped_database_leaves_start_available(
    site, monkeypatch, layout_name, worker_only
):
    env = site.group.env_file
    save_runtime(env, site.group.project, site.group.files, layout=layout_name, source="source")
    journal = Journal(env)
    events = []
    roles = layout.app_services(layout_name)
    containers = {
        name: {"Id": name + "-id", "State": {"Running": False}}
        for name in ("db", *roles)
    }
    monkeypatch.setattr(
        operations, "get_roles", lambda stack, names: {n: containers[n] for n in names}
    )
    monkeypatch.setattr(operations, "docker", lambda *args, **kwargs: events.append(args))
    monkeypatch.setattr(Stack, "migration", lambda self: "0186")
    monkeypatch.setattr(operations, "expect_launch", lambda *args, **kwargs: None)
    with pytest.raises(BackupError, match="ling start"):
        operations.lifecycle(site, "restart", worker_only=worker_only)
    assert not journal.inspect() and not events

    # A restart persisted by an earlier version cannot finish against an offline DB.
    prior = ("worker",) if worker_only and layout_name == "split" else roles
    journal.begin(
        site.group.project, "restart", "recovery", worker_only=worker_only,
        containers={name: name + "-id" for name in prior},
    )
    journal.save("starting", opened=True)
    with pytest.raises(BackupError, match="ling start"):
        operations.lifecycle(site, "restart", resume="recovery")
    containers[prior[0]]["Id"] = "replacement"
    with pytest.raises(BackupError, match="容器已经变化"):
        operations.lifecycle(site, "start")
    assert journal.inspect()["id"] == "recovery" and not events
    containers[prior[0]]["Id"] = prior[0] + "-id"
    result = operations.lifecycle(site, "start")
    assert result["phase"] == "succeeded" and result["id"] == "recovery"
    assert events == [("start", "db-id"), ("start", *(name + "-id" for name in roles))]
    assert not journal.inspect()


@pytest.mark.parametrize("interruption", ["before", "before_ack", "after_ack", "started"])
def test_worker_restart_resumes_only_the_unfinished_generation(
    site, tmp_path, monkeypatch, interruption
):
    monkeypatch.setattr(processes, "RUN", tmp_path)
    monkeypatch.setenv("LING_PROCESS_API_GROUPS", "10002")
    stops = []

    class Worker:
        pid = 24
        code = None

        def poll(self):
            return self.code

        def terminate(self):
            stops.append(self.pid)
            self.code = -signal.SIGTERM

    monkeypatch.setattr(processes.subprocess, "Popen", lambda *args, **kwargs: Worker())
    worker = processes.Role("worker")
    worker.start()
    original = worker.started_at
    app = {
        "Id": "app-id",
        "Config": {"Labels": {"local.ling.generation": "current"}},
        "State": {"Running": True},
    }
    monkeypatch.setattr(operations, "get_roles", lambda stack, names: {
        "app": app, "db": {"Id": "database", "State": {"Running": True}}
    })
    monkeypatch.setattr(Stack, "run", lambda *args, **kwargs: "t")
    monkeypatch.setattr(Stack, "running", lambda self, names: {"app": app})
    monkeypatch.setattr(operations, "role_state", lambda cid: {"worker": worker.view()})
    launches = []
    monkeypatch.setattr(
        operations, "worker_observed", lambda stack, since: launches.append(since) or since != original
    )
    attempts = []

    def send(*args):
        assert args[:2] == ("exec", "app-id") and args[-4] == "restart-worker"
        task, generation, stamp = args[-3:]
        attempts.append(task)
        if len(attempts) == 1 and interruption == "before":
            raise KeyboardInterrupt
        processes.request_worker_restart(task, int(generation), stamp)
        if len(attempts) == 1 and interruption == "before_ack":
            raise KeyboardInterrupt
        assert processes.take_worker_restart(worker)
        if len(attempts) == 1 and interruption == "after_ack":
            raise KeyboardInterrupt
        worker.tick(False)
        worker.tick(False)
        if len(attempts) == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(operations, "docker", send)
    with pytest.raises(KeyboardInterrupt):
        operations.lifecycle(site, "restart", worker_only=True)
    journal = Journal(site.group.env_file)
    task = journal.inspect()["id"]
    if interruption == "before_ack":
        # The host cannot tell whether the first submission reached PID 1.
        (tmp_path / "restart-worker.json").unlink()
    if interruption == "after_ack":
        worker.tick(False)
        worker.tick(False)
    result = operations.lifecycle(site, "restart", resume=task)
    assert result["phase"] == "succeeded" and not journal.inspect()
    assert set(attempts) == {task}
    assert stops == [24] and worker.generation == 2
    assert launches == [worker.started_at]
    processes.request_worker_restart(task, 1, original)
    assert not processes.take_worker_restart(worker)
    processes.request_worker_restart("older", 1, original)
    assert not processes.take_worker_restart(worker)
    assert stops == [24]
