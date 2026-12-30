"""Exercise policy through a real branch and the update queue with synthetic public results."""

from __future__ import annotations

import pytest
from deploy.update import git_checks as checks

from ling.updates import git_channel as channel
from ling.updates import git_repository
from tests.test_git_executor import Installation

SHA = "a" * 40


@pytest.fixture
def ci(monkeypatch):
    run = dict(
        id=10,
        run_attempt=2,
        head_sha=SHA,
        event="push",
        head_branch="main",
        path=".github/workflows/ci.yml",
        status="completed",
        conclusion="success",
        repository={"full_name": "qsbb/ling"},
        head_repository={"full_name": "qsbb/ling"},
    )

    def job(name, steps):
        return dict(
            name=name,
            run_id=10,
            run_attempt=2,
            head_sha=SHA,
            status="completed",
            conclusion="success",
            labels=["ubuntu-latest" if name == "web" else "ubuntu-24.04"],
            steps=[dict(name=s, status="completed", conclusion="success") for s in steps],
        )

    jobs = [
        job(f"test (py{version}, {n})", {"测试"} | steps)
        for version in ("3.12", "3.13")
        for n, steps in checks.SHARDS.items()
    ]
    jobs.append(job("web", ["Run pnpm test", "Run pnpm build"]))

    def fetch(path):
        if path.startswith("workflows/ci.yml/runs?"):
            assert "head_sha=" + SHA in path
            return dict(total_count=1, workflow_runs=[run])
        assert path == "runs/10/attempts/2/jobs?per_page=100"
        return dict(total_count=len(jobs), jobs=jobs)

    monkeypatch.setattr(checks, "_get", fetch)
    return run, jobs


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "b" * 40),
        ("event", "pull_request"),
        ("head_branch", "other"),
        ("path", ".github/workflows/other.yml"),
        ("head_repository", dict(full_name="fork/ling")),
        ("repository", dict(full_name="fork/ling")),
        ("id", True),
    ],
)
def test_source_and_commit_must_match(ci, field, value):
    assert checks.github(SHA, True) == "passed"
    ci[0][field] = value
    assert checks.github(SHA, True) == "unknown"


@pytest.mark.parametrize("bad", ["missing", "duplicate", "attempt", "step", "runner", "sha"])
def test_no_success_with_incomplete_or_mixed_runs(ci, bad):
    _, jobs = ci
    assert checks.github(SHA, False) == "passed"
    if bad == "missing":
        jobs.pop(2)
    if bad == "duplicate":
        jobs[0] = jobs[1]
    if bad == "attempt":
        jobs[3]["run_attempt"] = 1
    if bad == "step":
        next(s for s in jobs[1]["steps"] if s["name"] != "测试")["conclusion"] = "skipped"
    if bad == "runner":
        jobs[0]["labels"] = ["self-hosted"]
    if bad == "sha":
        jobs[1]["head_sha"] = "b" * 40
    assert checks.github(SHA, False) == "unknown"


def test_only_relevant_failures_block(ci, monkeypatch):
    run, jobs = ci
    run.update(status="in_progress", conclusion=None)
    assert checks.github(SHA, True) == "pending"
    jobs[-1]["conclusion"] = "failure"
    assert checks.github(SHA, True) == "failed"
    run.update(status="completed", conclusion="failure")
    assert checks.github(SHA, False) == "passed"
    jobs[0]["conclusion"] = "failure"
    assert checks.github(SHA, False) == "failed"

    def offline(path):
        raise TimeoutError

    monkeypatch.setattr(checks, "_get", offline)
    assert checks.github(SHA, True) == "unknown"


