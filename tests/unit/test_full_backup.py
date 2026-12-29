"""Verify backup member integrity before the Docker runtime is involved."""

import hashlib
import json
import tarfile
from io import BytesIO
from zipfile import ZipFile

import pytest
from deploy.backup import restore_full
from deploy.backup.restore_full import (
    Stack,
    restore_snapshot,
    unpack_snapshot,
    verify_rollback_target,
)
from deploy.cli.ling import ComposeGroup

from ling.backup_restore import FILES, FORMAT, BackupError, file_digest


def test_verified_members_are_the_bytes_written_to_the_staging_area(tmp_path):
    bundle_path = tmp_path / "fixture.ling-backup"
    material = tmp_path / "material"
    material.write_bytes(b"fixture")
    manifest = {
        "format": FORMAT,
        "files": dict.fromkeys(FILES, file_digest(material)),
        "images": dict.fromkeys(("api", "db", "worker"), "sha256:" + "b" * 64),
        "version": "1.2.3",
        "commit": "fixture",
        "migration": "0001",
        "created_at": "2026-01-01T12:00:00Z",
    }
    stage = tmp_path / "stage"
    stage.mkdir()
    for contents in (b"fixture", b"changed"):
        with ZipFile(bundle_path, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            for name in FILES:
                archive.writestr(name, contents if name == "database.dump" else b"fixture")
        if contents == b"fixture":
            assert unpack_snapshot(bundle_path, stage) == manifest
            assert (stage / "database.dump").read_bytes() == contents
        else:
            with pytest.raises(BackupError, match="database.dump"):
                unpack_snapshot(bundle_path, stage)


def test_compose_config_reports_effective_environment(monkeypatch, tmp_path):
    stack = Stack(ComposeGroup("fixture", (), tmp_path / ".env"))
    model = {"services": {"api": {"environment": {"LING_ROOT_KEY": "fixture$$suffix"}}}}
    monkeypatch.setattr(Stack, "run", lambda *args: json.dumps(model))

    assert stack.config()["services"]["api"]["environment"]["LING_ROOT_KEY"] == "fixture$suffix"


@pytest.mark.parametrize(
    ("containers", "message"), [("existing-container\n", "已有容器"), ("", "备份包已损坏")],
)
def test_missing_env_checks_project_before_loading_archive(monkeypatch, tmp_path, containers, message):
    stack = Stack(ComposeGroup("fixture", (), tmp_path / ".env"))
    archive = tmp_path / "fixture.ling-backup"
    archive.write_bytes(b"invalid archive")
    calls = []

    def docker(*args):
        calls.append(args)
        return containers

    monkeypatch.setattr(restore_full, "docker", docker)
    with pytest.raises(BackupError, match=message):
        restore_snapshot(stack, archive)

    label = "label=com.docker.compose.project=fixture"
    expected = ("container", "inspect", containers.strip()) if containers else (
        "volume", "ls", "-q", "--filter", label
    )
    assert calls == [("ps", "-aq", "--filter", label), expected]
    assert not stack.group.env_file.exists()


@pytest.mark.parametrize("truncated", [False, True])
def test_restore_checks_image_archive_before_loading(monkeypatch, tmp_path, truncated):
    image_bytes = BytesIO()
    with tarfile.open(fileobj=image_bytes, mode="w") as archive:
        for name, data in (("manifest.json", b"[]"), ("layer.tar", b"fixture image layer")):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, BytesIO(data))

    images = image_bytes.getvalue()
    if truncated:
        with tarfile.open(fileobj=BytesIO(images)) as archive:
            images = images[:archive.getmember("layer.tar").offset_data]

    members = dict.fromkeys(FILES, b"fixture")
    members["images.tar"] = images
    members["settings.json"] = json.dumps({
        "app": {},
        "postgres": {"POSTGRES_PASSWORD": "fixture", "PGDATA": "/var/lib/postgresql/data/pgdata"},
    }).encode()
    manifest = {
        "format": FORMAT,
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in members.items()},
        "images": dict.fromkeys(("api", "db", "worker"), "sha256:" + "b" * 64),
        "version": "1.2.3",
        "commit": "fixture",
        "migration": "0001",
        "created_at": "2026-01-01T12:00:00Z",
    }
    bundle = tmp_path / "fixture.ling-backup"
    with ZipFile(bundle, "w") as zip_archive:
        zip_archive.writestr("manifest.json", json.dumps(manifest))
        for name, data in members.items():
            zip_archive.writestr(name, data)

    env = tmp_path / ".env"
    env.write_text("LING_PORT=6520\n")
    stack = Stack(ComposeGroup("fixture", (), env))
    calls = []

    def docker(*args):
        calls.append(args[:2])
        raise BackupError("到达镜像加载")

    monkeypatch.setattr(restore_full, "docker", docker)
    message = "备份镜像归档已损坏或不完整" if truncated else "到达镜像加载"
    with pytest.raises(BackupError, match=message):
        restore_snapshot(stack, bundle)

    assert calls == ([] if truncated else [("image", "load")])
    assert env.read_text() == "LING_PORT=6520\n"


