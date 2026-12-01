"""Verify, publish and roll back versioned Web static bundles."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TypedDict

from deploy.updater.state_store import write_atomic_json

_MANIFEST = "web_manifest.json"
_POINTER = "current.json"
_HASHED_ASSET = re.compile(r"[.-][A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*$")
_LINK_UNAVAILABLE = {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOTSUP}
_Path = str | os.PathLike[str]
_ApiVersion = int | str


class ActiveRelease(TypedDict):
    current: str | None
    previous: str | None
    manifest: dict[str, object] | None


@dataclass(frozen=True)
class _Manifest:
    release_id: str
    raw: bytes
    sha256: str
    files: dict[str, str]
    requires_api_min: _ApiVersion | None

    def summary(self) -> dict[str, object]:
        return {
            "schema": 1,
            "release_id": self.release_id,
            "sha256": self.sha256,
            "file_count": len(self.files),
            "requires_api_min": self.requires_api_min,
        }


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _release_id(value: object) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value)
        or value.endswith(".")
        or PureWindowsPath(value).is_reserved()
    ):
        raise ValueError(f"Invalid Web release ID: {value!r}")
    return value


def _asset_parts(relative: str) -> list[str]:
    parts = relative.split("/")
    if any(
        not part
        or part.endswith((".", " "))
        or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
        or PureWindowsPath(part).is_reserved()
        for part in parts
    ):
        raise ValueError(f"Invalid Web asset path: {relative!r}")
    return parts


def _regular_file(directory: Path, relative: str) -> Path:
    path = directory
    for part in _asset_parts(relative):
        path /= part
        if _is_link(path):
            raise ValueError(f"Web bundle contains a link: {relative}")
    if not path.is_file():
        raise ValueError(f"Web bundle is missing a regular file: {relative}")
    return path


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _version(value: object) -> tuple[int, ...]:
    if type(value) is int and value >= 0:
        return (value,) if value else ()
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value):
        raise ValueError("API contract versions must be nonnegative integers or dotted numbers")
    parts = [int(part) for part in value.split(".")]
    while parts and not parts[-1]:
        parts.pop()
    return tuple(parts)


def _load_manifest(directory: Path) -> _Manifest:
    if _is_link(directory) or not directory.is_dir():
        raise ValueError(f"Invalid Web bundle directory: {directory}")
    raw = _regular_file(directory, _MANIFEST).read_bytes()
    data = json.loads(raw)
    schema = data.get("schema", 1) if isinstance(data, dict) else None
    if type(schema) is not int or schema != 1:
        raise ValueError("Unsupported Web manifest schema")
    files = data.get("dist_files")
    if not isinstance(files, dict) or "index.html" not in files:
        raise ValueError("Web manifest must list index.html in dist_files")
    names = {_MANIFEST.casefold()}
    for relative, digest in files.items():
        _asset_parts(relative)
        if relative.casefold() in names:
            raise ValueError(f"Duplicate Web asset path: {relative}")
        names.add(relative.casefold())
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError(f"Invalid SHA-256 for Web asset: {relative}")
    manifest_hash = hashlib.sha256(raw).hexdigest()
    minimum = data.get("requires_api_min")
    if minimum is not None:
        _version(minimum)
    return _Manifest(
        _release_id(data.get("release_id", manifest_hash)),
        raw,
        manifest_hash,
        files,
        minimum,
    )


def _verify_files(directory: Path, manifest: _Manifest) -> None:
    for relative, digest in manifest.files.items():
        if _sha256(_regular_file(directory, relative)) != digest.lower():
            raise ValueError(f"SHA-256 mismatch for Web asset: {relative}")


def _stage(bundle: Path, releases: Path, manifest: _Manifest, retain_from: Path | None) -> None:
    destination = releases / manifest.release_id
    if destination.exists() or _is_link(destination):
        if _load_manifest(destination).sha256 != manifest.sha256:
            raise ValueError(
                f"Web release ID already has a different manifest: {manifest.release_id}"
            )
        _verify_files(bundle, manifest)
        _verify_files(destination, manifest)
        if retain_from is not None:
            _retain_assets(retain_from, destination)
        return

    with tempfile.TemporaryDirectory(prefix=".stage-", dir=releases) as work:
        staged = Path(work) / "bundle"
        staged.mkdir()
        for relative in manifest.files:
            source = _regular_file(bundle, relative)
            target = staged / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        _verify_files(staged, manifest)
        (staged / _MANIFEST).write_bytes(manifest.raw)
        if retain_from is not None:
            _retain_assets(retain_from, staged)
        os.replace(staged, destination)


def _retain_assets(source: Path, destination: Path) -> None:
    assets = source / "assets"
    if _is_link(assets):
        raise ValueError(f"Unexpected link in Web release: {assets}")
    if not assets.is_dir():
        return
    additions = []
    for directory, dirs, files in assets.walk():
        dirs[:] = [name for name in dirs if not _is_link(directory / name)]
        for name in files:
            if not _HASHED_ASSET.search(name):
                continue
            relative = (directory / name).relative_to(source).as_posix()
            old = _regular_file(source, relative)
            new = destination / relative
            if new.exists() or _is_link(new):
                if _sha256(old) != _sha256(_regular_file(destination, relative)):
                    raise ValueError(f"Conflicting content at hashed Web asset path: {relative}")
            else:
                additions.append((old, new))
    if additions:
        with tempfile.TemporaryDirectory(prefix=".assets-", dir=destination.parent) as work:
            staged = Path(work) / "asset"
            for old, new in additions:
                target_dir = destination
                for part in new.parent.relative_to(destination).parts:
                    target_dir /= part
                    if _is_link(target_dir):
                        raise ValueError(f"Unexpected link in Web release: {target_dir}")
                    target_dir.mkdir(exist_ok=True)
                shutil.copyfile(old, staged)
                os.replace(staged, new)


@contextmanager
def _release_lock(root: Path, *, read_only: bool = False) -> Iterator[None]:
    try:
        lock_file = (root / ".release.lock").open("rb" if read_only else "a+b")
    except FileNotFoundError:
        if not read_only:
            raise
        yield
        return
    with lock_file as lock:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        yield  # Closing the descriptor releases the lock, including on process exit.


def _link_id(root: Path, name: str) -> str | None:
    path = root / name
    if not path.is_symlink():
        if path.exists() or path.is_junction():
            raise ValueError(f"Expected a Web release link: {path}")
        return None
    target = path.readlink()
    if len(target.parts) != 2 or target.parts[0] != "releases":
        raise ValueError(f"Invalid Web release link: {path}")
    return _release_id(target.name)


def _read_pointers(root: Path) -> tuple[str | None, str | None]:
    try:
        data = json.loads((root / _POINTER).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _link_id(root, "current"), _link_id(root, "previous")
    if not isinstance(data, dict) or set(data) != {"current", "previous"}:
        raise ValueError("Invalid Web release pointer")
    current, previous = data["current"], data["previous"]
    return (
        _release_id(current) if current is not None else None,
        _release_id(previous) if previous is not None else None,
    )


def _try_switch_links(
    root: Path, current: str, previous: str | None, old_previous: str | None
) -> bool:
    """Return False when this filesystem cannot publish directory links."""
    with tempfile.TemporaryDirectory(prefix=".links-", dir=root) as work:
        pending = Path(work)
        targets = {"current": current, "previous": previous, "restore": old_previous}
        try:
            for name, release in targets.items():
                if release is not None:
                    (pending / name).symlink_to(
                        Path("releases") / release, target_is_directory=True
                    )
        except NotImplementedError:
            return False
        except OSError as exc:
            if exc.errno in _LINK_UNAVAILABLE or getattr(exc, "winerror", None) == 1314:
                return False
            raise

        previous_changed = False
        try:
            if previous is not None:
                os.replace(pending / "previous", root / "previous")
                previous_changed = True
            os.replace(pending / "current", root / "current")
        except OSError as exc:
            if previous_changed:
                if old_previous is None:
                    (root / "previous").unlink()
                else:
                    os.replace(pending / "restore", root / "previous")
            if os.name == "nt" and getattr(exc, "winerror", None) in {5, 183}:
                return False
            raise
    return True


def _switch_directories(root: Path, current: str, previous: str | None) -> None:
    """Prepare directory mirrors, then commit both IDs in one pointer replacement."""
    pointers = {"current": current, "previous": previous}
    with tempfile.TemporaryDirectory(prefix=".switch-", dir=root) as work:
        pending = Path(work)
        for name, release in pointers.items():
            if release is not None:
                shutil.copytree(root / "releases" / release, pending / name)
        moved = []
        installed = []
        try:
            for name, release in pointers.items():
                destination = root / name
                backup = pending / f"old-{name}"
                if destination.exists() or _is_link(destination):
                    os.replace(destination, backup)
                    moved.append((backup, destination))
                if release is not None:
                    os.replace(pending / name, destination)
                    installed.append((destination, pending / name))
            write_atomic_json(root / _POINTER, pointers)
        except OSError:
            for destination, staged in reversed(installed):
                os.replace(destination, staged)
            for backup, destination in reversed(moved):
                os.replace(backup, destination)
            raise


def _mirrors_match(root: Path, current: str, previous: str | None) -> bool:
    for name, release in (("current", current), ("previous", previous)):
        mirror = root / name
        if _is_link(mirror):
            return False
        if release is None:
            if mirror.exists():
                return False
            continue
        try:
            actual = (mirror / _MANIFEST).read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            return False
        if actual != (root / "releases" / release / _MANIFEST).read_bytes():
            return False
    return True


def _switch(root: Path, current: str, previous: str | None, old_previous: str | None) -> None:
    pointer = root / _POINTER
    if not pointer.exists():
        if _try_switch_links(root, current, previous, old_previous):
            return
        # Record the prior snapshot before touching directory mirrors. The pointer
        # remains authoritative if a process exits between the directory renames.
        write_atomic_json(pointer, {"current": previous, "previous": old_previous})
    _switch_directories(root, current, previous)


def stage_and_switch(
    bundle_dir: _Path, web_root: _Path, api_contract: _ApiVersion | None = None
) -> ActiveRelease:
    """Publish a verified bundle and keep the former active release for rollback.

    The manifest uses schema 1's dist_files map. Its optional release_id defaults
    to the manifest SHA-256. A declared API minimum requires a known contract.
    """
    bundle = Path(bundle_dir)
    manifest = _load_manifest(bundle)
    if manifest.requires_api_min is not None and (
        api_contract is None or _version(api_contract) < _version(manifest.requires_api_min)
    ):
        raise ValueError(f"Web bundle requires API contract >= {manifest.requires_api_min}")

    root = Path(web_root)
    root.mkdir(parents=True, exist_ok=True)
    with _release_lock(root):
        current, previous = _read_pointers(root)
        releases = root / "releases"
        releases.mkdir(exist_ok=True)
        retain_from = (
            releases / current if current is not None and current != manifest.release_id else None
        )
        _stage(bundle, releases, manifest, retain_from)
        if current == manifest.release_id:
            # Rebuild Windows directory mirrors if a prior publication was interrupted.
            if (root / _POINTER).exists() and not _mirrors_match(root, current, previous):
                _switch_directories(root, current, previous)
            return ActiveRelease(current=current, previous=previous, manifest=manifest.summary())
        _switch(root, manifest.release_id, current, previous)
        return ActiveRelease(
            current=manifest.release_id, previous=current, manifest=manifest.summary()
        )


def rollback(web_root: _Path) -> ActiveRelease:
    """Activate the previous release and retain the outgoing one for reversal."""
    root = Path(web_root)
    if not root.is_dir():
        raise ValueError("No previous Web release")
    with _release_lock(root):
        current, previous = _read_pointers(root)
        if current is None or previous is None:
            raise ValueError("No previous Web release")
        releases = root / "releases"
        destination = releases / previous
        manifest = _load_manifest(destination)
        if manifest.release_id != previous:
            raise ValueError(f"Web manifest does not match release ID: {previous}")
        _verify_files(destination, manifest)
        _retain_assets(releases / current, destination)
        _switch(root, previous, current, previous)
        return ActiveRelease(current=previous, previous=current, manifest=manifest.summary())


def read_active_release(web_root: _Path) -> ActiveRelease:
    """Return current and previous IDs and the active manifest summary.

    On filesystems without usable directory links, current.json is authoritative.
    Readers that require an uninterrupted path can use releases/<current>.
    """
    root = Path(web_root)
    current = previous = None
    manifest = None
    if root.is_dir():
        with _release_lock(root, read_only=True):
            current, previous = _read_pointers(root)
            if current is not None:
                active = _load_manifest(root / "releases" / current)
                if active.release_id != current:
                    raise ValueError(f"Web manifest does not match release ID: {current}")
                manifest = active.summary()
    return ActiveRelease(current=current, previous=previous, manifest=manifest)
