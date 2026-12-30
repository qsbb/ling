"""Real Git repositories and request queues. Compose and backup side effects are doubles."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
from deploy.update import git_backup, git_checks, git_plan, git_schema, git_transition
from deploy.update.git_executor import Executor
from deploy.update.git_progress import progress
from deploy.update.git_source import Refused

from ling.updates import git_channel as channel
from ling.updates import git_repository, protocol
from tests.test_git_executor import Installation


class PowerLoss(BaseException):
    pass


@pytest.fixture
def site(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    runtime = inst.runtime
    runtime.boot = inst.root / "startup"
    runtime.config = {}
    runtime.progress_address = lambda: None
    count = []
    db = SimpleNamespace(revision=git_schema.BEFORE, fail="", events=count)
    inst.db = db

    def event(name):
        count.append(name)
        if db.fail == name:
            raise RuntimeError(name)
        if db.fail == "cut:" + name:
            raise PowerLoss

    class Point:
        def __init__(self, runtime, old):
            if db.fail == "no_space":
                raise Refused("backup_dir")

        def save(self, task):
            event("backup")

        def drill(self, task):
            event("drill")

        def migrate(self, target, cluster):
            assert db.revision == git_schema.BEFORE and cluster == "cluster"
            event("migrate")
            db.revision = git_schema.AFTER
            event("committed")

    def facts(runtime, cluster=None):
        if db.revision == "unknown":
            raise Refused("database")
        return "cluster", db.revision

    def startup(rev, task):
        permit = protocol.read_json_file(runtime.boot / "permit.json")
        assert permit == {
            "mode": "check",
            "commit": rev,
            "task": task,
            "cluster": "cluster",
            "schema": db.revision,
        }
        event("guarded")

    def ready(rev):
        if runtime.guarded:
            permit = protocol.read_json_file(runtime.boot / "permit.json")
            assert permit["mode"] == "open" and permit["commit"] == rev
            if rev == inst.target:
                event("open")
        runtime.verify(rev)

    check = runtime.preflight
    runtime.preflight = lambda rev, **kw: check(rev)
    runtime.stop_writers = lambda: event("stop")
    runtime.wait_checked = startup
    runtime.wait_ready = ready
    monkeypatch.setattr(git_backup, "database", facts)
    monkeypatch.setattr(git_backup, "RecoveryPoint", Point)
    monkeypatch.setattr(git_transition, "BASE", inst.base)
    monkeypatch.setattr(git_plan, "BASE", inst.base)
    monkeypatch.setattr(git_plan, "ROOT", inst.repo)
    monkeypatch.setattr(git_plan, "PATCH", ("src/app.py",))
    inst.commit("src/app.py", "bridge protocol")
    inst.commit("src/business.py", "new scheduling")
    inst.commit("deploy/update/git_executor.py", "host tool")
    inst.target = inst.commit(git_schema.STEP, "approved")
    monkeypatch.setattr(
        git_plan,
        "TREES",
        tuple(inst.git("rev-parse", sha + ":migrations") for sha in (inst.base, inst.target)),
    )
    return inst


def attach(site):
    site.worker.bridge(site.target)
    site.bridge = site.runtime.live
    assert site.bridge not in (site.base, site.target)
    assert site.source.git("rev-parse", site.bridge + "^") == site.base
    assert site.source.git("diff", "--name-only", site.base, site.bridge) == "src/app.py"
    assert site.db.events == ["stop", "guarded"]
    site.db.events.clear()
    restart(site)
    return site


def restart(site):
    site.worker = Executor(site.config, site.source, site.runtime)
    site.worker.start()


def request(site):
    view = site.step("check", "upgrade_ready")
    assert view["can_upgrade"] and not view["can_apply"] and view["bridge"]
    assert not view["can_catalog"] and not view["can_configure"] and not view["can_rollback"]
    assert not site.db.events
    old = site.body("apply")
    assert not channel.matches(old, site.worker.view)
    channel.submit(site.requests, {**old, "action": "upgrade"})


def test_bridge_upgrade_and_safe_history(site):
    assert site.step("check", "blocked")["message"] == channel.REASONS["host_tool"]
    request(attach(site))
    assert site.worker.once()
    assert site.db.events == ["stop", "backup", "drill", "migrate", "committed", "guarded", "open"]
    view = site.view()
    assert view["state"] == "succeeded" and view["current"] == site.target
    assert view["schema"] == git_schema.AFTER and not view["bridge"] and not view["can_rollback"]
    assert view["history"][0]["rollback_blocked"]
    restart(site)
    assert not channel.matches(site.body("rollback"), site.worker.view)
    next_build = site.commit("src/business.py", "next build")
    site.step("check", "available")
    assert site.step("apply", "succeeded")["current"] == next_build
    assert not channel.matches({**site.body("rollback"), "target": site.bridge}, site.worker.view)
    assert site.step("rollback", "rolled_back")["current"] == site.target
    assert site.db.events.count("migrate") == 1


@pytest.mark.parametrize("name", ["stop", "backup", "drill", "migrate", "guarded"])
def test_failed_upgrade_keeps_data_and_can_retry(site, name):
    request(attach(site))
    site.db.fail = name
    assert site.worker.once()
    failed = site.view()
    assert failed["state"] == "failed" and site.runtime.live == site.bridge
    if name == "guarded":
        assert site.db.revision == git_schema.AFTER
        assert failed["message"] == channel.REASONS["schema_recovered"]
    else:
        assert site.db.revision == git_schema.BEFORE
        if name != "migrate":
            assert "migrate" not in site.db.events
    site.db.events.clear()
    site.db.fail = ""
    restart(site)
    request(site)
    assert site.worker.once()
    assert site.view()["current"] == site.target
    assert ("migrate" in site.db.events) is (name != "guarded")


@pytest.mark.parametrize("name", ["stop", "drill", "migrate", "committed", "guarded", "open"])
def test_restart_reconciles_commit_and_open_boundary(site, name):
    request(attach(site))
    site.db.fail = "cut:" + name
    with pytest.raises(PowerLoss):
        site.worker.once()
    assert site.worker.transition.path.exists()
    site.db.fail = ""
    calls = list(site.db.events)
    restart(site)
    assert not site.worker.transition.path.exists() and not site.worker.once()
    assert site.db.events.count("migrate") == calls.count("migrate")
    assert site.runtime.live == (site.target if name == "open" else site.bridge)
    assert (site.db.revision == git_schema.AFTER) is (name in {"open", "committed", "guarded"})
    assert site.view()["state"] == ("succeeded" if name == "open" else "failed")


@pytest.mark.parametrize("bad", ["open", "unknown", "missing-permit"])
def test_uncertain_state_does_not_reopen_old_business_or_replay(site, bad):
    request(attach(site))
    site.db.fail = "cut:open"
    with pytest.raises(PowerLoss):
        site.worker.once()
    if bad == "unknown":
        site.db.revision = "unknown"
    if bad == "missing-permit":
        site.worker.transition.permit.unlink()
    site.db.fail = "open"
    before = list(site.runtime.switches)
    restart(site)
    assert site.view()["state"] == "maintenance"
    assert site.worker.transition.path.exists() and site.runtime.switches == before
    assert not site.worker.once()
    assert protocol.read_json_file(site.worker.transition.permit)["mode"] == "closed"
    assert site.db.events[-1] == "stop"
    restart(site)
    assert site.view()["state"] == "maintenance" and site.runtime.switches == before
    with pytest.raises(Refused):
        site.worker.maintain(site.base, resume=True)
    site.db.revision = git_schema.AFTER
    site.db.fail = ""
    site.worker.maintain(site.target, resume=True)
    assert site.view()["current"] == site.target and site.db.events.count("migrate") == 1
    assert not site.worker.transition.path.exists()


def test_failed_health_after_open_closes_both_services_without_rollback(site):
    request(attach(site))
    site.db.fail = "open"
    site.worker.once()
    assert site.view()["state"] == "maintenance"
    assert site.db.events[-2:] == ["open", "stop"]
    assert protocol.read_json_file(site.worker.transition.permit)["mode"] == "closed"
    assert site.runtime.switches[-1] == site.target


def test_power_loss_during_resume_never_forgets_earlier_writes(site, monkeypatch):
    request(attach(site))
    site.db.fail = "open"
    site.worker.once()
    site.db.fail = ""
    transition = site.worker.transition
    grant = transition._grant

    def lose_power(commit, revision, mode):
        if mode == "open":
            raise PowerLoss
        grant(commit, revision, mode)

    monkeypatch.setattr(transition, "_grant", lose_power)
    with pytest.raises(PowerLoss):
        site.worker.maintain(site.target, resume=True)
    assert protocol.read_json_file(transition.permit)["mode"] == "check"
    switches = list(site.runtime.switches)
    restart(site)
    assert site.view()["state"] == "maintenance" and site.runtime.switches == switches
    assert protocol.read_json_file(transition.permit)["mode"] == "closed"
    site.worker.maintain(site.target, resume=True)
    assert site.view()["current"] == site.target and site.db.events.count("migrate") == 1


@pytest.mark.parametrize("resume", [False, True])
def test_cleanup_failure_after_recording_success_can_finish_on_restart(site, monkeypatch, resume):
    request(attach(site))
    if resume:
        site.db.fail = "open"
        site.worker.once()
        site.db.fail = ""
    transition = site.worker.transition
    remove = protocol.remove_file
    with monkeypatch.context() as patch:
        patch.setattr(
            protocol, "remove_file", lambda path: path != transition.path and remove(path)
        )
        if resume:
            with pytest.raises(Refused, match="maintenance"):
                site.worker.maintain(site.target, resume=True)
        else:
            site.worker.once()
    assert protocol.read_json_file(site.worker.record)["current"] == site.target
    assert protocol.read_json_file(transition.permit)["mode"] == "open"
    assert protocol.read_json_file(transition.path)["phase"] == "verifying"
    switches = list(site.runtime.switches)
    restart(site)
    assert site.view()["state"] == "succeeded" and site.runtime.switches == switches
    assert not transition.path.exists() and site.db.events.count("migrate") == 1


def test_bridge_refuses_unreviewed_target_and_missing_backup(site):
    attach(site)
    site.db.fail = "no_space"
    assert site.step("check", "failed")["message"] == channel.REASONS["backup_dir"]
    site.db.fail = ""
    moved = site.commit("src/unreviewed.py", "unexpected")
    assert site.step("check", "blocked")["message"] == channel.REASONS["bridge_target"]
    assert not site.db.events
    with pytest.raises(Refused):
        site.worker.maintain(site.target, resume=False)
    site.worker.maintain(moved, resume=False)
    assert site.view()["state"] == "idle" and not site.view()["can_upgrade"]
    assert not site.db.events
    assert site.step("check", "upgrade_ready")["target"] == moved
    changed_protocol = site.commit("src/app.py", "different protocol")
    with pytest.raises(Refused, match="bridge_target"):
        site.worker.maintain(changed_protocol, resume=False)


@pytest.mark.parametrize(
    "name",
    [
        "migrations/001.py",
        git_schema.STEP,
        "deploy/compose.yaml",
        "contracts/new.json",
        "pyproject.toml",
    ],
)
def test_unapproved_change_cannot_be_part_of_bridge(site, name):
    target = site.commit(name, "changed")
    with pytest.raises(Refused):
        site.worker.bridge(target)
    assert site.runtime.live == site.base and not site.db.events


def test_held_task_can_only_reuse_its_original_progress_endpoint(site):
    request(attach(site))
    site.runtime.config.update(maintenance_bind="127.0.0.1", port=6520)
    site.runtime.check_stopped = lambda **kwargs: None
    # Simulate a job that has already committed, then loses the target at startup.
    site.db.fail = "guarded"
    site.worker.once()
    assert site.db.revision == git_schema.AFTER
    site.db.fail = "open"
    site.runtime.progress_address = lambda: ("127.0.0.1", 6520)
    request_after_recovery = site.step("check", "upgrade_ready")
    assert request_after_recovery["schema"] == git_schema.AFTER
    channel.submit(site.requests, {**site.body("apply"), "action": "upgrade"})
    site.worker.once()
    restart(site)
    assert site.worker.transition.held_address() == ("127.0.0.1", 6520)
    site.runtime.config["maintenance_bind"] = "0.0.0.0"
    assert site.worker.transition.held_address() is None


@pytest.mark.parametrize("phase", ["drilling", "maintenance"])
def test_status_during_maintenance_does_not_expose_the_private_record(phase):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        bind = probe.getsockname()
    task = protocol.new_request_id()
    with progress(bind, task, lambda: phase):
        url = f"http://127.0.0.1:{bind[1]}/v1/version/git-update-progress"
        client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for path, key in ((url, "other"), (url + "?anything", task)):
            with pytest.raises(urllib.error.HTTPError) as caught:
                client.open(urllib.request.Request(path, headers={"X-Ling-Task": key}), timeout=3)
                assert caught.value.code == 503 and phase.encode() not in caught.value.read()
        with client.open(
            urllib.request.Request(url, headers={"X-Ling-Task": task}), timeout=3
        ) as r:
            assert json.load(r) == {"stage": phase}


def chain_site(site, monkeypatch):
    request(attach(site))
    assert site.worker.once() and site.view()["current"] == site.target
    site.db.events.clear()
    step = """from alembic import op
