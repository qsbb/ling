"""The local OneBot endpoint never replaces another deployment's socket."""

import asyncio
import hashlib
import hmac
import socket
import stat
import struct
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from ling.capabilities import onebot_ipc_wire as wire
from ling.config import Settings


@pytest.fixture
def settings():
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ipc-") as d:
        yield Settings(data_dir=Path(d), root_key="ipc-test")


def test_owner_rejects_unsafe_path_and_unrelated_stale_endpoint(settings):
    own = wire.Owner(settings)
    try:
        path = own.acquire()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(path))
            path.chmod(0o600)
            sock.listen()
            assert wire.endpoint(settings) == path
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            own.release()
            try:
                with pytest.raises(wire.Rejected):
                    own.acquire()
            finally:
                own.release()
            assert path.is_socket()

        other = wire.Owner(replace(settings, root_key="wrong"))
        try:
            with pytest.raises(wire.Rejected):
                other.acquire()
        finally:
            other.release()
        assert path.is_socket()
        assert own.acquire() == path and not path.exists()
        own.release()
        path.symlink_to(path.with_suffix(".lock"))
        with pytest.raises(wire.Rejected):
            own.acquire()
        assert path.is_symlink()
        path.unlink()
        path.parent.chmod(0o755)
        with pytest.raises(wire.Rejected):
            wire.endpoint(settings, create=True)
    finally:
        own.release()


async def test_frame_checks_bound_and_authentication_before_decode(settings):
    key = wire.secret(settings, "authentication")
    payload = b'{"op":"inspect"}'
    header = struct.pack("!I", len(payload))
    signature = hmac.digest(key, payload, hashlib.sha256)
    reader = asyncio.StreamReader()
    reader.feed_data(header + signature + payload)
    assert await wire.read(reader, key=key) == {"op": "inspect"}
    reader.feed_data(header + signature + payload.replace(b"inspect", b"publish"))
    with pytest.raises(wire.Rejected):
        await wire.read(reader, key=key)
    # Reject the prefix alone. A receiver that waits for a body would hang here.
    reader.feed_data(struct.pack("!I", wire.CONTROL + 1))
    async with asyncio.timeout(1):
        with pytest.raises(wire.Rejected):
            await wire.read(reader, key=key)


def test_handshake_and_deadline_reject_incompatible_versions():
    identity = wire.identity("a" * 64)
    wire.verify_identity(identity)
    for field in ("version", "protocol", "boot", "nonce"):
        with pytest.raises(wire.Rejected):
            wire.verify_identity(identity | {field: "bad"})
    assert 0 < wire.remaining(wire.deadline_after(1000)) <= wire.LIFETIME
    with pytest.raises(wire.Rejected):
        wire.remaining(wire.deadline_after(-1))
