"""跨进程串行化本地 JSON 文件的读改写。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from _thread import LockType
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any
from weakref import WeakValueDictionary

_thread_locks: WeakValueDictionary[Path, LockType] = WeakValueDictionary()
_registry_lock = Lock()


def _thread_lock(path: Path) -> LockType:
    key = path.resolve()
    with _registry_lock:
        lock = _thread_locks.get(key)
        if lock is None:
            lock = Lock()
            _thread_locks[key] = lock
        return lock


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


@contextmanager
def lock_json(path: Path) -> Iterator[None]:
    # 原子替换会换掉目标文件，锁必须放在独立文件上。
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    windows = sys.platform == "win32"
    # Windows 文件锁按秒重试，先在进程内排队可避免本地线程反复抢占。
    with (_thread_lock(lock_path) if windows else nullcontext()), lock_path.open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def as_utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
