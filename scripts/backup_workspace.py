"""PostgreSQL 转储与 data_dir 本地 JSON 账本的一体化备份、校验、恢复与清理工具。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "manifest.json"
BACKUP_SCHEMA_VERSION = 1
_CHUNK_SIZE = 65536


class BackupVerificationError(ValueError):
    """备份校验未通过时抛出的异常（fail-closed 恢复保护）。"""

    def __init__(self, message: str, result: BackupVerificationResult) -> None:
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class BackupVerificationResult:
    ok: bool
    checked_files: int
    mismatched: list[str]
    missing: list[str]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    tmp_path = Path(tmp_name)
    try:
        with src.open("rb") as reader, os.fdopen(fd, "wb") as writer:
            while chunk := reader.read(_CHUNK_SIZE):
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(tmp_path, dst)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _is_safe_rel_path(rel_path: str) -> bool:
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return False
    parts = Path(rel_path).parts
    return all(part not in ("", ".", "..") for part in parts)


def _iter_data_json_files(data_dir: Path) -> list[Path]:
    if not data_dir.exists():
        return []
    files: list[Path] = []
    for path in sorted(data_dir.rglob("*.json")):
        if not path.is_file():
            continue
        if path.name.startswith("."):
            continue
        files.append(path)
    return files


def create_backup(
    data_dir: Path,
    backups_root: Path,
    *,
    pg_dump_file: Path | None = None,
    timestamp: str | None = None,
) -> Path:
    """将 ``data_dir`` 中的 JSON 状态文件与可选 PG 转储打包为带 SHA-256 清单的备份目录。"""
    data_dir = Path(data_dir)
    backups_root = Path(backups_root)
    if pg_dump_file is not None:
        pg_dump_file = Path(pg_dump_file)
        if not pg_dump_file.is_file():
            raise FileNotFoundError(f"pg_dump_file not found: {pg_dump_file}")

    created_at = datetime.now(UTC)
    stamp = timestamp or created_at.strftime("%Y%m%dT%H%M%SZ")
    backups_root.mkdir(parents=True, exist_ok=True)

    backup_dir = backups_root / f"backup-{stamp}"
    suffix = 1
    while backup_dir.exists():
        backup_dir = backups_root / f"backup-{stamp}-{suffix}"
        suffix += 1
    backup_dir.mkdir(parents=True, exist_ok=False)

    files_manifest: dict[str, dict[str, Any]] = {}
    for src in _iter_data_json_files(data_dir):
        rel_data = src.relative_to(data_dir).as_posix()
        rel_bundle = f"data/{rel_data}"
        dst = backup_dir / rel_bundle
        _atomic_copy_file(src, dst)
        files_manifest[rel_bundle] = {
            "sha256": _sha256_file(dst),
            "size": dst.stat().st_size,
        }

    pg_rel_path: str | None = None
    if pg_dump_file is not None:
        pg_rel_path = f"pg/{pg_dump_file.name}"
        dst_pg = backup_dir / pg_rel_path
        _atomic_copy_file(pg_dump_file, dst_pg)
        files_manifest[pg_rel_path] = {
            "sha256": _sha256_file(dst_pg),
            "size": dst_pg.stat().st_size,
        }

    manifest = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "created_at": created_at.isoformat(),
        "data_dir": str(data_dir),
        "pg_dump": pg_rel_path,
        "files": files_manifest,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(backup_dir / MANIFEST_FILENAME, manifest_bytes)
    return backup_dir


def verify_backup(backup_dir: Path) -> BackupVerificationResult:
    """重新计算备份目录中每个文件的 SHA-256 并与 ``manifest.json`` 逐一比对。"""
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return BackupVerificationResult(
            ok=False,
            checked_files=0,
            mismatched=[],
            missing=[MANIFEST_FILENAME],
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return BackupVerificationResult(
            ok=False,
            checked_files=0,
            mismatched=[MANIFEST_FILENAME],
            missing=[],
        )

    if not isinstance(manifest, Mapping) or not isinstance(manifest.get("files"), Mapping):
        return BackupVerificationResult(
            ok=False,
            checked_files=0,
            mismatched=[MANIFEST_FILENAME],
            missing=[],
        )

    files_entry: Mapping[str, Any] = manifest["files"]
    mismatched: list[str] = []
    missing: list[str] = []
    checked = 0

    for rel_path, meta in files_entry.items():
        if not isinstance(rel_path, str) or not _is_safe_rel_path(rel_path) or not isinstance(meta, Mapping):
            mismatched.append(str(rel_path))
            continue
        expected_sha = meta.get("sha256")
        if not isinstance(expected_sha, str):
            mismatched.append(rel_path)
            continue

        file_path = backup_dir / rel_path
        if not file_path.is_file():
            missing.append(rel_path)
            continue

        checked += 1
        actual_sha = _sha256_file(file_path)
        expected_size = meta.get("size")
        size_ok = expected_size is None or file_path.stat().st_size == expected_size
        if actual_sha != expected_sha or not size_ok:
            mismatched.append(rel_path)

    return BackupVerificationResult(
        ok=(len(mismatched) == 0 and len(missing) == 0),
        checked_files=checked,
        mismatched=sorted(mismatched),
        missing=sorted(missing),
    )


def restore_backup(
    backup_dir: Path,
    target_data_dir: Path,
    *,
    target_pg_dump_path: Path | None = None,
) -> BackupVerificationResult:
    """先执行完整性校验（失败即拒绝恢复），校验通过后原子恢复到目标目录。"""
    backup_dir = Path(backup_dir)
    target_data_dir = Path(target_data_dir)

    verification = verify_backup(backup_dir)
    if not verification.ok:
        raise BackupVerificationError(
            f"backup verification failed: missing={verification.missing}, mismatched={verification.mismatched}",
            verification,
        )

    manifest = json.loads((backup_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
    files_entry: Mapping[str, Any] = manifest["files"]
    target_data_dir.mkdir(parents=True, exist_ok=True)

    for rel_path in sorted(files_entry):
        src = backup_dir / rel_path
        if rel_path.startswith("data/"):
            rel_target = rel_path[len("data/") :]
            dst = target_data_dir / rel_target
            _atomic_copy_file(src, dst)
        elif rel_path.startswith("pg/") and target_pg_dump_path is not None:
            _atomic_copy_file(src, Path(target_pg_dump_path))

    return verification


def _backup_sort_key(backup_dir: Path) -> tuple[str, str]:
    manifest_path = backup_dir / MANIFEST_FILENAME
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            created_at = manifest.get("created_at")
            if isinstance(created_at, str) and created_at:
                return (created_at, backup_dir.name)
        except (OSError, json.JSONDecodeError):
            pass
    mtime = datetime.fromtimestamp(backup_dir.stat().st_mtime, tz=UTC).isoformat()
    return (mtime, backup_dir.name)


def prune_backups(backups_root: Path, *, keep_count: int = 7) -> list[Path]:
    """按创建时间保留最新 ``keep_count`` 份备份，删除更早的备份目录。"""
    if keep_count < 0:
        raise ValueError("keep_count must be >= 0")
    backups_root = Path(backups_root)
    if not backups_root.exists():
        return []

    candidates = [
        child
        for child in backups_root.iterdir()
        if child.is_dir() and ((child / MANIFEST_FILENAME).is_file() or child.name.startswith("backup-"))
    ]
    candidates.sort(key=_backup_sort_key)

    to_delete = candidates if keep_count == 0 else candidates[:-keep_count]
    deleted: list[Path] = []
    for old_dir in to_delete:
        shutil.rmtree(old_dir)
        deleted.append(old_dir)
    return deleted


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ling workspace backup & restore utility")
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create a verified backup bundle")
    p_create.add_argument("--data-dir", type=Path, required=True)
    p_create.add_argument("--backups-root", type=Path, required=True)
    p_create.add_argument("--pg-dump-file", type=Path, default=None)
    p_create.add_argument("--timestamp", type=str, default=None)

    p_verify = sub.add_parser("verify", help="Verify backup SHA-256 manifest")
    p_verify.add_argument("backup_dir", type=Path)

    p_restore = sub.add_parser("restore", help="Fail-closed restore backup into target data_dir")
    p_restore.add_argument("backup_dir", type=Path)
    p_restore.add_argument("--target-data-dir", type=Path, required=True)
    p_restore.add_argument("--target-pg-dump-path", type=Path, default=None)

    p_prune = sub.add_parser("prune", help="Prune old backups beyond keep-count")
    p_prune.add_argument("--backups-root", type=Path, required=True)
    p_prune.add_argument("--keep-count", type=int, default=7)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "create":
        backup_dir = create_backup(
            args.data_dir,
            args.backups_root,
            pg_dump_file=args.pg_dump_file,
            timestamp=args.timestamp,
        )
        print(json.dumps({"ok": True, "backup_dir": str(backup_dir)}, ensure_ascii=False))
        return 0
    if args.command == "verify":
        result = verify_backup(args.backup_dir)
        print(json.dumps(asdict(result), ensure_ascii=False))
        return 0 if result.ok else 1
    if args.command == "restore":
        try:
            result = restore_backup(
                args.backup_dir,
                args.target_data_dir,
                target_pg_dump_path=args.target_pg_dump_path,
            )
        except BackupVerificationError as exc:
            print(json.dumps({"error": str(exc), **asdict(exc.result)}, ensure_ascii=False), file=sys.stderr)
            return 1
        print(json.dumps(asdict(result), ensure_ascii=False))
        return 0
    if args.command == "prune":
        deleted = prune_backups(args.backups_root, keep_count=args.keep_count)
        print(json.dumps({"ok": True, "deleted": [str(p) for p in deleted]}, ensure_ascii=False))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
