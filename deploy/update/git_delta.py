"""Incremental writes to an independent, restorable dump or tar on CoW storage."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import BinaryIO

BLOCK = 65536


def clone(previous: Path, output: Path) -> bool:
    if previous.is_symlink() or not previous.is_file():
        return False
    try:
        subprocess.run(
            [
                "cp",
                "-c" if sys.platform == "darwin" else "--reflink=always",
                str(previous.resolve()),
                str(output),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        output.unlink(missing_ok=True)
        return False
    return True


def store(src: BinaryIO, previous: Path, destination: Path) -> int:
    """Compare to the fresh stream after stopping writers. Never trust timestamps."""
    reused = 0
    received = hashlib.sha256()
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        output = Path(tmp) / "archive"
        if not clone(previous, output):
            with output.open("xb") as full:
                shutil.copyfileobj(src, full)
        else:
            with output.open("r+b") as stream:
                while data := src.read(BLOCK):
                    received.update(data)
                    offset = stream.tell()
                    if data == stream.read(len(data)):
                        reused += len(data)
                    else:
                        stream.seek(offset)
                        stream.write(data)
                stream.truncate()
                stream.seek(0)
                stored = hashlib.sha256()
                while part := stream.read(BLOCK):
                    stored.update(part)
                if stored.digest() != received.digest():
                    raise ValueError("inconsistent incremental archive")
        output.chmod(0o600)
        os.replace(output, destination)
    return reused


if __name__ == "__main__":
    store(sys.stdin.buffer, Path(sys.argv[1]), Path(sys.argv[2]))
