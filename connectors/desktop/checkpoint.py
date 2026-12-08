"""Read only the file explicitly selected on this device, not a path sent by a server."""

import hashlib
import os
import stat
from pathlib import Path


async def verify_copy(http, activity_id: str, file: Path) -> bool:
    if not activity_id.isascii() or not activity_id.replace("_", "").isalnum():
        raise ValueError("活动编号无效")
    base = f"/v1/desktop/companion/checkpoints/{activity_id}"
    response = await http.post(f"{base}/challenge")
    response.raise_for_status()
    asked = response.json()
    checksum = None
    if file.name == asked["file"] and file.is_file() and not file.is_symlink():
        try:
            with file.open("rb") as stream:
                info = os.fstat(stream.fileno())
                if stat.S_ISREG(info.st_mode) and info.st_size <= 8192:
                    data = stream.read(8193)
                    if len(data) <= 8192:
                        checksum = hashlib.sha256(data).hexdigest()
        except OSError:
            pass
    response = await http.post(
        f"{base}/verify",
        json={
            "step": asked["step"],
            "challenge": asked["challenge"],
            "file": file.name,
            "sha256": checksum,
        },
    )
    response.raise_for_status()
    return response.json()["matched"] is True
