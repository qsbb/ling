"""Managed image and source upgrades use the same installed program and durable journal."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from deploy.backup import portable
from deploy.backup.restore_full import Stack
from deploy.cli.ling import ComposeGroup
from deploy.maintenance import images, legacy, operations, program, releases, source
from deploy.maintenance.installation import read_runtime, save_runtime
from deploy.maintenance.journal import Journal
from deploy.update import executor, git_chain
from deploy.update.git_source import MANIFEST
from deploy.updater import updater

from ling.backup_restore import BackupError
from ling.updates import protocol

OLD = "a" * 40
NEW = "b" * 40


@pytest.fixture
def site(tmp_path):
    env = tmp_path / ".env"
    env.write_text("LING_PORT=17260\n")
    base = tmp_path / "compose.json"
    base.write_text("{}")
    requests, status = tmp_path / "requests", tmp_path / "status"
    requests.mkdir()
    requests.chmod(0o2770)
    status.mkdir()
    record = dict(
        layout="combined",
        generation="generation",
        maintainer="original",
        source="source",
        version="1.0.1",
        commit=OLD,
        requests=str(requests),
        status=str(status),
        update_enabled=True,
    )
    save_runtime(env, "site", (base,), **record)
    return Stack(ComposeGroup("site", (base,), env)), read_runtime(env, "site")


def test_source_operator_pins_stable_release_and_finds_queued_web_task(site, monkeypatch):
    stack, record = site
    status = Path(record["status"])
    requests = Path(record["requests"])
    legacy.prepare_channel_lock(record)
    assert stat.S_IMODE((requests / protocol.LOCK_FILE).stat().st_mode) == 0o660
    protocol.atomic_write_json(
        status / protocol.HEARTBEAT_FILE,
        protocol.heartbeat_payload(
            last_seen_at=protocol.iso_now(),
            deployed_commit=OLD,
            current_version="1.0.1",
            status="ok",
            pending_state="absent",
        ),
    )
    release = executor.ReleaseInfo(123, "v1.0.2", NEW, "1.0.2")
    monkeypatch.setattr(executor, "_github_json", lambda url: {"tag_name": release.tag})
    monkeypatch.setattr(
        executor, "lookup_release", lambda tag: release if tag == release.tag else None
    )
    plan = source.upgrade(stack, record, None)
    assert plan["target"] == NEW and plan["state"] == "ready"
    confirm = plan["confirm"]
    release = executor.ReleaseInfo(124, "v1.0.2", "c" * 40, "1.0.2")
    with pytest.raises(BackupError, match="变化"):
        source.upgrade(stack, record, confirm)
    assert not (requests / protocol.PENDING_FILE).exists()
    release = executor.ReleaseInfo(123, "v1.0.2", NEW, "1.0.2")
    job = source.upgrade(stack, record, confirm)
    pending = protocol.read_pending_file(requests / protocol.PENDING_FILE).request
    assert job == {"id": pending.request_id, "state": "queued", "target": NEW}
    assert pending.target_commit == NEW and pending.current_commit == OLD
    monkeypatch.setattr(executor, "lookup_release", lambda tag: pytest.fail("duplicate discovery"))
    assert source.upgrade(stack, record, confirm) == job


def test_tracking_branch_fast_forwards_do_not_change_confirmed_target(site, tmp_path):
    _, record = site
    upstream = tmp_path / "remote"
    checkout = tmp_path / "source"
    source.git(tmp_path, "init", "-q", "-b", "main", str(upstream))
    source.git(upstream, "config", "user.email", "example@example.invalid")
    source.git(upstream, "config", "user.name", "Example")

    def push(version):
        (upstream / "pyproject.toml").write_text(f'[project]\nversion="{version}"\n')
        source.git(upstream, "add", "pyproject.toml")
        source.git(upstream, "commit", "--no-gpg-sign", "-qm", "test")
        return source.git(upstream, "rev-parse", "HEAD")

    record["commit"] = push("1.0.0")
    source.git(tmp_path, "clone", "-q", str(upstream), str(checkout))
    assert source.plan(checkout, record)["state"] == "current"
    first = push("1.0.1")
    token = source.plan(checkout, record)["confirm"]
    push("1.0.2")
    chosen = source.plan(checkout, record, token)
    assert chosen["target"] == first and chosen["newer_available"]
    Path(record["env"]).write_text("LING_PORT=17261\n")
    with pytest.raises(BackupError, match="变化"):
        source.plan(checkout, record, token)
    (checkout / "new.txt").write_text("keep")
    with pytest.raises(BackupError, match="本地改动"):
        source.clean(checkout, record["commit"])


def test_source_build_cannot_overwrite_a_newer_web_release(site, tmp_path, monkeypatch):
    stack, record = site
    root = tmp_path / "repo"
    (root / "deploy").mkdir(parents=True)
    (root / "deploy/install.sh").touch()
    record.update(original_files=[str(root / "deploy/compose.yaml")], release_tag="v1.0.1")
    monkeypatch.setattr(source, "git", lambda *args: NEW)
    with pytest.raises(BackupError, match="同步源码"):
        source.upgrade(stack, record, None, checkout=root)


@pytest.mark.parametrize(
    "start,n",
    [("0173_intention_window", 26), ("0175_voice_calls", 24), ("0185_video_review", 15),
     ("0186_merge_voice_video", 13), ("0187_topic_scope", 12), ("0195_onebot_connections", 4),
     ("0196_group_transfer", 3), ("0197_motive_proofs", 2), ("0198_retire_energy", 1)],
)
def test_image_migrations_use_installed_graph_and_branch_steps(tmp_path, start, n):
    data = json.loads(git_chain.PROFILE.read_bytes())
    target = dict(steps=data["paths"][start], migration=data["head"])
    versions = portable.ROOT / "migrations/versions"
    chain, profile = program.migration_plan(start, target, tmp_path, versions)
    assert len(chain) == n and chain[0]["previous"] == start
    assert [step["revision"] for step in chain] == target["steps"]
    assert chain[-1]["revision"] == "0199_device_attention"
    assert profile["shape"] == data["shape"]
    with pytest.raises(BackupError):
        program.migration_plan(start, {**target, "steps": target["steps"][1:]}, tmp_path, versions)


@pytest.mark.parametrize(
    "head", ["0186_merge_voice_video", "0187_topic_scope", "0196_group_transfer",
             "0197_motive_proofs", "0198_retire_energy"]
)
def test_previous_release_keeps_its_reviewed_source_and_image_upgrades(tmp_path, head):
    from shutil import copyfile

    current, *earlier = git_chain.reviewed_profiles()
    previous = next(p for p in earlier if p["head"] == head)
    later = set(current["paths"][head])
    start = "0185_video_review"
    versions = tmp_path / "versions"
    versions.mkdir()
    for path in (portable.ROOT / "migrations/versions").glob("*.py"):
        if path.stem not in later:
            copyfile(path, versions / path.name)
    target = dict(steps=previous["paths"][start], migration=previous["head"])
    chain, profile = program.migration_plan(start, target, tmp_path, versions)
    assert profile and profile["head"] == previous["head"]
    source = SimpleNamespace(git=lambda *_args: f"040000 tree {previous['versions']}\tmigrations/versions")
    assert git_chain.reviewed_graph(source, NEW, start) == (chain, profile)
    assert git_chain.reviewed_graph(source, NEW, previous["head"]) is None
    source.git = lambda *_args: "040000 tree " + "0" * 40 + "\tmigrations/versions"
    assert git_chain.reviewed_graph(source, NEW, start) is None


def test_unmodified_revision_skips_backup_and_rejects_unknown_history(tmp_path):
    before, after = tmp_path / "old", tmp_path / "next"
    before.mkdir()
    after.mkdir()
    target = dict(steps=[], migration="0187_demo")
    for path in (before, after):
        (path / "0187_demo.py").write_text("# original")
    assert program.migration_plan("0187_demo", target, before, after) == ([], None)
    (after / "0187_demo.py").write_text("# rewritten")
    with pytest.raises(BackupError, match="同名修订"):
        program.migration_plan("0187_demo", target, before, after)


def test_backup_contains_an_offline_maintenance_tool_without_live_files(tmp_path):
    bundle = tmp_path / "recovery.tar"
    root = tmp_path / "isolated"
    portable.recovery_tools(bundle)
    with tarfile.open(bundle) as archive:
        assert "ling" in archive.getnames()
        assert not any(".env" in name or ".ling-" in name for name in archive.getnames())
    portable.unpack_folder(bundle, root)
    result = subprocess.run(
        [
            sys.executable,
            "-ISB",
            "-c",
            "import sys;sys.path[:0]=['.', 'src'];from deploy.maintenance.service import check;check()",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "LING_MAINTAINER_READY" in result.stdout
    assert (
        subprocess.run(
            [str(root / "ling"), "restore", "--help"], cwd=root, capture_output=True
        ).returncode
        == 0
    )


def test_image_configuration_only_changes_the_digest_and_keeps_custom_values():
    data = (
        b"PORT=8442\nexport LING_APP_IMAGE=old\n# comment\nCUSTOM='value'\nLING_APP_IMAGE=older\n"
    )
    assert (
        program.image_env(data, "new")
        == b"PORT=8442\n# comment\nCUSTOM='value'\nLING_APP_IMAGE=new\n"
    )


def test_web_hash_and_real_assets_must_match(tmp_path):
    data = b"<html>demo</html>"
    manifest = {"dist_files": {"index.html": hashlib.sha256(data).hexdigest()}}
    (tmp_path / MANIFEST).write_text(json.dumps(manifest))
    html = tmp_path / "index.html"
    html.write_bytes(data)
    program.check_web(tmp_path)
    html.write_bytes(b"stale")
    with pytest.raises(BackupError, match="摘要"):
        program.check_web(tmp_path)
    (tmp_path / "extra.js").touch()
    with pytest.raises(BackupError, match="文件"):
        program.check_web(tmp_path)


@pytest.mark.parametrize("platform", ["source", "image"])
@pytest.mark.parametrize("final,state", [("succeeded", "succeeded"), ("returned", "failed")])
def test_durable_upgrade_result_precedes_stale_channel_and_survives_restart(
    site, monkeypatch, platform, final, state
):
    stack, record = site
    env = stack.group.env_file
    status = Path(record["status"])
    job = (
        protocol.build_request(
            target_tag="v1.1.0", target_commit=NEW, current_version="1.0.1", current_commit=OLD
        )
        .to_job()
        .with_progress(state="running", stage="deploy")
    )
    task = job.request_id if platform == "source" else "d" * 32
    if platform == "source":
        protocol.atomic_write_json(status / protocol.CURRENT_FILE, job.to_dict())
    else:
        record["source"] = "image"
        protocol.atomic_write_json(env.parent / ".ling-runtime.json", record)
        protocol.atomic_write_json(
            status / "status.json",
            {
                "task": dict(
                    request_id=task, stage="switch", state="running", updated_at=job.updated_at
                )
            },
        )
    monkeypatch.setattr(operations, "docker", lambda *args, **kw: "")
    folder = env.parent / ".ling-packages" / task
    folder.mkdir(parents=True)
    journal = Journal(env)
    journal.begin("site", "upgrade", task, directory=str(folder))
    journal.save("checking")
    with stack.locked():
        assert not any("ling resume" in item for item in operations.observe(stack)["issues"])
    assert any("ling resume " + task in item for item in operations.observe(stack)["issues"])
    journal.finish(final)
    info = operations.observe(stack)
    assert not info["active"] and info["update"]["state"] == state
    journal.begin("site", "restart", "another")
    journal.finish()
    info = operations.observe(stack)
    assert info["last"]["id"] == "another"
    assert not info["active"] and info["update"]["state"] == state
    assert not journal.upgrade_result("other", task)
    assert not journal.upgrade_result("site", "../bad")
    if platform == "source":
        owner = releases.SourceReleases(stack, record)
        owner.reconcile()
        assert owner.read_current().state == state
    else:
        proxy = SimpleNamespace(
            cfg=SimpleNamespace(env_file=env, project="site"),
            task={"request_id": task, "maintenance": {}},
            success=lambda: "succeeded",
            finalize_updater_failure=lambda exc: "failed",
        )
        assert images.ImageUpdater.reconcile(proxy) == state


def test_archive_permissions_are_shared_only_for_shared_request_directories(site):
    _, record = site
    cfg = images.config(record)
    updater.ensure_layout(cfg)
    archive = cfg.requests_dir / "archive"
    assert stat.S_IMODE(archive.stat().st_mode) == 0o2750
    other = cfg.state_dir / "operator"
    updater.ensure_layout(images.replace(cfg, requests_dir=other))
    assert not ((other / "archive").stat().st_mode & 0o077)


def test_previous_owner_is_identified_by_project_and_both_channel_mounts(site, monkeypatch):
    _, record = site
    commands = []

    def docker(*args):
        commands.append(args)
        return "match\nother"

    monkeypatch.setattr(legacy, "docker", docker)
    mounts = [
        {"Destination": "/srv/ling/.env", "Source": record["env"]},
        {"Destination": "/run/ling-updater/requests", "Source": record["requests"]},
        {"Destination": "/var/lib/ling-updater", "Source": record["status"]},
    ]
    monkeypatch.setattr(
        legacy,
        "inspect_container",
        lambda cid: dict(Mounts=mounts if cid == "match" else [], Id=cid, State={"Running": True}),
    )
    assert legacy.image_owner(record) == {"id": "match", "running": True}
    assert "label=com.docker.compose.project=site-updater" in commands[0]
    mounts.pop()
    with pytest.raises(BackupError, match="归属"):
        legacy.image_owner(record)


@pytest.mark.parametrize("web_enabled", [True, False])
def test_image_operator_uses_only_the_authorized_queue(site, web_enabled, monkeypatch):
    from deploy.maintenance import service

    stack, record = site
    record.update(source="image", update_enabled=web_enabled)
    requested = Path(record["requests"])
    legacy.prepare_channel_lock(record)
    cfg = images.config(record)
    old = "ghcr.io/qsbb/ling-api@sha256:" + "1" * 64
    new = "ghcr.io/qsbb/ling-api@sha256:" + "2" * 64
    monkeypatch.setattr(images, "active_reference", lambda stack, record: old)
    monkeypatch.setattr(service, "healthy", lambda *args: True)
    token = images.confirmation(record, old, new)
    result = images.upgrade(stack, record, token)
    active = requested if web_enabled else cfg.state_dir / "operator"
    path = active / ("request-" + result["id"] + ".json")
    assert updater.load_request(path)["target_digest"] == new
    assert images.upgrade(stack, record, token)["id"] == result["id"]
    path.rename(active / ("claimed-" + result["id"] + ".json"))
    assert images.upgrade(stack, record, token)["id"] == result["id"]
    assert not list(active.glob("request-*.json"))
    if not web_enabled:
        assert list(requested.iterdir()) == []
    else:
        assert stat.S_IMODE((requested / ".lock").stat().st_mode) == 0o660
    with pytest.raises(BackupError, match="变化"):
        images.upgrade(stack, {**record, "generation": "changed"}, token)


def test_unopened_program_can_return_even_if_new_web_was_lost(site, tmp_path):
    stack, old = site
    env = stack.group.env_file
    folder = tmp_path / "package"
    (folder / "web").mkdir(parents=True)
    (folder / "web" / MANIFEST).write_text("{}")
    new = {**old, "commit": NEW}
    for name, data in (("before", old), ("target", new)):
        (folder / (name + ".json")).write_text(json.dumps(data))
        (folder / (name + ".env")).write_bytes(env.read_bytes())
    job = dict(
        before_env=program.digest_file(env),
        target_env=program.digest_file(env),
        original_inputs=program.original_inputs(folder, old),
        inputs=program.fingerprints(folder, old, new),
        directory=str(folder),
        opened=False,
    )
    (folder / "web" / MANIFEST).unlink()
    assert program.verify_stage(stack, job, folder, returning=True) == (old, new)
    with pytest.raises(BackupError, match="已经|可能"):
        program.return_program(stack, SimpleNamespace(record={**job, "opened": True}))
    (folder / "before.env").write_text("changed")
    with pytest.raises(BackupError, match="变化"):
        program.verify_stage(stack, job, folder, returning=True)


@pytest.mark.parametrize(
    "opened,db,expected",
    [(True, "old", "activate"), (False, "new", "activate"), (False, "old", "return")],
)
def test_resume_never_reruns_migration_or_reverts_after_open(
    site, monkeypatch, opened, db, expected
):
    stack, record = site
    task = "b" * 32
    journal = Journal(stack.group.env_file)
    journal.begin("site", "upgrade", task, directory="stage")
    journal.save("checking", opened=opened)
    monkeypatch.setattr(program, "verify_stage", lambda *args, **kw: ({"guard": "old"}, {}))
    monkeypatch.setattr(program, "observed_guard", lambda *args: db)
    monkeypatch.setattr(program, "activate", lambda *args: "activate")
    monkeypatch.setattr(program, "return_program", lambda *args: "return")
    assert program.resume(stack, task) == expected


def test_legacy_scripts_load_all_registered_files_and_share_installation_lock(site):
    stack, record = site
    env = stack.group.env_file
    script = portable.ROOT / "deploy/backup/managed.sh"
    for suffix in ("maint", "over ride"):
        file = env.parent / suffix
        file.write_text("{}")
        record["files"].append(str(file))
    protocol.atomic_write_json(env.parent / ".ling-runtime.json", record)

    def probe():
        return subprocess.run(
            [
                "bash",
                "-euc",
                'COMPOSE_PROJECT=site; COMPOSE_ENV_FILE_USED="$1"; . "$2"; printf "%s\\n" "$BACKUP_APP_SERVICE" "${COMPOSE_ARGS[@]}"',
                "bash",
                str(env),
                str(script),
            ],
            capture_output=True,
            text=True,
        )

    with stack.locked():
        locked = probe()
        assert locked.returncode != 0 and "维护任务" in locked.stderr
    proc = probe()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [
        "app",
        "-p",
        "site",
        *[value for path in record["files"] for value in ("-f", path)],
        "--env-file",
        str(env),
    ]
    from deploy.cli import ling as installer

    args = installer.build_parser().parse_args(["status", "--dir", str(env.parent)])
    options, state = installer.load_status_options(args)
    assert options.project == "site" and options.managed
    assert list(map(str, options.compose_files)) == record["files"]


def test_busy_cli_prints_source_job_and_wont_start_a_second_upgrade(site, capsys):
    from deploy.maintenance import cli

    stack, record = site
    env = stack.group.env_file
    job = (
        protocol.build_request(
            target_tag="v1.1.0", target_commit=NEW, current_version="1.0.1", current_commit=OLD
        )
        .to_job()
        .with_progress(state="running", stage="build")
    )
    protocol.atomic_write_json(Path(record["status"]) / protocol.CURRENT_FILE, job.to_dict())
    with stack.locked():
        assert cli.main(["--dir", str(env.parent), "restart", "worker"]) != 0
        result = capsys.readouterr()
        assert job.request_id in result.err and "build" in result.err
        journal = Journal(env)
        journal.begin("site", "upgrade", job.request_id, target=NEW)
        journal.save("migrating")
        assert cli.main(["--dir", str(env.parent), "upgrade", "--confirm", "old"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert (
            result["state"] == "existing"
            and result["id"] == job.request_id
            and result["phase"] == "migrating"
        )