import sqlalchemy as sa
revision='0173_note'
down_revision='0172_daily_planning'
def upgrade():
    op.add_column('day_plans',sa.Column('note',sa.Text(),nullable=True))
"""
    rev = site.commit("migrations/versions/0173_note.py", step)

    site.config["validated_updates"] = {rev: site.source.remote}

    class Rehearsal:
        expected = "expected-shape"

        def __init__(self, runtime, old):
            assert runtime.chain[0]["revision"] == "0173_note" and old == site.target

        def save(self, task):
            site.db.events.append("save")

        def drill(self, task):
            site.db.events.append("drill")

        def migrate(self, target, cluster):
            assert target == rev and site.db.events[-2:] == ["save", "drill"]
            site.db.events.append("once")
            site.db.revision = "0173_note"
            if site.db.fail == "commit":
                raise PowerLoss

    def check(rev, task):
        grant = protocol.read_json_file(site.runtime.boot / "permit.json")
        assert grant["shape"] == "expected-shape" and grant["mode"] == "check"
        if site.db.fail == "checked":
            raise RuntimeError()

    monkeypatch.setattr(git_backup, "RecoveryPoint", Rehearsal)
    site.runtime.wait_checked = check
    return rev


@pytest.mark.parametrize("last", ["regression_failed", "failed"])
def test_regression_warning_keeps_backup_and_final_upgrade_check(site, monkeypatch, last):
    target = chain_site(site, monkeypatch)
    site.config.pop("validated_updates")
    monkeypatch.setattr(git_repository, "DEFAULT", site.source.remote)
    results = iter(["regression_pending", "regression_failed", "regression_failed", last])

    def check(sha, web):
        assert sha == target
        return next(results)

    monkeypatch.setattr(git_checks, "github", check)
    first = site.step("check", "upgrade_ready")
    assert first["checks"] == "regression_pending" and first["can_upgrade"]
    second = site.step("check", "upgrade_ready")
    assert second["checks"] == "regression_failed" and second["can_upgrade"]
    assert second["plan_id"] == first["plan_id"] and not second["blockers"]
    assert not site.db.events
    channel.submit(site.requests, {**site.body("apply"), "action": "upgrade"})
    assert site.worker.once()
    view = site.view()
    assert view["checks"] == last
    if last == "failed":
        assert view["state"] == "failed" and view["current"] != target
        assert not site.db.events
    else:
        assert view["state"] == "succeeded" and view["current"] == target
        assert site.db.events == ["stop", "save", "drill", "once"]


def test_operator_can_repair_bad_program_without_repeating_upgrade(site, monkeypatch):
    failed = chain_site(site, monkeypatch)
    site.step("check", "upgrade_ready")
    site.db.fail = "checked"
    channel.submit(site.requests, {**site.body("apply"), "action": "upgrade"})
    assert site.worker.once() and site.view()["state"] == "maintenance"
    held = protocol.read_json_file(site.worker.transition.path)
    assert held["target"] == failed and held["phase"] == "held"
    site.runtime.check_stopped = lambda **kw: None
    wrong = site.commit("migrations/versions/0174_other.py", "unsupported")
    with pytest.raises(Refused):
        site.worker.maintain(wrong, resume=False)
    assert protocol.read_json_file(site.worker.transition.path) == held
    site.git("checkout", "-B", "main", failed)
    fix = site.commit("src/app.py", "correct startup")
    site.worker.find_repair()
    assert protocol.read_json_file(site.worker.transition.path) == held
    with monkeypatch.context() as m:
        m.setattr(site.runtime, "deployment_id", lambda **kwargs: "other-volume")
        with pytest.raises(Refused, match="maintenance"):
            site.worker.maintain(fix, resume=False)
    site.commit("README.md", "branch advanced")
    site.db.fail = ""
    site.worker.maintain(fix, resume=False)
    assert site.view()["current"] == fix and not site.view()["can_rollback"]
    assert site.db.revision == "0173_note" and site.db.events.count("once") == 1
    receipt = protocol.read_json_file(site.root / ("repair-" + held["task"] + ".json"))
    assert receipt["target"] == fix and receipt["replaced"][0]["target"] == failed
    assert receipt["steps"] == ["0173_note"]


@pytest.mark.parametrize("failure", ["", "commit", "checked"])
def test_new_chain_never_reopens_the_old_writer_or_repeats_ddl(site, monkeypatch, failure):
    rev = chain_site(site, monkeypatch)
    view = site.step("check", "upgrade_ready")
    assert view["can_upgrade"] and not view["can_apply"] and view["migration"] == "0173_note"
    assert not channel.matches(site.body("apply"), view)
    site.db.fail = failure
    channel.submit(site.requests, {**site.body("apply"), "action": "upgrade"})
    if failure == "commit":
        with pytest.raises(PowerLoss):
            site.worker.once()
        restart(site)
    else:
        assert site.worker.once()
    if failure:
        assert site.view()["state"] == "maintenance"
        assert protocol.read_json_file(site.runtime.boot / "permit.json")["mode"] == "closed"
        with pytest.raises(Refused):
            site.worker.maintain(site.target, resume=True)
        site.db.fail = ""
        site.worker.maintain(rev, resume=True)
    assert site.view()["current"] == rev and site.db.events.count("once") == 1
    restart(site)
    assert site.view()["schema"] == "0173_note" and not site.view()["can_rollback"]
    assert site.worker.guard["shape"] == "expected-shape"


@pytest.mark.parametrize(
    "bad", ["history", "fork", "missing", "rewrite", "two", "missing_op", "missing_sa"]
)
def test_chain_rejects_changed_history_or_untrusted_upgrade(site, monkeypatch, bad):
    chain_site(site, monkeypatch)
    existing = (site.repo / "migrations/versions/0173_note.py").read_text()
    name = "migrations/versions/0174_other.py"
    code = existing.replace("0173_note", "0174_other")
    if bad == "history":
        name = "migrations/versions/0173_note.py"
    if bad == "missing":
        code = code.replace("0172_daily_planning", "0173_missing")
    if bad == "rewrite":
        code = code.replace("0172_daily_planning", "0173_note").replace(
            "op.add_column", "op.execute"
        )
    if bad in ("missing_op", "missing_sa"):
        code = code.replace("0172_daily_planning", "0173_note").replace(
            "from alembic import op" if bad == "missing_op" else "import sqlalchemy as sa", ""
        )
    if bad == "two":
        code = code.replace("0174_other", "0173_note")
    site.commit(name, code)
    assert site.step("check", "blocked")["message"] == channel.REASONS["schema"]
    assert not site.db.events


def test_bridge_accepts_only_identical_installed_backup_scripts(site):
    name = "deploy/backup/backup.sh"
    script = site.repo / name
    script.parent.mkdir(parents=True)
    script.write_text("old")
    script.chmod(0o755)
    target = site.commit(name, "reviewed")
    site.source.fetch()
    git_plan.validate_bridge_target(site.source, target)
    script.chmod(0o644)
    with pytest.raises(Refused):
        git_plan.validate_bridge_target(site.source, target)
    script.chmod(0o755)
    script.write_text("changed")
    with pytest.raises(Refused):
        git_plan.validate_bridge_target(site.source, target)


def test_attach_already_migrated_site_without_duplicate_history(site):
    site.db.revision = git_schema.AFTER
    # The fixture advances the branch during setup. Attach the live, older
    # snapshot without pulling that branch or inventing an installed revision.
    site.worker.attach(site.base)
    record = protocol.read_json_file(site.worker.record)
    assert record["current"] == site.base and record["history"] == []
    assert record["guard"] == dict(cluster="cluster", schema=git_schema.AFTER)
    assert site.db.events == ["stop", "guarded"]
    restart(site)
    assert site.runtime.guarded
    with pytest.raises(Refused):
        site.worker.attach(site.base)
    assert site.db.events == ["stop", "guarded"]
