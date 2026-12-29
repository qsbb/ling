"""Functional coverage for portable backups, interruption and loss of original state."""

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from deploy.backup import backup_restore_executor as executor
from deploy.backup import restore_full as rf
from deploy.backup.backup_restore_executor import run_job
from deploy.cli.ling import ComposeGroup
from deploy.maintenance.journal import Journal, PendingOperation

from ling.backup_restore import FILES, FORMAT, PORTABLE, BackupError, backup_details


def archive(
    tmp_path: Path, *, source="git", layout="split", legacy=False, missing=None, **overrides
):
    names = set(FILES)
    services = ["api", "worker", "db"]
    extra = {}
    if not legacy:
        names.update(("deployment.json", "recovery.tar"))
        if source == "git":
            names.add("snapshot.tar")
        if source == "source":
            names.add("web.tar")
        if layout == "combined":
            services = ["db", "app", "maintainer"]
        extra.update(source=source, layout=layout, data_cutoff_at="2026-01-01T00:00:00Z")
    names.discard(missing)
    members = {name: name.encode() for name in names}
    members["settings.json"] = json.dumps(
        dict(
            app={"LING_GIT_UPDATE_ENABLED": "1"} if source == "git" else {},
            postgres=dict(POSTGRES_PASSWORD="fixture", PGDATA=rf.DB_PATH),
        )
    ).encode()
    doc = dict(
        format=FORMAT if legacy else PORTABLE,
        files={name: hashlib.sha256(data).hexdigest() for name, data in members.items()},
        images=dict.fromkeys(services, "sha256:" + "a" * 64),
        version="1.0",
        commit="b" * 40,
        migration="0186_merge_voice_video",
        created_at="2026-01-01T00:10:00Z",
        **extra,
    )
    file = tmp_path / "portable.ling-backup"
    with ZipFile(file, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
        z.writestr("manifest.json", json.dumps({**doc, **overrides}))
    return file


@pytest.mark.parametrize("source", ["source", "image", "git"])
@pytest.mark.parametrize("layout", ["split", "combined"])
def test_archive_identifies_actual_deployment_and_two_independent_times(tmp_path, source, layout):
    path = archive(tmp_path, source=source, layout=layout)
    info = backup_details(path)
    assert (info["source"], info["layout"]) == (source, layout)
    assert info["data_cutoff_at"] < info["created_at"]
    assert not info.get("verified_at")
    assert backup_details(path)["archive_id"] == info["archive_id"]


@pytest.mark.parametrize(
    "change",
    [
        dict(missing="snapshot.tar"),
        dict(missing="recovery.tar"),
        dict(data_cutoff_at="2026-01-01T00:20:00Z"),
        dict(data_cutoff_at="2026-01-01T00:01:00"),
        dict(source="other"),
        dict(layout="other"),
        dict(commit="short"),
    ],
)
def test_malformed_new_snapshot_cannot_be_treated_as_legacy(tmp_path, change):
    with pytest.raises(BackupError):
        backup_details(archive(tmp_path, **change))


def stack(tmp_path):
    return rf.Stack(ComposeGroup("example", (), tmp_path / ".env"))


def test_legacy_git_package_can_be_extracted_without_running_its_image(tmp_path, monkeypatch):
    path = archive(tmp_path, legacy=True)
    deployed = stack(tmp_path)
    deployed.group.env_file.touch()
    monkeypatch.setattr(rf, "docker", lambda *_args, **_kwargs: pytest.fail("must not load images"))
    assert backup_details(path)["data_cutoff_at"] is None
    with pytest.raises(BackupError, match="旧 Git"):
        rf.restore_snapshot(deployed, path)
    data = tmp_path / "offline"
    rf.extract_data(path, data)
    assert set(p.name for p in data.iterdir()) == {"settings.json", "database.dump", "data.tar"}
    assert (data / "database.dump").read_bytes() == b"database.dump"


def test_existing_volume_is_not_an_empty_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(rf, "docker", lambda *args: "" if args[0] == "ps" else "example_db-data")
    with pytest.raises(BackupError, match="数据卷"):
        rf.is_empty(stack(tmp_path))


def test_only_the_confirmed_maintenance_container_can_remain(tmp_path, monkeypatch):
    service = {
        "com.docker.compose.service": "maintainer",
        "local.ling.maintenance": str((tmp_path / ".env").resolve()),
    }
    monkeypatch.setattr(rf, "docker", lambda *args: "container" if args[0] == "ps" else "")
    monkeypatch.setattr(rf, "inspect_container", lambda _: {"Config": {"Labels": service}})
    assert rf.is_empty(stack(tmp_path))
    service["local.ling.maintenance"] = "/unrelated"
    with pytest.raises(BackupError, match="已有容器"):
        rf.is_empty(stack(tmp_path))


def test_resume_rejects_a_different_job_and_never_resets_opened(tmp_path):
    journal = Journal(tmp_path / ".env")
    journal.begin("example", "restore", "original")
    journal.save("opening", opened=True)
    restarted = Journal(tmp_path / ".env")
    with pytest.raises(PendingOperation):
        restarted.resume("example", "restore", "wrong")
    with pytest.raises(PendingOperation):
        restarted.begin("example", "restore", "second")
    assert restarted.resume("example", "restore", "original")["opened"]
    with pytest.raises(PendingOperation):
        restarted.save("restore", opened=False)
    assert journal.inspect()["opened"]
    restarted.finish()
    assert not journal.inspect()


def test_missing_revocation_window_does_not_open_without_acknowledgment(tmp_path, monkeypatch):
    Journal(tmp_path / ".env").begin("example", "restore", "task", fresh=True, restart=[])
    record = Journal(tmp_path / ".env")
    record.resume("example", "restore", "task")
    record.save("review_data")
    monkeypatch.setattr(rf, "docker", lambda *args, **kw: pytest.fail("must remain closed"))
    with pytest.raises(BackupError, match="回执"):
        rf.resume_maintenance(stack(tmp_path), "task")
    assert not record.inspect()["opened"]


def test_duplicate_archive_name_is_bound_to_its_validated_manifest(tmp_path, monkeypatch):
    deployed = stack(tmp_path)
    deployed.group.env_file.touch()
    archive_id = backup_details(archive(tmp_path))["archive_id"]
    replacement = archive(tmp_path, commit="e" * 40)
    monkeypatch.setattr(
        rf, "docker", lambda *args, **kw: pytest.fail("no Docker mutation expected")
    )
    with pytest.raises(BackupError, match="确认后"):
        rf.restore_snapshot(deployed, replacement, archive_id=archive_id)


def test_restore_cannot_claim_another_job_filename(tmp_path):
    job = tmp_path / ("b" * 32 + ".json")
    job.write_text(json.dumps({"id": "a" * 32, "action": "create", "status": "queued"}))
    run_job(stack(tmp_path), job, tmp_path)
    assert json.loads(job.read_text())["status"] == "failed"
    assert not Journal(tmp_path / ".env").inspect()


def test_interrupted_backup_only_starts_prior_running_containers(tmp_path, monkeypatch):
    deployed = stack(tmp_path)
    record = Journal(tmp_path / ".env")
    record.begin(
        "example",
        "backup",
        "backup",
        restart=["api"],
        containers={"api": "same", "worker": "stopped"},
    )
    record.save("backing_up")
    calls = []
    monkeypatch.setattr(rf.Stack, "run", lambda self, *args: "id")
    monkeypatch.setattr(rf, "inspect_container", lambda _: {"Id": "other"})
    monkeypatch.setattr(rf, "docker", lambda *args, **kw: calls.append(args))
    with pytest.raises(BackupError):
        rf.resume_maintenance(deployed, "backup")
    assert not calls
    monkeypatch.setattr(rf, "inspect_container", lambda _: {"Id": "same"})
    rf.resume_maintenance(deployed, "backup")
    assert calls == [("start", "same")]
    assert not record.inspect()


def test_restore_preserves_private_onebot_directory_and_key(tmp_path):
    import subprocess
    import sys
    import tarfile

    source = tmp_path / "source"
    source.mkdir()
    (source / "run").mkdir(mode=0o700)
    key = source / "root.key"
    key.write_text("example")
    key.chmod(0o600)
    archive = tmp_path / "data.tar"
    with tarfile.open(archive, "w") as out:
        out.add(source, arcname=".")
    data = tmp_path / "data"
    data.mkdir()
    with archive.open("rb") as stream:
        subprocess.run(
            [sys.executable, "-I", "-c", rf.UNPACK.replace("'/data'", repr(str(data)))],
            stdin=stream,
            check=True,
        )
    assert (data / "run").stat().st_mode & 0o777 == 0o700
    assert (data / "root.key").stat().st_mode & 0o777 == 0o600
    assert (data / "root.key").read_text() == "example"


@pytest.mark.parametrize("origin", ["image", "source"])
def test_restore_overrides_previous_program_digest_for_both_update_routes(
    tmp_path, monkeypatch, origin
):
    root = tmp_path / "restore"
    root.mkdir()
    old = "ghcr.io/qsbb/ling-api@sha256:" + "1" * 64
    tag = "ghcr.io/qsbb/ling-api@sha256:" + "2" * 64
    project = stack(tmp_path)
    project.group.env_file.write_text("LING_APP_IMAGE=" + old + "\n")
    live = {"app": {"Config": {"Env": ["LING_APP_IMAGE=" + old]}, "Mounts": []}}
    volumes = {"db-data": "fresh-pg", "app-data": "fresh-data"}
    monkeypatch.setattr(rf.portable, "unpack_folder", lambda _, folder: folder.mkdir())

    def render(group):
        services = {
            "app": {"image": old, "environment": {"LING_APP_IMAGE": old}},
            "db": {"image": "db", "environment": {}},
        }
        if group.group.files:
            settings = json.loads(group.group.files[-1].read_bytes())
            for name, change in settings["services"].items():
                env = services[name]["environment"]
                env.update(change["environment"])
                services[name].update(change, environment=env)
        for name in services:
            key = "app-data" if name == "app" else "db-data"
            destination = "/data" if name == "app" else rf.DB_PATH
            services[name]["volumes"] = [{"type": "volume", "source": key, "target": destination}]
        return dict(services=services, volumes={k: {"name": v} for k, v in volumes.items()})

    monkeypatch.setattr(rf.Stack, "config", render)
    target, _ = rf.recovery_overlay(
        project,
        root,
        tmp_path,
        {"source": origin, "files": {}},
        {"api": tag, "worker": tag, "db": "db"},
        volumes,
        {},
        {"POSTGRES_PASSWORD": "fake", "PGDATA": rf.DB_PATH},
        live,
        None,
    )
    service = target.config()["services"]["app"]
    assert service["image"] == tag
    assert service["environment"]["LING_APP_IMAGE"] == (tag if origin == "image" else "")
    assert service["environment"]["LING_PROCESS_SOURCE"] == origin
    assert service["environment"]["LING_RUN_MIGRATIONS"] == "0"


@pytest.mark.parametrize("after_restart", [True, False])
def test_console_resumes_restore_with_original_job_and_receipt(
    tmp_path, monkeypatch, after_restart
):
    channel = tmp_path / "channel"
    for child in ("jobs", "archives", "verified"):
        (channel / child).mkdir(parents=True)
    deployed = stack(tmp_path)
    file = archive(channel / "archives")
    identity = backup_details(file)["archive_id"]
    task = "d" * 32
    job = channel / "jobs" / (task + ".json")
    request = dict(id=task, action="restore", name=file.name, archive_id=identity)
    job.write_text(json.dumps(dict(request, status="queued")))
    journal = Journal(deployed.group.env_file)
    directory = tmp_path / ".ling-restores" / task
    directory.mkdir(parents=True)
    monkeypatch.setattr(executor, "prepare_channel", lambda stack: channel)

    def late_failure(stack, snapshot, *, task_id, archive_id):
        assert snapshot == file and task_id == task and archive_id == identity
        journal.begin(
            "example",
            "restore",
            task,
            directory=str(directory),
            archive=file.name,
            archive_id=identity,
        )
        journal.save("held", opened=True)
        raise BackupError("原任务需继续")

    monkeypatch.setattr(executor, "restore_snapshot", late_failure)
    with executor.active(deployed):
        assert executor.once(deployed, channel)
        assert json.loads(job.read_text())["status"] == "running"
        assert not list((channel / "verified").iterdir())
    with executor.active(deployed):
        assert json.loads(job.read_text())["status"] == "running"
        journal.finish(verified_at="2026-01-01T01:00:00Z")
        # A host restart can finish before the poller observes the resume.
        journal.begin("example", "restart", "unrelated")
        journal.finish()
        if not after_restart:
            executor.once(deployed, channel)
            assert json.loads(job.read_text()) == dict(request, status="succeeded")
    with executor.active(deployed):
        assert json.loads(job.read_text()) == dict(request, status="succeeded")
        receipt = channel / "verified" / (identity + ".json")
        assert json.loads(receipt.read_text()) == dict(
            archive_id=identity, verified_at="2026-01-01T01:00:00Z"
        )
        assert not executor.once(deployed, channel)


@pytest.mark.parametrize("mismatch", ["action", "project", "archive_id", "archive"])
def test_restart_never_certifies_an_unrelated_restore(tmp_path, monkeypatch, mismatch):
    channel = tmp_path / "channel"
    for child in ("jobs", "archives", "verified"):
        (channel / child).mkdir(parents=True)
    deployed = stack(tmp_path)
    task = "f" * 32
    job = channel / "jobs" / (task + ".json")
    request = dict(id=task, action="restore", name="one.ling-backup", archive_id="1" * 64)
    job.write_text(json.dumps(dict(request, status="running")))
    journal = Journal(deployed.group.env_file)
    result = dict(
        id=task,
        action="restore",
        project="example",
        archive=request["name"],
        archive_id=request["archive_id"],
        phase="succeeded",
        verified_at="2026-01-01T01:00:00Z",
    )
    result[mismatch] = "2" * 64
    journal.last.write_text(json.dumps(result))
    monkeypatch.setattr(executor, "prepare_channel", lambda stack: channel)
    with executor.active(deployed):
        assert json.loads(job.read_text())["status"] == "failed"
        assert not list((channel / "verified").iterdir())


@pytest.mark.parametrize("case", ["done", "published", "changed", "missing", "unknown"])
def test_web_backups_keep_independent_proof_until_acknowledged(tmp_path, case):
    deployed = stack(tmp_path)
    journal = Journal(deployed.group.env_file)
    channel = tmp_path / "channel"
    for directory in ("jobs", "archives"):
        (channel / directory).mkdir(parents=True)
    tickets = []
    for index, task in enumerate(("a" * 32, "scheduled-2026-12-29")):
        path = archive(channel / "archives", version=f"1.{index}").rename(
            channel / "archives" / f"ling-20261229-10000{index}-12345678.ling-backup"
        )
        identity = backup_details(path)["archive_id"]
        journal.begin("example", "backup", task, web_backup=True, output=path.name)
        journal.save("packaging", opened=True, archive_id=identity)
        journal.finish("interrupted" if case == "published" else "succeeded")
        receipt = journal.backup_result_path(task)
        assert json.loads(receipt.read_text())["archive_id"] == identity
        job = channel / "jobs" / (task + ".json")
        job.write_text(json.dumps(dict(id=task, action="create", status="running")))
        tickets.append((job, path, identity, receipt))

    journal.begin("example", "restart", "other")
    journal.finish()
    for job, path, identity, receipt in tickets:
        if case == "changed":
            archive(channel / "archives", version="3.0").replace(path)
        if case == "missing":
            path.unlink()
        if case == "unknown":
            receipt.unlink()
        executor._reconcile(deployed, job, json.loads(job.read_text()))
        result = json.loads(job.read_text())
        if case in ("done", "published"):
            assert result["status"] == "succeeded"
            assert (result["name"], result["archive_id"]) == (path.name, identity)
            assert not receipt.exists()
        else:
            assert result["status"] == "unknown"
            assert "核对" in result["error"]
            assert "name" not in result
