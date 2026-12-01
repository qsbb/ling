"""Persist updater component pointers independently of deployment configuration."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict

Component = Literal["web", "backend"]


class ComponentState(TypedDict):
    component: Component
    active_digest: str
    previous_digest: str | None
    updated_at: str


def write_atomic_json(path: Path, data: Mapping[str, object]) -> None:
    """Replace a JSON file with a flushed snapshot from the same directory."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            delete=False,
            prefix=f".{path.name}.",
            suffix=".tmp",
        ) as stream:
            temporary = Path(stream.name)
            json.dump(dict(data), stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _validate_fields(active_digest: str, previous_digest: str | None, updated_at: str) -> None:
    if not isinstance(active_digest, str) or not active_digest.strip():
        raise ValueError("active_digest must be a nonempty string")
    if previous_digest is not None and (
        not isinstance(previous_digest, str) or not previous_digest.strip()
    ):
        raise ValueError("previous_digest must be a nonempty string or None")
    if not isinstance(updated_at, str) or datetime.fromisoformat(updated_at).utcoffset() is None:
        raise ValueError("updated_at must be an ISO 8601 timestamp with an offset")


class StateStore:
    """Store each complete component snapshot in its own JSON file."""

    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.state_dir = Path(state_dir)

    def _path(self, component: Component) -> Path:
        if component not in ("web", "backend"):
            raise ValueError(f"Unknown updater component: {component!r}")
        return self.state_dir / f"{component}.json"

    def read(self, component: Component) -> ComponentState | None:
        """Return the snapshot, or None if the component has never been recorded."""
        path = self._path(component)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if (
            not isinstance(data, dict)
            or data.get("component") != component
            or not {"active_digest", "previous_digest", "updated_at"} <= data.keys()
        ):
            raise ValueError(f"Invalid updater state for {component}")
        _validate_fields(data["active_digest"], data["previous_digest"], data["updated_at"])
        return ComponentState(
            component=component,
            active_digest=data["active_digest"],
            previous_digest=data["previous_digest"],
            updated_at=data["updated_at"],
        )

    def write(
        self,
        component: Component,
        active_digest: str,
        previous_digest: str | None = None,
        *,
        updated_at: str | None = None,
    ) -> ComponentState:
        """Publish one component's active and previous digests together."""
        path = self._path(component)
        if updated_at is None:
            updated_at = datetime.now(UTC).isoformat()
        _validate_fields(active_digest, previous_digest, updated_at)
        data = ComponentState(
            component=component,
            active_digest=active_digest,
            previous_digest=previous_digest,
            updated_at=updated_at,
        )
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_atomic_json(path, data)
        if os.name == "posix":
            directory = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return data
