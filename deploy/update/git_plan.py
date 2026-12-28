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
        if (
            path == "ling"
            or path.startswith(("deploy/update/", "deploy/maintenance/"))
            or path
            in {
                "deploy/backup/backup.sh",
                "deploy/backup/restore_drill.sh",
            }
        ):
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


# The installed Compose files stay in force. These templates are never
# executed or merged from an application snapshot.
TEMPLATES = {
    "deploy/install.sh",
    "deploy/upgrade.sh",
    "deploy/env.example",
    "deploy/nginx.conf",
    "deploy/nginx-tls.conf",
    "deploy/nginx.web-gateway.conf",
    "deploy/releases.json",
    "deploy/update-notes.json",
    "deploy/web_release.py",
    "deploy/compose.yaml",
    "deploy/compose.image.yaml",
    "deploy/compose.gateway.example.yaml",
    "deploy/compose.image.ws.example.yaml",
    "deploy/compose.ws.example.yaml",
}
TOOLS = (
    "deploy/update/",
    "deploy/backup/",
    "deploy/cli/",
    "deploy/release/",
    "deploy/updater/",
    "deploy/maintenance/",
)


def host_tool(path: str) -> bool:
    return path == "ling" or path.startswith(TOOLS)


def managed(
    source: GitSource,
    old: str,
    target: str,
    *,
    fixed_layout: bool = False,
) -> tuple[dict, str]:
    """Collect independent effects. Templates and snapshots alone cannot change a running site."""
    from . import git_environment as env

    paths = set(
        filter(
            None,
            source.git(
                "diff",
                "-z",
                "--no-renames",
                "--name-only",
                old,
                target,
                "--",
                *PROTECTED,
                "src/ling/contracts",
            ).split("\0"),
        )
    )
    issues: list[str] = []
    effects: set[str] = set()
    kind = "fast"
    for name in sorted(paths):
        if name == "migrations/README.md" or name.startswith("contracts/"):
            continue
        if name.startswith("src/ling/contracts/"):
            effects.add("clients")
        elif name == "deploy/update/git_protocol":
            if not _installed(source, target, name):
                issues.append("host_tool")
        elif host_tool(name) or name.endswith(".md") or name in TEMPLATES:
            if not fixed_layout and not name.endswith(".md"):
                issues.append("host_tool" if host_tool(name) else "deployment")
            elif name.startswith("deploy/nginx"):
                effects.add("proxy")
            elif name.startswith("deploy/compose."):
                effects.add("configuration")
        elif name in {
            "deploy/web_manifest.py",
            "deploy/Dockerfile.api",
            "deploy/configure_apt_mirror.py",
            "deploy/entrypoint.sh",
        }:
            if not _installed(source, target, name):
                issues.append("host_tool")
        elif name.startswith("migrations/versions/"):
            kind = "schema"
        elif name.startswith("migrations/") or name == "alembic.ini":
            issues.append("schema_unknown")
        elif name not in env.RUNTIME | env.WEB_FILES:
            issues.append("deployment")
    try:
        info = env.changes(source, old, target, paths)
    except Refused as exc:
        if not issues:
            raise
        info = {}
        issues.append(exc.code)
    if effects:
        info["effects"] = sorted(effects)
    if issues:
        info["blockers"] = list(
            dict.fromkeys("schema" if x == "schema_unknown" else x for x in issues)
        )
        info["has_migrations"] = kind == "schema"
        return info, issues[0]
    return info, kind
