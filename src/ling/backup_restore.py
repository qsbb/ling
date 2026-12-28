"""Portable Ling snapshots and the filesystem channel used by the backup page."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from zipfile import BadZipFile, ZipFile

FORMAT = "ling-backup/1"
PORTABLE = "ling-backup/2"
SUFFIX = ".ling-backup"
FILES = {"database.dump", "data.tar", "images.tar", "settings.json"}
MAX_MANIFEST_BYTES = 64 * 1024
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}")
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
SERVICES = ("db", "api", "worker")


class BackupError(ValueError):
    pass


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_manifest(bundle: ZipFile) -> dict[str, Any]:
    """Validate the package layout before displaying it or streaming any members."""
    try:
        entry = bundle.getinfo("manifest.json")
        if entry.file_size > MAX_MANIFEST_BYTES:
            raise BackupError("备份清单过大")
        manifest = json.loads(bundle.read(entry))
    except (KeyError, ValueError, BadZipFile, OSError) as exc:
        raise BackupError("无法读取备份清单") from exc
    if not isinstance(manifest, dict) or manifest.get("format") not in (FORMAT, PORTABLE):
        raise BackupError("备份格式不受支持")
    files = manifest.get("files")
    images = manifest.get("images")
    expected_images = set(SERVICES)
    allowed: tuple[set[str], ...] = (FILES, FILES | {"web.tar"})
    if manifest["format"] == PORTABLE:
        source = manifest.get("source")
        layout = manifest.get("layout")
        if source not in ("git", "image", "source") or layout not in ("split", "combined"):
            raise BackupError("备份缺少安装来源或布局")
        if layout == "combined":
            expected_images = {"app", "db", "maintainer"}
        required = FILES | {"deployment.json", "recovery.tar"}
        if source == "git":
            if not re.fullmatch(r"[a-f0-9]{40}", str(manifest.get("commit", ""))):
                raise BackupError("Git 快照缺少完整提交")
            required.add("snapshot.tar")
        elif source == "source":
            required.add("web.tar")
        allowed = (required,)
        try:
            cutoff = datetime.fromisoformat(manifest["data_cutoff_at"])
            created = datetime.fromisoformat(manifest["created_at"])
            if cutoff.tzinfo is None or created.tzinfo is None or cutoff > created:
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise BackupError("备份数据截止时间无效") from exc
    if (
        not isinstance(files, dict)
        or not isinstance(images, dict)
        or set(images) != expected_images
    ):
        raise BackupError("备份清单缺少文件或服务信息")
    if set(files) not in allowed:
        raise BackupError("备份包的文件清单不完整")
    if sorted(bundle.namelist()) != sorted([*files, "manifest.json"]):
        raise BackupError("备份包的文件与清单不一致")
    if not all(isinstance(value, str) and IMAGE_ID.fullmatch(value) for value in images.values()):
        raise BackupError("备份镜像身份无效")
    for name, digest in files.items():
        if not isinstance(digest, str) or not IMAGE_ID.fullmatch(f"sha256:{digest}"):
            raise BackupError(f"文件校验值无效：{name}")
    for field in ("version", "commit", "migration", "created_at"):
        if not isinstance(manifest.get(field), str) or len(manifest[field]) > 128:
            raise BackupError(f"备份清单版本字段无效：{field}")
    return manifest


def archive_identity(manifest: dict[str, Any]) -> str:
    """Hash the frozen member checksums, version, source and timestamps together."""
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def backup_details(path: Path) -> dict[str, Any]:
    try:
        with ZipFile(path) as bundle:
            manifest = read_manifest(bundle)
    except (BadZipFile, OSError, NotImplementedError, RuntimeError) as exc:
        raise BackupError("无法打开备份包") from exc
    return {
        **{key: manifest[key] for key in ("version", "commit", "migration", "created_at")},
        "format": manifest["format"],
        "archive_id": archive_identity(manifest),
        "data_cutoff_at": manifest["data_cutoff_at"] if manifest["format"] == PORTABLE else None,
        "source": manifest["source"] if manifest["format"] == PORTABLE else None,
        "layout": manifest["layout"] if manifest["format"] == PORTABLE else "split",
        "release_image": manifest.get("release_image"),
        "name": path.name,
        "bytes": path.stat().st_size,
    }


def backup_path(directory: Path, name: str) -> Path:
    if not NAME.fullmatch(name) or not name.endswith(SUFFIX):
        raise BackupError("备份文件名无效")
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise BackupError("备份文件不存在")
    return path


def write_channel_json(path: Path, value: dict[str, Any]) -> None:
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o660)
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        finally:
            temporary.unlink(missing_ok=True)


def worker_state(channel: Path) -> dict[str, Any]:
    try:
        info = json.loads((channel / "worker.json").read_bytes())
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError):
        return {}


def worker_available(channel: Path) -> bool:
    try:
        return time.time() - (channel / "worker.json").stat().st_mtime < 15
    except OSError:
        return False


def backup_schedule(channel: Path) -> dict[str, Any]:
    try:
        data = json.loads((channel / "schedule.json").read_text(encoding="utf-8"))
        hour = data.get("hour_utc")
        if type(hour) is int and 0 <= hour <= 23:
            return {"enabled": data.get("enabled") is True, "hour_utc": hour}
    except (OSError, ValueError, AttributeError):
        pass
    return {"enabled": False, "hour_utc": 3}


@contextmanager
def lock_backup_jobs(channel: Path) -> Iterator[None]:
    import fcntl

    path = channel / ".backup-jobs.lock"
    flags = os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o660)
    except FileExistsError:
        # flock permits read-only descriptors on local filesystems. This also lets
        # either the host worker or the API adopt a lock created with a strict umask.
        fd = os.open(path, flags | os.O_RDONLY)
    else:
        os.fchmod(fd, 0o660)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def queue_scheduled_backup(channel: Path, now: datetime) -> None:
    schedule = backup_schedule(channel)
    moment = now.astimezone(UTC)
    if not schedule["enabled"] or moment.hour != schedule["hour_utc"]:
        return
    directory = channel / "jobs"
    job_id = f"scheduled-{moment.date().isoformat()}"
    job = directory / f"{job_id}.json"
    if job.exists():
        return
    for path in directory.glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("status") in {"queued", "running"}:
            return
    write_channel_json(
        job,
        {
            "id": job_id,
            "action": "create",
            "name": None,
            "status": "queued",
        },
    )