@pytest.mark.parametrize(
    ("old_setting", "compose_setting", "matches"),
    [(None, "1", True), ("", "1", True), (None, "0", False), ("0", "0", True), ("", "", True)],
)
def test_rollback_accepts_effective_source_migrations_setting(
    monkeypatch, tmp_path, old_setting, compose_setting, matches,
):
    stack = Stack(ComposeGroup("fixture", (), tmp_path / ".env"))
    image = "fixture-api"
    volume = "fixture_app-data"
    setting = "LING_RUN_MIGRATIONS"
    original = {"api": {
        "Image": image,
        "Mounts": [{"Destination": "/data", "Name": volume}],
        "Config": {"Env": [] if old_setting is None else [f"{setting}={old_setting}"]},
    }}
    model = {
        "services": {"api": {"image": image, "environment": {setting: compose_setting}}},
        "volumes": {"app-data": {"name": volume}},
    }
    monkeypatch.setattr(restore_full, "local_image_id", lambda ref: ref)
    monkeypatch.setattr(Stack, "config", lambda self: model)

    if matches:
        verify_rollback_target(stack, original)
    else:
        with pytest.raises(BackupError, match="运行状态与当前 Compose 配置不同"):
            verify_rollback_target(stack, original)


def test_recovery_refuses_to_open_an_old_schema_without_gist_decisions(monkeypatch, tmp_path):
    marker = {"event_id": "gist_example", "action": "remove"}

    class Source:
        def run(self, *args):
            query = args[-1]
            if "to_regclass" in query:
                assert "memory_gist_decisions" in query
                return "f|f|f|f|t|f"
            assert "FROM memory_gist_decisions" in query
            return json.dumps([marker])

    state = restore_full.collect_memory_privacy(Source())
    assert state["decisions"] == [marker]
    calls = []

    def docker(*args):
        calls.append(args)
        return "f"

    monkeypatch.setattr(restore_full, "docker", docker)
    with pytest.raises(BackupError, match="恢复已停止"):
        restore_full.replay_memory_privacy("stage", tmp_path, "image", {}, state)
    assert len(calls) == 1 and "memory_gist_decisions" in calls[0][-1]


def test_old_backup_cannot_replay_visibility_over_a_superseded_gist(monkeypatch, tmp_path):
    checks = []

    def docker(*args):
        checks.append(args[-1])
        return "f" if "superseded_through" in args[-1] else "t"

    monkeypatch.setattr(restore_full, "docker", docker)
    state = {"decisions": [{"event_id": "example", "action": "mute", "through": 4, "superseded_through": 1}]}
    with pytest.raises(BackupError, match="恢复已停止"):
        restore_full.replay_memory_privacy("stage", tmp_path, "image", {}, state)
    assert len(checks) == 1 and "memory_gist_decisions" in checks[0] and "superseded_through" in checks[0]
