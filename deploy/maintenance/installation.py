"""Locate the effective deployment even while the application and database are down."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

from ling.updates import protocol


def runtime_file(env: Path) -> Path:
    return env.resolve().parent / ".ling-runtime.json"


def read_runtime(env: Path, project: str) -> dict[str, Any]:
    path = runtime_file(env)
    if not os.path.lexists(path):
        return {}
    data = protocol.read_json_file(path)
    if (
        not data
        or data.get("project") != project
        or data.get("env") != str(env.resolve())
        or data.get("layout") not in ("combined", "split")
        or not data.get("files")
        or not isinstance(data["files"], list)
        or any(not isinstance(file, str) or not Path(file).is_absolute() for file in data["files"])
    ):
        raise ValueError("部署记录与实例不一致，请先核对项目、配置文件和布局")
    return data


def save_runtime(env: Path, project: str, files: tuple[Path, ...], **fields: Any) -> None:
    data = dict(
        project=project, env=str(env.resolve()), files=[str(f.resolve()) for f in files], **fields
    )
    protocol.atomic_write_json(runtime_file(env), data, mode=0o600)


def inputs_digest(files: tuple[Path, ...]) -> str:
    digest = hashlib.sha256()
    for path in files:
        digest.update(os.fsencode(path.resolve()) + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
