"""Decide which changes the installed host tool can perform."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from .git_schema import STEP
from .git_source import PROTECTED, WEB, GitSource, Refused

BASE = "bd8cf533f4c9520dc85484dd9a8176ab275a640c"
# Bind the complete migration trees, including historical revisions and env.py.
TREES = ("c3966347f1db9c807d08bd76fdd2cd61ae57607a", "a98025797a386511520411c283fd4f5372818e45")
ROOT = Path(__file__).resolve().parents[2]
# These are the only application files carried into the 0171 bridge. In
# particular no new ORM, scheduler, worker or migration code is backported.
PATCH = (
    "src/ling/updates/git_channel.py",
    WEB + "/src/components/about/GitUpdatePage.tsx",
    WEB + "/src/components/about/GitUpdateHistory.tsx",
    WEB + "/src/git-update.css",
    WEB + "/src/types.ts",
)


def _installed(source: GitSource, target: str, name: str) -> bool:
    here = ROOT / name
    if not here.is_file() or here.is_symlink():
        return False
    digest = source.git("hash-object", "--no-filters", "--", str(here))
    mode = "100755" if here.stat().st_mode & 0o100 else "100644"
    return source.git("ls-tree", target, "--", name) == f"{mode} blob {digest}\t{name}"


def classify(source: GitSource, old: str, target: str, *, bridge: bool = False) -> str:
    """Return fast, daily, or a precise refusal code. Never infer DDL safety from a filename."""
    diff = source.git("diff", "-z", "--no-renames", "--name-only", old, target, "--", *PROTECTED)
    paths = set(filter(None, diff.split("\0")))
    if not paths:
        return "fast"
    daily = (
        STEP in paths
        and old == BASE
        and all(
            source.git("rev-parse", f"{sha}:migrations") == tree
            for sha, tree in zip((old, target), TREES, strict=True)
        )
    )
    if daily:
        paths.remove(STEP)
    for path in sorted(paths):
        if path.startswith("deploy/update/") or path in {
            "deploy/backup/backup.sh",
            "deploy/backup/restore_drill.sh",
        }:
            if bridge and daily and _installed(source, target, path):
                continue
            return "host_tool"
        if path.startswith("deploy/"):
            return "deployment"
        if path.startswith("contracts/"):
            return "contract"
        if path.startswith("migrations/") or path == "alembic.ini":
            return "schema"
        if path.startswith(WEB + "/"):
            return "web_dependencies"
        return "dependencies"
    return "daily" if bridge else "bridge"


def validate_bridge_target(source: GitSource, target: str) -> None:
    source.changes(BASE, target)
    if classify(source, BASE, target, bridge=True) != "daily":
        raise Refused("bridge_target")
    if not all(_installed(source, target, path) for path in PATCH):
        raise Refused("host_tool")


def make_bridge(source: GitSource, target: str) -> str:
    """Build a real, local Git object without writing a branch or touching a checkout."""
    validate_bridge_target(source, target)
    with tempfile.TemporaryDirectory(dir=source.root) as tmp:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": tmp,
            "GIT_INDEX_FILE": tmp + "/index",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Ling Bridge",
            "GIT_COMMITTER_NAME": "Ling Bridge",
            "GIT_AUTHOR_EMAIL": "bridge@example.invalid",
            "GIT_COMMITTER_EMAIL": "bridge@example.invalid",
        }

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(source.mirror), *args],
                env=env,
                check=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=60,
                text=True,
            ).stdout.strip()

        git("read-tree", BASE)
        for path in PATCH:
            blob = git("rev-parse", f"{target}:{path}")
            git("update-index", "--cacheinfo", "100644", blob, path)
        bridge = git(
            "commit-tree", git("write-tree"), "-p", BASE, "-m", "Ling update bridge " + target
        )
        git("update-ref", "refs/ling/bridges/" + bridge, bridge)
        return bridge


def managed(source: GitSource, old: str, target: str) -> tuple[dict, str]:
    """Inspect all affected inputs together, including changes spanning multiple layers."""
    from . import git_environment as env

    paths = set(
        filter(
            None,
            source.git(
                "diff", "-z", "--no-renames", "--name-only", old, target, "--", *PROTECTED
            ).split("\0"),
        )
    )
    kind = "fast"
    for name in sorted(paths):
        if name.startswith("deploy/") and name.endswith(".md"):
            continue
        if name.startswith(("deploy/update/", "deploy/backup/")) or name in {
            "deploy/web_manifest.py",
            "deploy/Dockerfile.api",
            "deploy/configure_apt_mirror.py",
            "deploy/entrypoint.sh",
        }:
            if not _installed(source, target, name):
                return {}, "host_tool"
        elif name.startswith("migrations/versions/"):
            kind = "schema"
        elif name.startswith("migrations/") or name == "alembic.ini":
            return {}, "schema_unknown"
        elif name.startswith("contracts/"):
            return {}, "contract"
        elif name not in env.RUNTIME | env.WEB_FILES:
            return {}, "deployment"
    if not paths:
        return {}, kind
    return env.changes(source, old, target, paths), kind
