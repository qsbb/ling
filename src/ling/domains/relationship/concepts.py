"""Bounded, role-defined relationship concepts. A title is never an identity key."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

MAX_CHARS = 320


@dataclass(frozen=True)
class Revision:
    note: str
    group: bool = False


def _unique(entries: list[tuple[str, Any]]) -> dict:
    data = dict(entries)
    if len(entries) != len(data):
        raise ValueError("重复的关系字段")
    return data


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _branch(node: object, depth: int) -> bool:
    if not isinstance(node, dict) or depth > 4 or not _text(node.get("name")):
        return False
    if node.keys() - {"name", "meaning", "view", "children"}:
        return False
    if any(not _text(node[key]) for key in ("meaning", "view") if key in node):
        return False
    children = node.get("children", [])
    return (
        isinstance(children, list)
        and bool(children or "meaning" in node or "view" in node)
        and all(_branch(child, depth + 1) for child in children)
    )


def _valid(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    if "aspects" not in obj:
        # Existing flat notes remain readable; model text cannot supply a target.
        return all(
            _text(k) and _text(v) and k not in {"actor_id", "subject_id", "window_id", "account_id"}
            for k, v in obj.items()
        )
    children = obj["aspects"]
    return (
        not obj.keys() - {"view", "aspects"}
        and ("view" not in obj or _text(obj["view"]))
        and isinstance(children, list) and bool(children)
        and all(_branch(child, 1) for child in children)
    )


def parse_reflection(raw: str, *, group: bool = False) -> Revision | None:
    """Omission preserves the old version. Only a literal empty object clears it."""
    field = "group_relationship" if group else "relationship"
    try:
        items = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(items, list):
            return None
        edits = [item for item in items if isinstance(item, dict) and field in item]
        if len(edits) != 1 or len(edits[0]) != 1:
            return None
        obj = edits[0][field]
        if not _valid(obj):
            return None
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        return Revision(text, group) if len(text) <= MAX_CHARS else None
    except (ValueError, RecursionError):
        return None


def display_nodes(note: str) -> list[dict]:
    """Normalize legacy maps and trees without imposing a list of dimensions."""
    def node(branch: dict) -> dict:
        return {
            "name": branch["name"],
            "text": "\n".join(branch[k] for k in ("meaning", "view") if k in branch),
            "children": [node(c) for c in branch.get("children", [])],
        }

    obj = json.loads(note)
    if not _valid(obj):
        return []
    plain = [
        {"name": "整体感受" if name == "view" else name, "text": text, "children": []}
        for name, text in obj.items() if name != "aspects"
    ]
    return [*plain, *(node(item) for item in obj.get("aspects", []))]
