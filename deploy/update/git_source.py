"""Prepare immutable source snapshots on the host, outside of the running app."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ling.updates import git_repository, protocol
from ling.updates.protocol import is_full_commit, parse_stable_tag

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
    "ling",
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


def _resolve(url: str) -> list[str]:
    """Pin the addresses approved for this fetch, including private LAN hosts."""
    parts = urlsplit(url)
    host = parts.hostname
    if not host or git_repository.normalize(url) != url:
        raise Refused("fetch")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return []  # Literal already checked by normalize().
    records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(str(record[4][0]) for record in records))
    if not addresses or not all(git_repository.allowed_address(ip) for ip in addresses):
        raise Refused("fetch")
    if "http.curloptresolve" not in run("git", "help", "--config").lower().splitlines():
        raise Refused("git_version")
    targets = ",".join(f"[{ip}]" if ":" in ip else ip for ip in addresses)
    return ["-c", f"http.curloptResolve={host}:{port}:{targets}"]


def _web_git(mirror: Path, *args: str) -> str:
    # Never inherit credential helpers, URL rewrites, .netrc, proxy or extra headers.
    return (
        subprocess.run(
            ["git", *args],
            stdin=subprocess.DEVNULL,
            check=True,
            capture_output=True,
            timeout=25 if "ls-remote" in args else 120,
            cwd=mirror.parent,
            env={
                "PATH": os.environ["PATH"],
                "HOME": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ALLOW_PROTOCOL": "https:http",
            },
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
        self.build_image = builder
        self.cache_hit = False
        self.mirror = root / "mirror.git"
        self.releases = root / "releases"
        self.releases.mkdir(parents=True, exist_ok=True)
        run("git", "check-ref-format", "--branch", branch)
        self.web_remote = False
        if remote == git_repository.DEFAULT:
            self.select(remote)
        elif not self.mirror.exists():
            run("git", "init", "--bare", str(self.mirror))

    def select(self, url: str) -> None:
        if not url or git_repository.normalize(url) != url:
            raise Refused("request")
        self.remote = url
        self.web_remote = True
        key = hashlib.sha256(url.encode()).hexdigest()
        self.mirror = self.root / f"remote-{key}.git"

    def path(self, rev: str) -> Path:
        if not is_full_commit(rev):
            raise Refused("prepare")
        return self.releases / rev

    def git(self, *args: str) -> str:
        if self.web_remote:
            return _web_git(self.mirror, "-C", str(self.mirror), *args)
        return run("git", "-C", str(self.mirror), *args)

    def blob(self, rev: str, path: str) -> bytes:
        obj = self.git("rev-parse", "--verify", f"{rev}:{path}")
        if not is_full_commit(obj) or int(self.git("cat-file", "-s", obj)) > 2_000_000:
            raise Refused("prepare")
        return subprocess.check_output(
            ["git", "-C", str(self.mirror), "cat-file", "blob", obj],
            stderr=subprocess.PIPE,
            timeout=15,
        )

    def _remote_options(self) -> list[str]:
        options: list[str] = []
        if self.web_remote:
            options = [
                "-c",
                "http.followRedirects=false",
                "-c",
                "credential.helper=",
                "-c",
                "http.lowSpeedLimit=256",
                "-c",
                "http.lowSpeedTime=15",
                *_resolve(self.remote),
            ]
            if not self.mirror.exists():
                _web_git(self.mirror, "init", "--bare", str(self.mirror))
        return options

    def stable_tags(self) -> dict[str, str]:
        listing = self.git(
            *self._remote_options(), "ls-remote", "--tags", "--", self.remote, "refs/tags/v*"
        )
        refs = {}
        for line in listing.splitlines():
            sha, _, ref = line.partition("\t")
            if ref.startswith("refs/tags/") and is_full_commit(sha):
                refs[ref.removeprefix("refs/tags/")] = sha
        # An annotated tag has a separate peeled ref pointing to its commit.
        tags = {
            tag: version for tag in refs if len(tag) <= 40 and (version := parse_stable_tag(tag))
        }
        return {
            tag: refs.get(tag + "^{}", refs[tag])
            for tag in sorted(tags, key=tags.__getitem__, reverse=True)
        }

    def is_ancestor(self, earlier: str, later: str) -> bool:
        try:
            self.git("merge-base", "--is-ancestor", earlier, later)
        except subprocess.CalledProcessError:
            return False
        return True

    def can_restore(self, current: str, target: str) -> bool:
        return self.is_ancestor(target, current) and self.compatible(current, target)

    def obtain_tag(self, tag: str, target: str) -> None:
        """Fetch the advertised tag itself when the branch didn't supply its objects."""
        if not parse_stable_tag(tag) or not is_full_commit(target):
            raise Refused("tag_changed")
        try:
            self.git("cat-file", "-e", target + "^{commit}")
        except subprocess.CalledProcessError:
            self.git(
                *self._remote_options(),
                "fetch",
                "--no-tags",
                "--quiet",
                "--no-recurse-submodules",
                "--",
                self.remote,
                f"+refs/tags/{tag}:refs/ling/releases/{tag}",
            )
            if self.git("rev-parse", "--verify", f"refs/ling/releases/{tag}^{{commit}}") != target:
                raise Refused("tag_changed") from None

    def same_output(self, current: str, target: str) -> bool:
        """Verified bundles may differ in source inputs while serving identical files."""
        if self.git(
            "diff",
            "--name-only",
            current,
            target,
            "--",
            *(path for path in INPUTS if path not in (WEB, "README.md")),
        ):
            return False

        def assets(rev: str) -> dict[str, str]:
            self.verify(rev)
            return json.loads((self.path(rev) / "web" / MANIFEST).read_bytes())["dist_files"]

        return assets(current) == assets(target)

    def check_tip(self) -> str:
        # A cached reference is never evidence that a remote is up to date.
        if self.web_remote and self.mirror.is_dir():
            try:
                cached = self.git("rev-parse", "--verify", "refs/ling/candidate^{commit}")
            except subprocess.CalledProcessError:
                pass
            else:
                if is_full_commit(cached) and self.branch_tip() == cached:
                    return cached
        return self.fetch()

    def fetch(self) -> str:
        ref = "refs/heads/" + self.branch
        # Only this branch, never a refspec from the request. Record a moved head
        # locally even after a force push so it can be rejected against the live base.
        self.git(
            *self._remote_options(),
            "fetch",
            "--no-tags",
            "--quiet",
            "--no-recurse-submodules",
            "--",
            self.remote,
            "+" + ref + ":refs/ling/candidate",
        )
        return self.git("rev-parse", "--verify", "refs/ling/candidate^{commit}")

    def branch_tip(self) -> str:
        """Recheck the exact remote ref without fetching an unapproved new tree."""
        ref = "refs/heads/" + self.branch
        listing = self.git(
            *self._remote_options(), "ls-remote", "--refs", "--exit-code", "--", self.remote, ref
        )
        sha, _, name = listing.partition("\t")
        if name != ref or not is_full_commit(sha):
            raise Refused("fetch")
        return sha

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

    def builder_identity(self) -> str:
        # Resolve mutable names once. Build by immutable ID, even on a cache miss.
        image = run("docker", "image", "inspect", "--format", "{{.Id}}", self.builder)
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise Refused("web_dependencies")
        return image

    def _web_key(self, root: Path) -> str:
        self.build_image = self.builder_identity()
        # The image ID covers the platform, toolchain, entrypoint and its arguments.
        # Include the complete input mount (also .env files and bundler plugins).
        parts = (
            fingerprint(root / WEB),
            self.build_image,
            "offline-v1",
            hashlib.sha256(VERIFY.read_bytes()).hexdigest(),
        )
        return hashlib.sha256("\0".join(parts).encode()).hexdigest()

    def _cached_web(self, key: str, root: Path) -> bool:
        ref = protocol.read_json_file(self.root / "web-cache" / (key + ".json")) or {}
        rev = ref.get("commit")
        if not is_full_commit(rev):
            return False
        try:
            origin = self.path(rev)
            self.verify(rev)
            if (
                self._provenance(rev) != key
                or manifest(origin) != ref.get("manifest")
                or fingerprint(root / WEB) != fingerprint(origin / WEB)
            ):
                return False
            shutil.copytree(origin / "web", root / "web")
            verify(root)
        except (Refused, OSError, subprocess.SubprocessError):
            shutil.rmtree(root / "web", ignore_errors=True)
            return False
        return True

    def _provenance(self, rev: str) -> str | None:
        return (protocol.read_json_file(self.root / (rev + ".web.json")) or {}).get("key")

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
            self.build_image,
            timeout=600,
        )
        run(sys.executable, str(VERIFY), "create", str(root), WEB, str(output), MANIFEST)

    def verify(self, rev: str) -> None:
        root = self.path(rev)
        if root.is_symlink() or fingerprint(root) != (self.root / (rev + ".sha256")).read_text():
            raise Refused("prepare")
        verify(root)

    def prepare(self, target: str, reuse: str | None) -> None:
        self.cache_hit = False
        final = self.path(target)
        if any(
            not entry.startswith(("100644 blob ", "100755 blob "))
            for entry in self.git("ls-tree", "-r", target, "--", *INPUTS).splitlines()
        ):
            raise Refused("prepare")
        if final.exists():
            self.verify(target)
            if self._provenance(target) != self._web_key(final):
                raise Refused("web_dependencies")
            self.cache_hit = True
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
            key = self._web_key(root)
            if reuse and self._provenance(reuse) == key:
                self.verify(reuse)
                shutil.copytree(self.path(reuse) / "web", root / "web")
                self.cache_hit = True
            else:
                self.cache_hit = self._cached_web(key, root)
                if not self.cache_hit:
                    self._build(root)
            verify(root)
            for f in root.rglob("*"):
                if f.is_symlink():
                    raise Refused("prepare")
                f.chmod(0o755 if f.is_dir() or f.stat().st_mode & 0o111 else 0o644)
            (self.root / (target + ".sha256")).write_text(fingerprint(root))
            protocol.atomic_write_json(self.root / (target + ".web.json"), {"key": key}, mode=0o600)
            root.rename(final)
            cache = self.root / "web-cache"
            cache.mkdir(exist_ok=True, mode=0o700)
            protocol.atomic_write_json(
                cache / (key + ".json"), {"commit": target, "manifest": manifest(final)}, mode=0o600
            )
