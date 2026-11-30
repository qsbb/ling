"""Remove subject-owned records from local JSON stores."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from ling.infra.json_store import atomic_write_json, lock_json

logger = logging.getLogger(__name__)

# List fields carry a subject_id in each record. Keyed fields use subject IDs
# as keys. Explicit scopes protect shared records in mixed lists.
_STORES: dict[str, tuple[dict[str, tuple[str, str] | None], tuple[str, ...]]] = {
    "open_loops.json": ({"loops": ("owner", "user")}, ()),
    "relationship_strata.json": ({"symbols": None, "milestones": None}, ("temperatures",)),
    "unsent_drafts.json": ({}, ("drafts",)),
    "living_state.json": ({}, ("subject_moods",)),
    "self_canon.json": ({"entries": ("visibility", "subject_private")}, ()),
    "mention_policies.json": ({}, ()),
}


def _purge_file(
    path: Path,
    subject_id: str,
    list_fields: dict[str, tuple[str, str] | None],
    keyed_fields: tuple[str, ...],
) -> int:
    if not path.exists():
        return 0
    with lock_json(path):
        try:
            payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return 0
        if not isinstance(payload, dict):
            raise ValueError("local state must contain a JSON object")

        removed = 0
        if path.name == "mention_policies.json" and subject_id in payload:
            del payload[subject_id]
            removed += 1
        for field, scope in list_fields.items():
            records = payload.get(field)
            if not isinstance(records, list):
                continue
            kept = []
            for record in records:
                if (
                    isinstance(record, dict)
                    and record.get("subject_id") == subject_id
                    and (scope is None or record.get(scope[0]) == scope[1])
                ):
                    removed += 1
                else:
                    kept.append(record)
            payload[field] = kept
        for field in keyed_fields:
            records = payload.get(field)
            if isinstance(records, dict) and subject_id in records:
                del records[subject_id]
                removed += 1
        if removed:
            atomic_write_json(path, payload)
    return removed


def purge_local_subject_state(data_dir: Path, *, subject_id: str) -> dict[str, int]:
    """Return removal counts by file. Each file is replaced under its writer's lock."""
    counts = {}
    errors = []
    for filename, (list_fields, keyed_fields) in _STORES.items():
        try:
            counts[filename] = _purge_file(data_dir / filename, subject_id, list_fields, keyed_fields)
        except (OSError, ValueError) as exc:
            logger.warning("Local state purge failed file=%s type=%s", filename, type(exc).__name__)
            errors.append(exc)
    if errors:
        raise ExceptionGroup("Local subject state purge failed", errors)
    return counts
