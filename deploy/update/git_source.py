"""Prepare immutable source snapshots on the host, outside of the running app."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from ling.updates.protocol import is_full_commit

WEB = "clients/web-console"
MANIFEST = ".ling-web-manifest.json"
UPDATE_SCHEMA = "contracts/v1/ImageUpdateView.schema.json"
VERIFY = Path(__file__).resolve().parents[1] / "web_manifest.py"
INPUTS = (
    "src",
    "connectors",
    "migrations",
    "alembic.ini",
    "pyproject.toml",
    "README.md",
    "deploy",
    WEB,
)
PROTECTED = (
    "migrations",
    "alembic.ini",
    "pyproject.toml",
    "src/ling/__init__.py",
    "contracts",
    "deploy",
    WEB + "/package.json",
    WEB + "/pnpm-lock.yaml",
)


class Refused(Exception):
    """Only stable reason codes cross the API boundary."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def run(*args: str, timeout: int = 120) -> str:
    return (
        subprocess.run(
            args,
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "ssh:https:file"},
        )
        .stdout.decode("utf-8", "replace")
        .strip()
    )


def manifest(root: Path) -> str:
    return hashlib.sha256((root / "web" / MANIFEST).read_bytes()).hexdigest()


def verify(root: Path) -> None:
    run(sys.executable, str(VERIFY), "verify", str(root), WEB, str(root / "web"), MANIFEST)


def fingerprint(root: Path) -> str:
    """Include filenames, bytes and execution bits. A release directory is never edited."""
    digest = hashlib.sha256()
    for f in sorted(root.rglob("*")):
        if f.is_symlink() or not (f.is_file() or f.is_dir()):
            raise Refused("prepare")
        if f.is_file():
            digest.update(os.fsencode(f.relative_to(root)) + b"\0")
            digest.update(bytes([bool(f.stat().st_mode & 0o111)]))
            digest.update(hashlib.sha256(f.read_bytes()).digest())
    return digest.hexdigest()


class GitSource:
    def __init__(self, root: Path, remote: str, branch: str, builder: str):
        self.root = root
        self.remote = remote
        self.branch = branch
        self.builder = builder
        self.mirror = root / "mirror.git"
        self.releases = root / "releases"
        self.releases.mkdir(parents=True, exist_ok=True)
        run("git", "check-ref-format", "--branch", branch)
        if not self.mirror.exists():
            run("git", "init", "--bare", str(self.mirror))

    def path(self, rev: str) -> Path:
        if not is_full_commit(rev):
            raise Refused("prepare")
        return self.releases / rev

    def git(self, *args: str) -> str:
        return run("git", "-C", str(self.mirror), *args)

    def fetch(self) -> str:
        ref = "refs/heads/" + self.branch
        # Only this branch, never a refspec from the request. Record a moved head
        # locally even after a force push so it can be rejected against the live base.
        self.git(
            "fetch", "--no-tags", "--quiet", "--", self.remote, "+" + ref + ":refs/ling/candidate"
        )
        return self.git("rev-parse", "--verify", "refs/ling/candidate^{commit}")

    def changes(self, current: str, target: str) -> dict[str, Any]:
        if current == target:
            return {"count": 0, "subjects": [], "web_changed": False}
        try:
            self.git("merge-base", "--is-ancestor", current, target)
        except subprocess.CalledProcessError as exc:
            raise Refused("diverged") from exc
        span = f"{current}..{target}"
        return {
            "count": int(self.git("rev-list", "--count", span)),
            "subjects": [
                line[:100] for line in self.git("log", "--format=%s", "-8", span).splitlines()
            ][:8],
            "web_changed": bool(self.git("diff", "--name-only", current, target, "--", WEB)),
        }

    def compatible(self, current: str, target: str, *, bootstrap: bool = False) -> bool:
        paths = (*PROTECTED, ":(exclude)deploy/update/**") if bootstrap else PROTECTED
        changes = self.git("diff", "--no-renames", "--name-only", current, target, "--", *paths)
        if not changes:
            return True
        if not bootstrap or changes != UPDATE_SCHEMA:
            return False
        # Installing this channel adds exactly one optional probe field. Keep the
        # normal contract gate, including for any other change in the same file.
        try:
            before = json.loads(self.git("show", f"{current}:{UPDATE_SCHEMA}"))
            after = json.loads(self.git("show", f"{target}:{UPDATE_SCHEMA}"))
        except (ValueError, subprocess.CalledProcessError):
            return False
        props = before.get("properties") if isinstance(before, dict) else None
        if not isinstance(props, dict) or "git_mode" in props:
            return False
        props["git_mode"] = {"default": False, "title": "Git Mode", "type": "boolean"}
        return json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)

    def _build(self, root: Path) -> None:
        # The builder already contains the frozen node_modules. No repository
        # credentials, network, service environment or Docker socket inside.
        web = root / WEB
        output = root / "web"
        output.mkdir()
        run(
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--security-opt",
            "no-new-privileges",
            "--cap-drop",
            "ALL",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--tmpfs",
            "/tmp:rw,exec,size=768m,mode=1777",
            "--pids-limit",
            "256",
            "-v",
            f"{web}:/input:ro",
            "-v",
            f"{output}:/output:rw",
            self.builder,
            timeout=600,
        )
        run(sys.executable, str(VERIFY), "create", str(root), WEB, str(output), MANIFEST)

    def verify(self, rev: str) -> None:
        root = self.path(rev)
        if root.is_symlink() or fingerprint(root) != (self.root / (rev + ".sha256")).read_text():
            raise Refused("prepare")
        verify(root)

    def prepare(self, target: str, reuse: str | None) -> None:
        final = self.path(target)
        if any(
            not entry.startswith(("100644 blob ", "100755 blob "))
            for entry in self.git("ls-tree", "-r", target, "--", *INPUTS).splitlines()
        ):
            raise Refused("prepare")
        if final.exists():
            self.verify(target)
            return
        with tempfile.TemporaryDirectory(dir=self.releases) as td:
            root = Path(td)
            root.chmod(0o755)
            with tempfile.TemporaryFile() as stream:
                subprocess.run(
                    ["git", "-C", str(self.mirror), "archive", target, "--", *INPUTS],
                    check=True,
                    stdout=stream,
                    stderr=subprocess.PIPE,
                    timeout=120,
                )
                stream.seek(0)
                with tarfile.open(fileobj=stream, mode="r:") as tar:
                    for entry in tar:
                        if not (entry.isfile() or entry.isdir()):
                            raise Refused("prepare")
                        tar.extract(entry, root, filter="data")
            (root / ".revision").write_text(target + "\n")
            if reuse:
                self.verify(reuse)
                shutil.copytree(self.path(reuse) / "web", root / "web")
            else:
                self._build(root)
            verify(root)
            for f in root.rglob("*"):
                if f.is_symlink():
                    raise Refused("prepare")
                f.chmod(0o755 if f.is_dir() or f.stat().st_mode & 0o111 else 0o644)
            (self.root / (target + ".sha256")).write_text(fingerprint(root))
            root.rename(final)
