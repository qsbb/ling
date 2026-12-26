"""Optional, device-only snapshots for an explicitly selected project.

The local operator selects every path. Neither a version number nor a server message
can open an application, change the source or replace an existing file.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from connectors.desktop.computer_files import Identity, Selection, Snapshot
from connectors.desktop.computer_surface import ref, signature
from ling.contracts import computer_use as c

INDEX = "versions.sqlite3"
APPLICATION_ID = int.from_bytes(b"LCUV", "big")
KINDS = {"source": "起始原件", "change": "本机另选，作者未知", "export": "验收时的导出"}


@dataclass(frozen=True, slots=True)
class Version:
    number: int
    base: int | None
    kind: str
    created: str
    size: int
    separate: bool


def _fingerprint(version: Snapshot) -> str:
    return signature(version.identity.volume, version.identity.file, version.modified)


def _contents(file: Selection, expected: Snapshot) -> bytes:
    meta = file.metadata()
    if not meta or meta.st_size > c.MAX_BYTES:
        raise ValueError("没有可用的本机版本，或超过单个版本的大小限制")
    with file.open() as (source, current):
        if current != expected or current.size > c.MAX_BYTES:
            raise ValueError("所选版本已变化")
        data = source.read(c.MAX_BYTES + 1)
        if len(data) != current.size or hashlib.sha256(data).digest() != current.digest:
            raise ValueError("内容已变化")
        return data


class Project:
    """One durable append-only collection. The default branch only advances from its head."""

    def __init__(self, root: Path, *, create: bool = False):
        # Validate ancestors before creating anything. A new project never takes over
        # an existing populated directory or a generic SQLite database.
        Selection(root)
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        self.root = root
        self.db = Selection(root / INDEX)
        fresh = self.db.metadata() is None
        if fresh:
            if not create or any(root.iterdir()):
                raise ValueError("请选择新的版本目录或已有项目")
            os.close(os.open(self.db.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        self.identity = self._identity()
        with self._connection(write=fresh) as db:
            if fresh:
                db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                db.execute("PRAGMA user_version = 1")
                db.execute("CREATE TABLE project (id TEXT PRIMARY KEY, head INTEGER)")
                db.execute(
                    "CREATE TABLE versions ("
                    "number INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, "
                    "base INTEGER REFERENCES versions(number), kind TEXT NOT NULL, "
                    "created TEXT NOT NULL, separate INTEGER NOT NULL, "
                    "fingerprint TEXT NOT NULL, digest BLOB NOT NULL, data BLOB NOT NULL)"
                )
                db.execute("INSERT INTO project VALUES (?, NULL)", (ref(),))
            row = db.execute("SELECT id FROM project").fetchall()
            if len(row) != 1 or not re.fullmatch("[a-f0-9]{32}", str(row[0][0])):
                raise ValueError("无法确认本机项目")
            self.id: str = row[0][0]

    def _identity(self) -> Identity:
        meta = self.db.metadata()
        if not meta:
            raise ValueError("本机版本库不可用")
        for suffix in ("-journal", "-wal", "-shm"):
            Selection(self.root / (INDEX + suffix)).metadata()
        return Identity.of(meta)

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self._identity() != self.identity:
            raise ValueError("本机版本库已替换")
        mode = "rw" if write else "ro"
        uri = self.db.path.as_uri() + "?mode=" + mode
        try:
            with closing(sqlite3.connect(uri, uri=True)) as db, db:
                db.execute("PRAGMA trusted_schema = OFF")
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if (not write or hasattr(self, "id")) and (
                    db.execute("PRAGMA application_id").fetchone() != (APPLICATION_ID,)
                    or db.execute("PRAGMA user_version").fetchone() != (1,)
                ):
                    raise ValueError("无法识别本机版本库或版本过新")
                if hasattr(self, "id") and db.execute("SELECT id FROM project").fetchall() != [
                    (self.id,)
                ]:
                    raise ValueError("本机项目已变化")
                yield db
                if self._identity() != self.identity:
                    raise ValueError("本机版本库已替换")
        except sqlite3.Error as exc:
            raise ValueError("无法读写本机版本库") from exc

    def outside(self, selection: Selection) -> None:
        if selection.path.is_relative_to(self.root) or selection.parent == self.db.parent:
            raise ValueError("原件、工作副本和输出请放在版本库外")

    @staticmethod
    def _head(db) -> int | None:
        return db.execute("SELECT head FROM project").fetchone()[0]

    def list_versions(self) -> tuple[int | None, list[Version]]:
        with self._connection() as db:
            result = db.execute(
                "SELECT number, base, kind, created, length(data), separate FROM versions ORDER BY number"
            )
            versions = [Version(*row) for row in result]
            if any(item.kind not in KINDS for item in versions):
                raise ValueError("无法识别本机版本记录")
            return self._head(db), versions

    @staticmethod
    def _read(db, number: int) -> tuple[bytes, str]:
        if type(number) is not int or not 0 < number <= 2**63 - 1:
            raise ValueError("版本号无效")
        row = db.execute(
            "SELECT data, digest, fingerprint FROM versions WHERE number=? AND length(data)<=?",
            (number, c.MAX_BYTES),
        ).fetchone()
        if not row or not isinstance(row[0], bytes) or hashlib.sha256(row[0]).digest() != row[1]:
            raise ValueError("找不到完整的本机版本")
        return row[0], row[2]

    def _append(
        self, db, base: int | None, kind: str, token: str, version: Snapshot, data: bytes
    ) -> tuple[int, bool]:
        # An acknowledgement can be lost. Re-observing a saved version must not create a new one.
        old = db.execute(
            "SELECT number, base, kind, separate FROM versions WHERE token=?", (token,)
        ).fetchone()
        if old:
            if old[1:3] != (base, kind) or self._read(db, old[0]) != (data, _fingerprint(version)):
                raise ValueError("旧编号已绑定其他内容")
            return old[0], bool(old[3])
        separate = base != self._head(db)
        created = datetime.now(UTC).isoformat()
        result = db.execute(
            "INSERT INTO versions (token, base, kind, created, separate, fingerprint, digest, data)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (token, base, kind, created, separate, _fingerprint(version), version.digest, data),
        )
        number = result.lastrowid
        if not number or self._read(db, number)[0] != data:
            raise ValueError("未能读回版本")
        if not separate:
            updated = db.execute("UPDATE project SET head=? WHERE head IS ?", (number, base))
            if updated.rowcount != 1:
                raise ValueError("本机当前版本已变化")
        return number, separate

    def start(self, source: Selection, expected: Snapshot, *, base: int | None = None) -> int:
        """Unchanged original by default. Explicit selection can rebind a byte-identical copy."""
        self.outside(source)
        data = _contents(source, expected)
        with self._connection(write=True) as db:
            head = self._head(db)
            if head is None and base is None:
                return self._append(db, None, "source", ref(), expected, data)[0]
            number = head if base is None else base
            if number is None:
                raise ValueError("缺少起始版本")
            saved, identity = self._read(db, number)
            if saved != data or (base is None and identity != _fingerprint(expected)):
                raise ValueError("原件与起始版不符，请核对另选的版本或登记本机变化")
            return number

    def compare(self, number: int, source: Selection) -> str:
        self.outside(source)
        with self._connection() as db:
            data, identity = self._read(db, number)
        seen = source.snapshot()
        if _contents(source, seen) != data:
            return "changed"
        return "same" if identity == _fingerprint(seen) else "same_content"

    def record_change(self, base: int, source: Selection) -> tuple[int, bool]:
        self.outside(source)
        seen = source.snapshot()
        data = _contents(source, seen)
        with self._connection(write=True) as db:
            self._read(db, base)
            return self._append(db, base, "change", ref(), seen, data)

    def save(
        self, base: int, original: Snapshot, target: Selection, approved: Snapshot, token: str
    ) -> tuple[int, bool]:
        self.outside(target)
        data = _contents(target, approved)
        with self._connection(write=True) as db:
            saved, _ = self._read(db, base)
            if hashlib.sha256(saved).digest() != original.digest:
                raise ValueError("无法核对原件版本")
            return self._append(db, base, "export", token, approved, data)

    def restore(self, number: int, target: Selection) -> None:
        self.outside(target)
        with self._connection() as db:
            data, _ = self._read(db, number)
        if target.metadata() is not None:
            raise FileExistsError("恢复需要新文件")
        with target.create() as dest:
            dest.write(data)
        saved = target.snapshot()
        if saved.size != len(data) or saved.digest != hashlib.sha256(data).digest():
            raise ValueError("无法核对恢复后的副本")
