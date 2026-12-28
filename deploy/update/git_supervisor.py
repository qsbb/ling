"""Fixed entrypoint for independently approved Git executor packages."""

from __future__ import annotations

import argparse
import hashlib
import os
import select
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from ling.updates import protocol

from .git_source import Refused, fingerprint

HERE = Path(__file__).resolve().parents[2]
SWITCH = 75
CHILD = """import sys
sys.path[:0]=[sys.argv[1]+"/src",sys.argv.pop(1)]
from deploy.update.git_executor import main
main()
"""


def stage(root: Path, archive: Path, commit: str, digest: str) -> None:
    """Only the operator can register a digest. Never download a URL from the application."""
    if not protocol.is_full_commit(commit):
        raise Refused("host_tool")
    packages = root / "tools"
    packages.mkdir(mode=0o700, exist_ok=True)
    with archive.open("rb") as src, tempfile.TemporaryDirectory(dir=packages) as tmp:
        if hashlib.file_digest(src, "sha256").hexdigest() != digest:
            raise Refused("host_tool")
        src.seek(0)
        with tarfile.open(fileobj=src, mode="r:") as bundle:
            if bundle.pax_headers.get("comment") != commit:
                raise Refused("host_tool")
            for member in bundle:
                if not (member.isfile() or member.isdir()):
                    raise Refused("host_tool")
                bundle.extract(member, tmp, filter="data")
        extracted = Path(tmp)
        if (extracted / "deploy/update/git_protocol").read_text().strip() != "1" or not all(
            (extracted / name).is_file()
            for name in (
                "deploy/update/git_executor.py",
                "deploy/update/git_supervisor.py",
                "src/ling/updates/git_channel.py",
                "deploy/backup/backup.sh",
            )
        ):
            raise Refused("host_tool")
        tree = fingerprint(extracted)
        dest = packages / tree
        if not dest.exists():
            extracted.rename(dest)
        if fingerprint(dest) != tree:
            raise Refused("host_tool")
        protocol.atomic_write_json(
            packages / (commit + ".json"),
            {"commit": commit, "archive": digest, "tree": tree},
            mode=0o600,
        )


def resolve(root: Path, commit: str, tree: str = "") -> Path:
    if not protocol.is_full_commit(commit):
        raise Refused("host_tool")
    entry = protocol.read_json_file(root / "tools" / (commit + ".json")) or {}
    code = entry.get("tree", "")
    if (
        entry.get("commit") != commit
        or not isinstance(code, str)
        or len(code) != 64
        or not all(c in "0123456789abcdef" for c in code)
        or (tree and tree != code)
    ):
        raise Refused("host_tool")
    path = root / "tools" / code
    if path.is_symlink() or not path.is_dir() or fingerprint(path) != code:
        raise Refused("host_tool")
    return path


def available(root: Path, commit: str) -> str:
    if not os.getenv("LING_SUPERVISED"):
        return ""
    try:
        path = resolve(root, commit)
    except (Refused, OSError):
        return ""
    return path.name if path != HERE else ""


def notify_ready(healthy: bool) -> None:
    """Do not accept requests until the parent has durably selected this version."""
    fd = os.environ.pop("LING_TRIAL_FD", None)
    if fd is None:
        return
    with socket.socket(fileno=int(fd)) as stream:
        stream.settimeout(20)
        if not healthy:
            raise Refused("host_tool")
        stream.sendall(b"R")
        if stream.recv(1) != b"A":
            raise Refused("host_tool")


def start(
    config: Path,
    package: Path,
    channel: int | None = None,
    failed: bool = False,
    *,
    select_only: bool = False,
) -> subprocess.Popen:
    env = {
        **os.environ,
        "LING_SUPERVISED": "1",
        "PYTHONPATH": str(package / "src") + os.pathsep + str(package),
    }
    env.pop("LING_TRIAL_FD", None)
    env.pop("LING_TOOL_SELECT_ONLY", None)
    if select_only:
        env["LING_TOOL_SELECT_ONLY"] = "1"
    if channel is not None:
        env["LING_TRIAL_FD"] = str(channel)
    if failed:
        env["LING_TOOL_RESTORED"] = "1"
    return subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", CHILD, str(package), str(config)],
        env=env,
        cwd=package,
        pass_fds=(channel,) if channel is not None else (),
        stdin=subprocess.DEVNULL,
    )


