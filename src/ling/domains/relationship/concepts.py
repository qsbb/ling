"""Bounded, role-defined relationship concepts. A title is never an identity key."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

MAX_CHARS = 320
REFLECTION_FORMAT = (
    '{"relationship":"一句自己的感受"}，也可以用 '
    '{"relationship":{"view":"整体感受","aspects":[{"name":"自己命名","meaning":"对我的意义",'
    '"view":"我的看法","uncertainty":"还不确定的地方","children":[]}],"change":"这次为何改观"}}。'
    '如果只想修订一项长期习惯，用 {"relationship":{"habit":"自己取的简短名称","view":"我现在的习惯和例外","change":"依据"}}。'
    "同一名称只更新这一项，放下时省略 view。一次选择不等于习惯，习惯不能代表授权。"
    "想记下当时的心情可在整体看法中加 feeling，今后可以改变。"
    "想靠近谁、愿意托付什么、对什么感兴趣、熟悉哪些习惯，都可以不同。不用打分，不必逐项填写。"
    "按自己的理解取舍、改名、拆分、合并，整体或分支任选，分支可嵌套，疑问和改观理由可省。"
    f"只依据看过的原话写完整新版本，每份限{MAX_CHARS}字。清空用空对象。"
)
_IDENTITY_KEYS = {
    "actor_id", "subject_id", "window_id", "account_id", "persona_id", "target",
    "group_id", "sender_subject_id", "trust_level", "permissions", "owner",
}
_FIELDS = ("meaning", "view", "uncertainty")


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
    if node.keys() - {"name", *_FIELDS, "children", "aspects"} or ("children" in node and "aspects" in node):
        return False
    if any(not _text(node[key]) for key in _FIELDS if key in node):
        return False
    children = node.get("children", node.get("aspects", []))
    return (
        isinstance(children, list)
        and bool(children or any(key in node for key in _FIELDS))
        and all(_branch(child, depth + 1) for child in children)
    )


def _flat(obj: dict) -> bool:
    return all(_text(k) and _text(v) and k not in _IDENTITY_KEYS for k, v in obj.items())


def _valid(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    if "habit" in obj:
        return (
            not obj.keys() - {"habit", "view", "change"} and "change" in obj
            and all(_text(value) for value in obj.values()) and len(obj["habit"]) <= 40
        )
    if not obj or not obj.keys() & {"aspects", "change", "uncertainty"}:
        # Existing flat notes remain readable; model text cannot supply a target.
        return _flat(obj)
    children = obj.get("aspects", [])
    return (
        not obj.keys() - {"view", "aspects", "change", "uncertainty", "feeling"}
        and all(_text(value) for key, value in obj.items() if key != "aspects")
        and isinstance(children, list) and bool(children or "view" in obj)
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
        if isinstance(obj, str):
            obj = {"view": obj}
        if not _valid(obj):
            return None
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        return Revision(text, group) if len(text) <= MAX_CHARS else None
    except (ValueError, RecursionError):
        return None


def display_revision(note: str) -> dict:
    """Keep text for older clients. A reason belongs to the whole revision."""
    def node(branch: dict) -> dict:
        return {
            "name": branch["name"],
            "text": "\n".join(branch[k] for k in _FIELDS if k in branch),
            **{k: branch[k] for k in _FIELDS if k in branch},
            "children": [node(c) for c in branch.get("children", branch.get("aspects", []))],
        }

    try:
        obj = json.loads(note)
    except (ValueError, RecursionError):
        return {"nodes": []}
    if not _valid(obj):
        # Old flat maps could use keys that are now part of the revision format.
        if not isinstance(obj, dict) or not _flat(obj):
            return {"nodes": []}
        return {"nodes": [{"name": k, "text": v, "children": []} for k, v in obj.items()]}
    if "habit" in obj:
        return {"nodes": [{"name": "习惯 · " + obj["habit"], "text": obj.get("view", "已放下"), "children": []}],
                "change": obj["change"]}
    labels = {"view": "整体感受", "feeling": "当时的心情"}
    plain = [
        {"name": labels.get(name, name), "text": text, "children": []}
        for name, text in obj.items() if name not in {"aspects", "uncertainty", "change"}
    ]
    if "uncertainty" in obj:
        plain.append({"name": "还不确定", "text": obj["uncertainty"], "children": []})
    return {
        "nodes": [*plain, *(node(item) for item in obj.get("aspects", []))],
        **({"change": obj["change"]} if "change" in obj else {}),
    }


def display_nodes(note: str) -> list[dict]:
    return display_revision(note)["nodes"]
