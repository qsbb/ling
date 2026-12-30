"""Read public, commit-specific test results. Never send credentials or follow a redirect."""

from __future__ import annotations

import http.client
import json
from contextlib import closing

from ling.updates import git_repository, protocol

from .git_source import GitSource

REPO = "qsbb/ling"
LIMIT = 1024 * 1024
SPECIAL = (
    "migrations/",
    "connectors/",
    "src/ling/contracts/",
    "src/ling/api/guards.py",
    "src/ling/api/routes/auth.py",
    "src/ling/domains/identity/",
    "src/ling/worker.py",
    ":(glob)src/ling/**/*delivery*.py",
    ":(glob)src/ling/**/*receipts*.py",
    ":(glob)src/ling/**/*outbound*.py",
)
# Check the backend matrix with PostgreSQL, plus web when the browser changes.
SHARDS = {
    "1": {"更新器与控制权限"},
    "2": {"迁移链 + alembic check", "数据库升级路径"},
    "3": {"备份恢复与投递保护"},
}
FAILURES = ("failure", "timed_out", "action_required")
UPGRADE_PASSED = ("passed", "regression_failed", "regression_pending")
LEGACY_SHARDS = {
    "1": {"静态检查", "对话记忆与主动投递时序验收"},
    "2": {"迁移链 + alembic check", "登录与事件循环测试"},
    "3": {"多实例真实投递与来源验收"},
}


def _get(path: str) -> dict:
    with closing(http.client.HTTPSConnection("api.github.com", timeout=3)) as client:
        client.request(
            "GET", f"/repos/{REPO}/actions/{path}", headers={"User-Agent": "Ling-updater"}
        )
        response = client.getresponse()
        if response.status != 200:
            raise ValueError()
        body = response.read(LIMIT + 1)
        if len(body) > LIMIT:
            raise ValueError()
        return json.loads(body)


def _jobs(sha: str, run: int, attempt: int, web: bool) -> str:
    required = {
        f"test (py{version}, {n})": steps
        for version in ("3.12", "3.13")
        for n, steps in SHARDS.items()
    }
    if web:
        required["web"] = {"Run pnpm build"}
    page = _get(f"runs/{run}/attempts/{attempt}/jobs?per_page=100")
    jobs = page["jobs"]
    if page["total_count"] != len(jobs):
        return "unknown"

    # Older workflows bundled upgrade tests with the ordinary suite. Only
    # their original complete result can establish that those tests passed.
    legacy = any(
        step["name"] == "备份恢复与事项重启验收"
        for job in jobs if job["name"] in required
        for step in job["steps"]
    )
    seen = set()
    upgrade_pending = regression_failed = regression_pending = False
    for job in jobs:
        name = job["name"]
        if name not in required:
            continue
        if (
            name in seen
            or job["run_id"] != run
            or job["run_attempt"] != attempt
            or job["head_sha"] != sha
            or job["labels"] != ["ubuntu-latest" if name == "web" else "ubuntu-24.04"]
        ):
            return "unknown"
        seen.add(name)
        steps = job["steps"]
        must = required[name]
        if legacy:
            must = (
                {"Run pnpm test", "Run pnpm build"}
                if name == "web"
                else LEGACY_SHARDS[name[-2]] | {"测试"}
            )
        passed = {
            s["name"] for s in steps
            if s["status"] == "completed" and s["conclusion"] == "success"
        }
        failed = {s["name"] for s in steps if s["conclusion"] in FAILURES}
        if must & failed:
            return "failed"
        if job["conclusion"] in FAILURES:
            if legacy or not must <= passed or not failed:
                return "failed"
            regression_failed = True
        elif job["status"] != "completed":
            if legacy or not must <= passed:
                upgrade_pending = True
            else:
                regression_pending = True
        elif job["conclusion"] != "success" or not must <= passed:
            return "unknown"
    if seen != set(required):
        return "unknown"
    if upgrade_pending:
        return "pending"
    if regression_failed:
        return "regression_failed"
    return "regression_pending" if regression_pending else "passed"


def github(sha: str, web: bool) -> str:
    if not protocol.is_full_commit(sha):
        return "unknown"
    fallback = "unknown"
    try:
        page = _get(f"workflows/ci.yml/runs?head_sha={sha}&event=push&branch=main&per_page=2")
        if page["total_count"] != 1:
            return "unknown"
        (row,) = page["workflow_runs"]
        run, attempt = row["id"], row["run_attempt"]
        if (
            row["repository"]["full_name"] != REPO
            or row["head_repository"]["full_name"] != REPO
            or row["head_sha"] != sha
            or row["head_branch"] != "main"
            or row["event"] != "push"
            or row["path"] != ".github/workflows/ci.yml"
            or type(run) is not int
            or run <= 0
            or type(attempt) is not int
            or attempt <= 0
        ):
            return "unknown"
        if row["status"] == "completed" and row["conclusion"] in FAILURES:
            # Do not turn an unclassified failure into a pass on a network error.
            fallback = "failed"
        result = _jobs(sha, run, attempt, web)
        if result == "failed":
            return result
        if row["status"] != "completed":
            if result in ("regression_failed", "regression_pending") or (
                result == "passed" and not web
            ):
                return result
            return "pending"
        if row["conclusion"] not in ("success", "failure"):
            return fallback
        if result == "regression_failed":
            return result
        if result == "passed" and (row["conclusion"] == "success" or not web):
            return result
        return fallback
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError, RecursionError):
        return fallback


def assess(source: GitSource, old: str, target: str, web: bool, validated: dict) -> tuple[str, str]:
    official = source.remote == git_repository.DEFAULT and source.branch == "main"
    result = github(target, web) if official else "unknown"
    if official and protocol.is_full_commit(target):
        # Remember a rejection across retries, network outages and restarts.
        # A pass is always fetched live. Never authorize a switch from cache.
        backend = source.root / f"{target}.backend.rejected.json"
        combined = source.root / f"{target}.web.rejected.json"
        if result == "failed":
            protocol.atomic_write_json(combined if web else backend, {"target": target}, mode=0o600)
        elif result in UPGRADE_PASSED:
            protocol.remove_file(backend)
            if web:
                protocol.remove_file(combined)
        elif backend.exists() or combined.exists():
            # A rollback can change the requested groups for the very same SHA.
            # Only a fresh result can establish that a failure is unrelated.
            result = "failed"
    if result == "failed":
        return result, "checks_failed"
    if result in UPGRADE_PASSED:
        return result, ""
    if validated.get(target) == source.remote:
        return "local", ""
    if source.git("diff", "--no-renames", "--name-only", old, target, "--", *SPECIAL):
        return result, "checks_pending" if result == "pending" else "checks_required"
    return result, ""
