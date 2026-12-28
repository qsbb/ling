"""Exercise the host adapter without Docker. No commands in these tests reach a daemon."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from deploy.update import git_backup as backup
from deploy.update import git_runtime, git_schema, git_source

from ling.updates import protocol


@pytest.fixture
def host(tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir()
    folder = tmp_path / "backup"
    folder.mkdir(mode=0o700)
    env = tmp_path / "config.env"
    env.write_text("config")
    path = tmp_path / "base.yaml"
    path.write_text("services: {}")
    commit = "b" * 40
    for name in ("deployment.json", commit + ".compose.json"):
        (private / name).write_text("{}")
    config = dict(
        project="test",
        env_file=str(env),
        compose_files=[str(path)],
        backup_dir=str(folder),
        initial_commit="a" * 40,
        initial_snapshot=str(tmp_path / "initial"),
        requests=str(tmp_path / "requests"),
        status=str(tmp_path / "status"),
        port=6520,
    )
    runtime = git_runtime.ComposeRuntime(
        config, SimpleNamespace(root=private, path=lambda rev: Path.cwd())
    )
    runtime.guarded = True
    app = dict(
        Image="image-id",
        Mounts=[{"Name": "test-data", "Destination": "/data"}],
        Config={
            "Env": [
                "LING_ENV=production",
                "LING_DATABASE_URL=postgresql+asyncpg://ling:test@db:5432/ling",
            ]
        },
    )
    db = dict(Image="postgres-id", Id="db-container")
    commands = []
    runtime._container = lambda role: db.copy() if role == "db" else app
    runtime.check_stopped = lambda: commands.append("stopped")

    def sql(container, query, db="ling"):
        if query == git_schema.FACTS:
            return json.dumps(
                dict(
                    database=db,
                    tables=True,
                    cluster="cluster",
                    heads=[git_schema.BEFORE],
                    columns=None,
                )
            )
        return "256"

    def run(*args):
        commands.append(args)
        if args[1] == "ps":
            return ""
        if "ps" in args:
            return "drill"

    def command(args, **kw):
        commands.append(args)
        if args[:2] == ["docker", "run"]:
            assert "container:db-container" in args and "image-id" in args
            length = int(args[-1])
            assert kw["input"][:length] == Path(git_schema.__file__).read_bytes()
            assert "postgresql" not in str(args)
            assert json.loads(kw["input"][length:])["cluster"] == "cluster"
            return
        cfg = kw["env"]
        compose = Path(cfg["LING_COMPOSE_FILE"])
        services = json.loads(compose.read_text())["services"]
        if args[1].endswith("/backup.sh"):
            assert cfg["LING_COMPOSE_PROJECT"] == "test"
            assert services["api"]["image"] == "image-id"
            out = Path(args[2])
            (out / "keys").mkdir()
            (out / "keys/root.key").write_text("sample")
            (out / "ling-test.dump").write_text("sample database")
            (out / "tombstones-test.txt").write_text("")
            (out / "media-test.tar").write_text("sample media")
            (out / "manifest-test.txt").write_text(
                "app_data_read=oneshot\ntombstones_state=ok\nkeys_root=present\nmedia_state=present\n"
                f"keys_env_set={str(bool(cfg.get('LING_ROOT_KEY'))).lower()}\n"
                f"dump_sha256={backup._digest(out / 'ling-test.dump')}\n"
                f"keys_root_sha256={backup._digest(out / 'keys/root.key')}\n"
                f"tombstones_sha256={backup._digest(out / 'tombstones-test.txt')}\n"
                f"media_sha256={backup._digest(out / 'media-test.tar')}\n"
            )
        else:
            assert cfg["LING_COMPOSE_PROJECT"] != "test"
            assert services["db"]["network_mode"] == "none" and "volumes" not in services["db"]
            assert args[-1] == "ling_drill"
            assert Path(cfg["LING_DRILL_ROOT_KEY_FILE"]).read_text() == "sample"

    monkeypatch.setattr(backup, "_sql", sql)
    monkeypatch.setattr(backup, "run", run)
    monkeypatch.setattr(backup.subprocess, "run", command)
    return SimpleNamespace(
        runtime=runtime,
        commit=commit,
        folder=folder,
        private=private,
        env=env,
        commands=commands,
        db=db,
        app=app,
        task=protocol.new_request_id(),
    )


def test_drill_is_separate_and_backup_is_required_before_explicit_migration(host):
    point = backup.RecoveryPoint(host.runtime, host.commit)
    point.save(host.task)
    assert not (host.folder / host.task / "keys/root.key").exists()
    assert (host.private / "recovery" / host.task / "root.key").read_text() == "sample"
    with pytest.raises(git_source.Refused, match="backup"):
        point.migrate(host.commit, "cluster")
    point.drill(host.task)
    assert any(args[-2:] == ("down", "--volumes") for args in host.commands)
    point.migrate(host.commit, "cluster")
    assert host.commands[-1][:2] == ["docker", "run"]
    (host.folder / host.task / "ling-test.dump").write_text("changed")
    with pytest.raises(git_source.Refused, match="backup"):
        point.migrate(host.commit, "cluster")


def test_no_migration_when_identity_or_files_change(host):
    point = backup.RecoveryPoint(host.runtime, host.commit)
    host.db["Id"] = "different"
    with pytest.raises(git_source.Refused, match="database"):
        point.save(host.task)
    host.db["Id"] = "db-container"
    host.env.write_text("changed")
    with pytest.raises(git_source.Refused, match="deployment"):
        point.save(host.task)
    host.folder.chmod(0o755)
    with pytest.raises(git_source.Refused, match="backup_dir"):
        backup.RecoveryPoint(host.runtime, host.commit)
    assert not any(args[:2] == ["docker", "run"] for args in host.commands)


@pytest.mark.parametrize("private", [True, False])
def test_verification_record_must_remain_intact_until_migration(host, private):
    point = backup.RecoveryPoint(host.runtime, host.commit)
    point.save(host.task)
    point.drill(host.task)
    directory = host.private / "recovery" if private else host.folder
    (directory / host.task / "verified.json").unlink()
    with pytest.raises(git_source.Refused, match="backup"):
        point.migrate(host.commit, "cluster")
    assert not any(args[:2] == ["docker", "run"] for args in host.commands)


@pytest.mark.parametrize("name", ["0-config.env", "root-key.env", "root.key", "3-deployment.json"])
def test_drill_refuses_missing_or_replaced_private_material(host, name):
    host.app["Config"]["Env"].append("LING_ROOT_KEY=sample-env")
    point = backup.RecoveryPoint(host.runtime, host.commit)
    point.save(host.task)
    item = host.private / "recovery" / host.task / name
    if name == "root-key.env":
        item.write_text("changed")
    else:
        item.unlink()
    with pytest.raises(git_source.Refused, match="backup"):
        point.drill(host.task)
    with pytest.raises(git_source.Refused, match="backup"):
        point.migrate(host.commit, "cluster")
    assert not any(args[:2] == ["docker", "run"] for args in host.commands)


def test_guarded_plan_requires_both_services_to_wait_for_permission(host):
    runtime = host.runtime
    backup.install_boot(runtime)
    config = json.loads(Path(runtime.plan(host.commit)[-1]).read_text())
    for role in ("api", "worker"):
        spec = config["services"][role]
        assert spec["entrypoint"] == ["python", "-I", "-B", "/run/ling-boot/git_boot.py"]
        assert spec["command"] == [role]
        assert str(runtime.boot) + ":/run/ling-boot:ro" in spec["volumes"]
    (runtime.boot / "git_boot.py").write_text("unexpected")
    with pytest.raises(git_source.Refused, match="host_tool"):
        backup.install_boot(runtime)


def test_progress_does_not_bind_an_unrelated_service_port(host):
    host.runtime.config.update(maintenance_bind="127.0.0.1", port=6520)
    ports = {"8888/tcp": [{"HostIp": "127.0.0.1", "HostPort": "6520"}]}
    host.app["HostConfig"] = {"PortBindings": ports}
    with pytest.raises(git_source.Refused, match="deployment"):
        host.runtime.progress_address()
    ports["6520/tcp"] = ports.pop("8888/tcp")
    assert host.runtime.progress_address() == ("127.0.0.1", 6520)
    host.runtime.config["maintenance_bind"] = "0.0.0.0"
    with pytest.raises(git_source.Refused, match="deployment"):
        host.runtime.progress_address()


@pytest.mark.parametrize("answer", ["t", "f"])
def test_worker_needs_post_startup_evidence(host, monkeypatch, answer):
    calls = []

    def query(*args, **kwargs):
        calls.append(args)
        return answer

    host.app["State"] = {"Running": True, "StartedAt": "2026-01-01T11:30:15.000000000Z"}
    monkeypatch.setattr(git_runtime, "run", query)
    assert host.runtime.worker_started() == (answer == "t")
    assert "2026-01-01T11:30:15+00:00" in calls[-1][-1]
    assert "main_poll" in calls[-1][-1] and "startup" in calls[-1][-1]
    host.app["State"]["Running"] = False
    assert not host.runtime.worker_started()


def test_chain_rehearses_before_real_migration_and_rejects_replaced_step(
    host, monkeypatch, tmp_path
):
    import hashlib

    step = tmp_path / "migrations/versions/0173_note.py"
    step.parent.mkdir(parents=True)
    step.write_bytes(b"verified")
    host.runtime.path = lambda rev: tmp_path
    host.runtime.source.verify = lambda rev: None
    host.runtime.next_commit = "c" * 40
    host.runtime.chain = [
        dict(
            previous=git_schema.AFTER,
            revision="0173_note",
            digest=hashlib.sha256(step.read_bytes()).hexdigest(),
            sql=["ALTER TABLE sample ADD note text"],
        )
    ]
    migrated = []

    def sql(container, query, db="ling"):
        if query != git_schema.FACTS:
            return "1"
        new = container == "drill" and migrated
        return json.dumps(
            dict(
                tables=True,
                database=db,
                cluster=container,
                columns={
                    "detail": ["character varying", 120, "YES", None],
                    "night": ["json", None, "YES", None],
                },
                heads=["0173_note" if new else git_schema.AFTER],
                shape="after" if new else "before",
            )
        )

    monkeypatch.setattr(backup, "_sql", sql)
    point = backup.RecoveryPoint(host.runtime, host.commit)
    monkeypatch.setattr(point, "_migrate", lambda *args: migrated.append(args))
    point.save(host.task)
    point.drill(host.task)
    assert (
        len(migrated) == 1
        and migrated[0][0] == "drill"
        and migrated[0][-1]["database"] == "ling_drill"
    )
    assert migrated[0][-1]["expected"] is None and "test@" not in migrated[0][-1]["url"]
    point.migrate(host.runtime.next_commit, "db-container")
    assert (
        len(migrated) == 2
        and migrated[1][0] == "db-container"
        and migrated[1][-1]["expected"] == "after"
    )
    step.write_bytes(b"changed")
    with pytest.raises(git_source.Refused, match="schema"):
        point.migrate(host.runtime.next_commit, "db-container")
    assert len(migrated) == 2


@pytest.mark.parametrize("clone_ok", [True, False])
@pytest.mark.parametrize("last", [b"last", b"", b"x" * 84000])
def test_incremental_outputs_are_independent_full_snapshots(tmp_path, monkeypatch, clone_ok, last):
    import shutil
    from io import BytesIO

    from deploy.update import git_delta

    base = tmp_path / "base"
    output = tmp_path / "new"
    same = b"a" * git_delta.BLOCK
    base.write_bytes(same + b"b" * 123)

    def clone(src, dst):
        if clone_ok:
            shutil.copyfile(src, dst)
        return clone_ok

    monkeypatch.setattr(git_delta, "clone", clone)
    assert git_delta.store(BytesIO(same + last), base, output) == (len(same) if clone_ok else 0)
    assert base.read_bytes() == same + b"b" * 123
    base.unlink()
    assert output.read_bytes() == same + last and not output.stat().st_mode & 0o077