@pytest.mark.parametrize(
    "name",
    [
        "src/ling/api/guards.py",
        "connectors/new.py",
        "src/ling/kernel/work/delivery.py",
        "migrations/versions/0173_foo.py",
    ],
)
def test_manual_source_needs_its_own_exact_proof(tmp_path, monkeypatch, name):
    inst = Installation(tmp_path, monkeypatch)
    target = inst.commit(name, "test")
    inst.source.fetch()

    def forbidden(*args):
        pytest.fail("private source queried GitHub")

    monkeypatch.setattr(checks, "github", forbidden)
    for evidence in ({}, {target: git_repository.DEFAULT}, {inst.base: inst.source.remote}):
        assert checks.assess(inst.source, inst.base, target, False, evidence) == (
            "unknown",
            "checks_required",
        )
    assert checks.assess(inst.source, inst.base, target, False, {target: inst.source.remote}) == (
        "local",
        "",
    )


def test_queue_rechecks_after_preparation_and_clears_status(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    target = inst.commit("src/app.py", "new")
    inst.worker.guard = {"schema": "0172_daily_planning"}
    states = iter(["pending", "passed", "failed", "unknown", "unknown"])
    monkeypatch.setattr(checks, "github", lambda sha, web: next(states))
    monkeypatch.setattr(git_repository, "DEFAULT", inst.source.remote)
    view = inst.step("check", "available")
    assert view["checks"] == "pending" and view["can_apply"]
    inst.config["validated_updates"] = {target: inst.source.remote}
    failed = inst.step("apply", "failed")
    assert failed["message"] == channel.REASONS["checks_failed"]
    assert failed["checks"] == "failed" and inst.runtime.live == inst.base
    inst.config.clear()
    assert inst.step("check", "blocked")["checks"] == "failed"
    inst.commit("src/app.py", "different")
    assert inst.step("check", "available")["checks"] == "unknown"


def test_pending_checks_retry_without_installing_or_retrying_a_known_failure(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    target = inst.commit("src/ling/api/routes/auth.py", "change")
    inst.worker.guard = {"schema": "0172_daily_planning"}
    inst.worker.auto_prepare = True
    monkeypatch.setattr(git_repository, "DEFAULT", inst.source.remote)
    results = iter(["pending", "passed", "failed"])
    monkeypatch.setattr(checks, "github", lambda *_: next(results))
    assert inst.step("check", "blocked")["checks"] == "pending"
    inst.worker.next_check = 0
    assert inst.worker.once()
    assert inst.view()["can_apply"] and inst.view()["target"] == target
    assert inst.step("check", "blocked")["checks"] == "failed"
    inst.worker.next_check = 0
    assert not inst.worker.once()
    assert inst.runtime.live == inst.base


def test_protected_changes_block_without_proof_and_accept_after_verification(tmp_path, monkeypatch):
    inst = Installation(tmp_path, monkeypatch)
    target = inst.commit("src/ling/api/routes/auth.py", "change")
    inst.worker.guard = {"schema": "0172_daily_planning"}
    monkeypatch.setattr(git_repository, "DEFAULT", inst.source.remote)
    for state, reason in (
        ("pending", "checks_pending"),
        ("unknown", "checks_required"),
        ("failed", "checks_failed"),
    ):
        monkeypatch.setattr(checks, "github", lambda *_, status=state: status)
        view = inst.step("check", "blocked")
        assert view["checks"] == state and view["message"] == channel.REASONS[reason]
        assert not view["can_apply"]
    monkeypatch.setattr(checks, "github", lambda *_: "passed")
    view = inst.step("check", "available")
    assert view["checks"] == "passed" and view["target"] == target and view["can_apply"]


@pytest.mark.parametrize("web", [False, True])
def test_known_failure_survives_unavailable_job_details_and_retries(ci, web, tmp_path, monkeypatch):
    from types import SimpleNamespace

    run, _ = ci
    run["conclusion"] = "failure"

    class Offline:
        def __call__(self, *args):
            raise TimeoutError()

    source = SimpleNamespace(
        root=tmp_path, remote=git_repository.DEFAULT, branch="main", git=lambda *_: ""
    )
    with monkeypatch.context() as context:
        context.setattr(checks, "_jobs", Offline())
        assert checks.github(SHA, web) == "failed"
        assert checks.assess(source, "b" * 40, SHA, web, {}) == ("failed", "checks_failed")
        context.setattr(checks, "_get", Offline())
        for after_rollback in (web, not web):
            assert checks.assess(source, "c" * 40, SHA, after_rollback, {SHA: source.remote}) == (
                "failed",
                "checks_failed",
            )
    run["conclusion"] = "success"
    assert checks.assess(source, "b" * 40, SHA, web, {}) == ("passed", "")
    monkeypatch.setattr(checks, "_get", Offline())
    assert checks.assess(source, "b" * 40, SHA, web, {}) == ("unknown", "")


def test_backend_pass_does_not_erase_outstanding_web_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace

    source = SimpleNamespace(
        root=tmp_path, remote=git_repository.DEFAULT, branch="main", git=lambda *_: ""
    )
    states = iter(["failed", "passed", "unknown", "passed", "unknown"])
    monkeypatch.setattr(checks, "github", lambda *_: next(states))

    def check(web):
        return checks.assess(source, "b" * 40, SHA, web, {})

    assert check(True) == ("failed", "checks_failed")
    assert check(False) == ("passed", "")
    assert check(True) == ("failed", "checks_failed")
    assert check(True) == ("passed", "")
    assert check(False) == ("unknown", "")


@pytest.mark.parametrize("index", [0, 3, -1])
def test_finished_upgrade_steps_do_not_wait_for_unrelated_regressions(ci, index):
    run, jobs = ci
    job = jobs[index]
    ordinary = "Run pnpm test" if index == -1 else "测试"
    step = next(s for s in job["steps"] if s["name"] == ordinary)
    run.update(status="in_progress", conclusion=None)
    job.update(status="in_progress", conclusion=None)
    step.update(status="in_progress", conclusion=None)
    assert checks.github(SHA, True) == "regression_pending"
    job.update(status="completed", conclusion="failure")
    step.update(status="completed", conclusion="failure")
    assert checks.github(SHA, True) == "regression_failed"
    run.update(status="completed", conclusion="failure")
    assert checks.github(SHA, True) == "regression_failed"
    if index == -1:
        assert checks.github(SHA, False) == "passed"
    # The same job failing its actual upgrade check must still stop the switch.
    next(s for s in job["steps"] if s["name"] != ordinary)["conclusion"] = "failure"
    assert checks.github(SHA, True) == "failed"


def test_upgrade_steps_must_all_finish_before_ordinary_failure_can_be_advisory(ci):
    run, jobs = ci
    run.update(status="in_progress", conclusion=None)
    jobs[0]["conclusion"] = "failure"
    next(s for s in jobs[0]["steps"] if s["name"] == "测试")["conclusion"] = "failure"
    jobs[1].update(status="in_progress", conclusion=None)
    step = next(s for s in jobs[1]["steps"] if s["name"] == "迁移链 + alembic check")
    step.update(status="in_progress", conclusion=None)
    assert checks.github(SHA, True) == "pending"
    step.update(status="completed", conclusion="failure")
    assert checks.github(SHA, True) == "failed"


def test_backend_does_not_wait_for_unrelated_web_build(ci):
    run, jobs = ci
    run.update(status="in_progress", conclusion=None)
    jobs[-1].update(status="in_progress", conclusion=None)
    for step in jobs[-1]["steps"]:
        step.update(status="queued", conclusion=None)
    assert checks.github(SHA, False) == "passed"
    assert checks.github(SHA, True) == "pending"


def test_legacy_mixed_suite_cannot_be_relabelled_as_ordinary(ci):
    run, jobs = ci
    for job in jobs[:-1]:
        group = job["name"][-2]
        names = checks.LEGACY_SHARDS[group] | {"测试"}
        if group == "3":
            names.add("备份恢复与事项重启验收")
        job["steps"] = [dict(name=name, status="completed", conclusion="success") for name in names]
    assert checks.github(SHA, True) == "passed"
    run["conclusion"] = jobs[0]["conclusion"] = "failure"
    next(s for s in jobs[0]["steps"] if s["name"] == "测试")["conclusion"] = "failure"
    assert checks.github(SHA, True) == "failed"
