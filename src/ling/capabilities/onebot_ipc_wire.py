"""Authenticated local OneBot RPC. One exchange per socket and no durable message queue."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import secrets
import stat
import struct
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path

from ling import __version__
from ling.config import Settings
from ling.infra.security import load_signing_root_key
from ling.ports.channel import ChannelError

VERSION = "ling.onebot.local.v1"
CONTROL = 8192
MAX_FRAME = 12 * 1024 * 1024  # 8 MiB audio, Base64 overhead, metadata
MAX_RESPONSE = 256 * 1024
LIFETIME = 30.0
HANDSHAKE = 2.0

# The session writer checks this again after any await (rendering, media, queueing).
dispatch_guard: ContextVar[tuple[str, float] | None] = ContextVar(
    "onebot_dispatch_guard", default=None
)
before_write: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar(
    "onebot_before_write", default=None
)


class WriteBlocked(ChannelError):
    """Authorization was withdrawn before writing this frame."""


class Rejected(Exception):
    """A local protocol or routing failure. No caller-controlled detail."""


def require(condition: object) -> None:
    if not condition:
        raise Rejected


def _encode(data: object) -> bytes:
    return json.dumps(data, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()


def secret(settings: Settings, purpose: str) -> bytes:
    return hmac.digest(load_signing_root_key(settings), f"{VERSION}/{purpose}".encode(), "sha256")


def proof(key: bytes, *args: object) -> str:
    return hmac.digest(key, _encode(args), "sha256").hex()


def endpoint(settings: Settings, *, create: bool = False) -> Path:
    root = settings.data_dir
    directory = root / "run"
    path = directory / "onebot.sock"
    require(os.name == "posix" and root.is_absolute() and len(os.fsencode(path)) <= 103)
    owner = os.geteuid()
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root_info = root.lstat()
    require(stat.S_ISDIR(root_info.st_mode) and root_info.st_uid == owner)
    require(not root_info.st_mode & stat.S_IWOTH)
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == owner and not info.st_mode & 0o077)
    if not create:
        validate_socket(path)
    return path


def validate_socket(path: Path) -> os.stat_result:
    info = path.lstat()
    require(
        stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
    )
    return info


class Owner:
    """Do not unlink an active endpoint or another process's replacement."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.inode: int | None = None
        self.fd: int | None = None

    def acquire(self) -> Path:
        import fcntl
        import socket

        path = endpoint(self.settings, create=True)
        lock = path.with_suffix(".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.fd = fd
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077
        )
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = proof(secret(self.settings, "owner"), self.settings.actor_id).encode()
        if os.path.lexists(path):
            stale = validate_socket(path)
            require(os.read(fd, 128) == marker)
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.1)
                try:
                    probe.connect(os.fspath(path))
                except ConnectionRefusedError:
                    require(validate_socket(path).st_ino == stale.st_ino)
                    path.unlink()
                else:
                    raise Rejected
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, marker)
        self.path = path
        return path

    def release(self) -> None:
        if self.inode is not None:
            with contextlib.suppress(OSError, Rejected):
                if validate_socket(self.path).st_ino == self.inode:
                    self.path.unlink()
            self.inode = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


async def write(
    writer: asyncio.StreamWriter, obj: dict, *, limit: int = CONTROL, key: bytes = b""
) -> None:
    data = _encode(obj)
    require(0 < len(data) <= limit)
    writer.write(struct.pack("!I", len(data)))
    if key:
        writer.write(hmac.digest(key, data, "sha256"))
    writer.write(data)
    await writer.drain()


async def read(reader: asyncio.StreamReader, *, limit: int = CONTROL, key: bytes = b"") -> dict:
    (size,) = struct.unpack("!I", await reader.readexactly(4))
    require(0 < size <= limit)
    signature = await reader.readexactly(32) if key else None
    data = await reader.readexactly(size)
    if signature is not None:
        require(hmac.compare_digest(signature, hmac.digest(key, data, "sha256")))
    obj = json.loads(data)
    require(isinstance(obj, dict))
    return obj


def identity(app_id: str) -> dict[str, str]:
    return {
        "protocol": VERSION,
        "version": __version__,
        "boot": app_id,
        "nonce": secrets.token_hex(32),
    }


def verify_identity(peer: dict) -> None:
    require(peer.get("protocol") == VERSION and peer.get("version") == __version__)
    for k in ("boot", "nonce"):
        require(type(peer.get(k)) is str and len(peer[k]) == 64)


async def authenticate(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    boot: str,
    key: bytes,
    server: bool,
) -> tuple[str, bytes]:
    """Exchange and prove both random challenges before accepting a business frame."""
    async with asyncio.timeout(HANDSHAKE):
        if server:
            remote = await read(reader)
            verify_identity(remote)
            local = identity(boot)
            await write(writer, {"peer": local, "proof": proof(key, "server", remote, local)})
            signature = (await read(reader)).get("proof")
            require(
                type(signature) is str
                and hmac.compare_digest(signature, proof(key, "worker", remote, local))
            )
            return remote["boot"], bytes.fromhex(proof(key, "exchange", remote, local))
        local = identity(boot)
        await write(writer, local)
        frame = await read(reader)
        remote, signature = frame["peer"], frame.get("proof")
        require(isinstance(remote, dict))
        verify_identity(remote)
        require(
            type(signature) is str
            and hmac.compare_digest(signature, proof(key, "server", local, remote))
        )
        await write(writer, {"proof": proof(key, "worker", local, remote)})
        return remote["boot"], bytes.fromhex(proof(key, "exchange", local, remote))


def deadline_after(seconds: float) -> float:
    return time.monotonic() + min(seconds, LIFETIME)


def remaining(deadline: float) -> float:
    timeout = deadline - time.monotonic()
    require(0 < timeout <= LIFETIME)
    return timeout
