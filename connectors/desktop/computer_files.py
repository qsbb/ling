"""Device-only file selections. No peer or model can supply a path to the reader."""

from __future__ import annotations

import contextlib
import ctypes as ct
import hashlib
import os
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from connectors.desktop.computer_surface import signature


def _local(path: Path) -> None:
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise ValueError("请选择本机文件的绝对路径")
    if sys.platform == "win32":
        if (
            len(path.drive) != 2
            or path.drive[1] != ":"
            or any(":" in p or p.endswith((" ", ".")) for p in path.parts[1:])
            or any(
                os.path.isreserved(p) if hasattr(os.path, "isreserved") else Path(p).is_reserved()
                for p in path.parts[1:]
            )
        ):
            raise ValueError("请选择普通本机文件")
        # Only local removable, fixed and RAM drives. Do not read a mapped network share.
        if ct.windll.kernel32.GetDriveTypeW(ct.c_wchar_p(path.anchor)) not in (2, 3, 6):
            raise ValueError("不能使用共享或未知卷")


def _ordinary(meta: os.stat_result, *, folder=False) -> None:
    valid = stat.S_ISDIR(meta.st_mode) if folder else stat.S_ISREG(meta.st_mode)
    attrs = getattr(meta, "st_file_attributes", 0)
    if (
        not valid
        or not meta.st_ino
        or (not folder and meta.st_nlink != 1)
        or attrs
        & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE | 0x40000 | 0x400000)
    ):
        raise ValueError("不能核对链接、占位符或非常规文件")


def _open(path: Path, *, new: bool = False) -> BinaryIO:
    if sys.platform != "win32":
        if new:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            return os.fdopen(fd, "wb")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        return os.fdopen(fd, "rb", buffering=0)

    import msvcrt
    from ctypes import wintypes as wt

    api = ct.WinDLL("kernel32", use_last_error=True)
    create = api.CreateFileW
    create.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    create.restype = wt.HANDLE
    # GENERIC_WRITE + CREATE_NEW or GENERIC_READ + OPEN_EXISTING.
    # FILE_SHARE_READ excludes active writers and replacement during the operation.
    access, disposition = (0x40000000, 1) if new else (0x80000000, 3)
    handle = create(str(path), access, 1, None, disposition, 0x00200000, None)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        final = api.GetFinalPathNameByHandleW
        final.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
        final.restype = wt.DWORD
        size = final(handle, None, 0, 0)
        if not size:
            raise OSError("无法核对实际文件位置")
        buffer = ct.create_unicode_buffer(size)
        if not 0 < final(handle, buffer, size, 0) < size:
            raise OSError("实际文件位置已变化")
        if Path(buffer.value.removeprefix("\\\\?\\")) != path:
            raise ValueError("文件位置已变化")
        fd = msvcrt.open_osfhandle(handle, (os.O_WRONLY if new else os.O_RDONLY) | os.O_BINARY)
    except BaseException:
        api.CloseHandle(wt.HANDLE(handle))
        raise
    return os.fdopen(fd, "wb") if new else os.fdopen(fd, "rb", buffering=0)


@dataclass(frozen=True)
class Identity:
    volume: int
    file: int

    @classmethod
    def of(cls, meta: os.stat_result) -> Identity:
        return cls(meta.st_dev, meta.st_ino)


@dataclass(frozen=True)
class Snapshot:
    identity: Identity
    modified: int
    size: int
    digest: bytes


def _digest(file: BinaryIO) -> bytes:
    file.seek(0)
    digest = hashlib.sha256()
    for chunk in iter(lambda: file.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.digest()


class Selection:
    """Bind even a not-yet-created output to the selected directory's identity."""

    def __init__(self, path: Path):
        _local(path)
        self.path = path
        self.parent = self._parent()
        self.ref = signature((self.parent.volume, self.parent.file), path.name.casefold())

    def _parent(self) -> Identity:
        for part in reversed(self.path.parents):
            _ordinary(part.lstat(), folder=True)
        return Identity.of(self.path.parent.stat())

    def metadata(self) -> os.stat_result | None:
        if self.parent != self._parent():
            raise ValueError("文件夹已更换")
        try:
            meta = self.path.lstat()
        except FileNotFoundError:
            return None
        _ordinary(meta)
        return meta

    @contextlib.contextmanager
    def open(self) -> Iterator[tuple[BinaryIO, Snapshot]]:
        before = self.metadata()
        if before is None:
            raise FileNotFoundError
        with _open(self.path) as file:
            if sys.platform != "win32" and not os.path.samestat(before, os.fstat(file.fileno())):
                raise ValueError("文件已更换")
            identity = Identity.of(before)
            version = Snapshot(identity, before.st_mtime_ns, before.st_size, _digest(file))
            file.seek(0)
            yield file, version
            # On POSIX a writer can change an open file in place. Check the actual
            # content again, including when a writer restores the timestamp.
            if sys.platform != "win32" and _digest(file) != version.digest:
                raise ValueError("读取期间内容已变化")
            after = self.metadata()
            if (
                after is None
                or Identity.of(after) != identity
                or after.st_size != version.size
                or after.st_mtime_ns != version.modified
            ):
                raise ValueError("读取期间版本已变化")

    def snapshot(self) -> Snapshot:
        with self.open() as (_, version):
            return version

    @contextlib.contextmanager
    def create(self) -> Iterator[BinaryIO]:
        """Write only to a fresh, independently bound file in the selected directory."""
        if self.metadata() is not None:
            raise FileExistsError("请选择尚不存在的文件")
        with _open(self.path, new=True) as output:
            first = self.metadata()
            if not first or (
                sys.platform != "win32" and not os.path.samestat(first, os.fstat(output.fileno()))
            ):
                raise ValueError("本机输出位置已变化")
            yield output
            output.flush()
            os.fsync(output.fileno())
            last = self.metadata()
            if not last or Identity.of(first) != Identity.of(last):
                raise ValueError("输出文件已更换")

    def create_copy(self, target: Selection, expected: Snapshot) -> Snapshot:
        """A separate, explicit local operation. Never truncate an existing file."""
        if target.metadata() is not None:
            raise FileExistsError("请选择尚不存在的工作副本")
        with self.open() as (source, version):
            if version != expected:
                raise ValueError("请重新核对起始版本")
            with target.create() as out:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    out.write(chunk)
        result = target.snapshot()
        if result.digest != version.digest or result.identity == version.identity:
            raise ValueError("未能核对工作副本")
        return result