def activate(
    root: Path,
    config: Path,
    request: dict,
    *,
    select_only: bool = False,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> subprocess.Popen:
    if (
        os.path.lexists(root / "transition.json")
        or not request.get("tree")
        or (protocol.read_json_file(root / "deployment.json") or {}).get("current")
        != request.get("current")
    ):
        raise Refused("host_tool")
    release = resolve(root, request["target"], request["tree"])
    parent, child = socket.socketpair()
    with parent, child:
        process = start(config, release, child.fileno(), select_only=select_only)
        child.close()
        try:
            if on_start:
                on_start(process)
            if not select.select([parent], [], [], 120)[0] or parent.recv(1) != b"R":
                raise Refused("host_tool")
            protocol.atomic_write_json(root / "active-tool.json", request, mode=0o600)
            parent.sendall(b"A")
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        return process


def select_installed(config: Path, root: Path, commit: str) -> None:
    """Select a previously staged tool while the service is stopped, without updating the app."""
    with protocol.FileLock(root / "supervisor.lock", blocking=False):
        with config.open("rb") as stream:
            settings = tomllib.load(stream)
        active = root / "active-tool.json"
        previous = protocol.read_json_file(active)
        current = (protocol.read_json_file(root / "deployment.json") or {}).get("current")
        request = {"target": commit, "current": current, "tree": resolve(root, commit).name}
        if (
            not protocol.is_full_commit(current)
            or (active.exists() and not previous)
            or os.path.lexists(root / "tool-request.json")
            or os.path.lexists(Path(settings["requests"]) / "git-request.json")
        ):
            raise Refused("busy")
        # The child holds executor.lock during the trial. Leave any queued
        # requests untouched and exit after the parent has selected this tool.
        try:
            process = activate(root, config, request, select_only=True)
            try:
                if process.wait(timeout=20) != 0:
                    raise Refused("host_tool")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        except BaseException:
            if previous:
                protocol.atomic_write_json(active, previous, mode=0o600)
            else:
                protocol.remove_file(active)
            raise


def supervise(config: Path, root: Path) -> int:
    process: subprocess.Popen | None = None
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True
        if process is not None:
            process.terminate()

    def track(child: subprocess.Popen) -> None:
        nonlocal process
        process = child
        if stopping:
            child.terminate()

    with protocol.FileLock(root / "supervisor.lock", blocking=False), ExitStack() as signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            original = signal.signal(sig, stop)
            signals.callback(signal.signal, sig, original)
        active = root / "active-tool.json"
        intent = root / "tool-request.json"
        previous = protocol.read_json_file(active)
        if active.exists() and not previous:
            raise Refused("host_tool")
        package = resolve(root, previous["target"], previous["tree"]) if previous else HERE
        # A crash before the durable selection leaves the old package selected.
        if intent.exists():
            protocol.remove_file(intent)
        track(start(config, package))
        while True:
            assert process is not None
            rc = process.wait()
            if stopping or rc != SWITCH:
                return 0 if stopping else rc
            request = protocol.read_json_file(intent) or {}
            if not protocol.remove_file(intent):
                raise Refused("host_tool")
            try:
                activate(root, config, request, on_start=track)
            except (OSError, KeyError, Refused, protocol.ProtocolError):
                if previous:
                    protocol.atomic_write_json(active, previous, mode=0o600)
                elif active.exists():
                    protocol.remove_file(active)
                if stopping:
                    return 0
                track(start(config, package, failed=True))
            else:
                previous = request
                package = root / "tools" / previous["tree"]  # already resolved by activate()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--stage", nargs=3, metavar=("ARCHIVE", "COMMIT", "SHA256"))
    actions.add_argument("--activate", metavar="COMMIT")
    args = parser.parse_args()
    config = args.config.resolve(strict=True)
    with config.open("rb") as src:
        root = Path(tomllib.load(src)["root"])
    if not root.is_absolute() or not protocol.directory_ready(root):
        parser.error("invalid private directory")
    if args.stage:
        archive, rev, digest = args.stage
        stage(root, Path(archive), rev, digest)
        print("Verified package", rev)
        return 0
    if args.activate:
        select_installed(config, root, args.activate)
        print("Selected tool", args.activate)
        return 0
    return supervise(config, root)


if __name__ == "__main__":
    raise SystemExit(main())
