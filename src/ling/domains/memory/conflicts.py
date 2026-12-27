"""现行记忆冲突检测、读侧仲裁与用户裁决。

只处理确定性的两类冲突（不调模型、不猜测语义）：
1. ``single_value_slot``：同一单值槽位 + 同一受众下存在 ≥2 条规范化值不同的现行断言；
2. ``opposite_preference``：同一受众下同一规范化对象同时存在现行 ``likes`` 与 ``dislikes``。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains.memory.extract import SLOT_TEMPLATES, WORK_ACTIVITY_PATTERN
from ling.domains.memory.purge import has_open_purge
from ling.domains.memory.service import is_single_value
from ling.infra.models import MemoryRow

VALID_CONFLICT_ACTIONS = ("keep_one", "mark_historical", "retract_all")


class ConflictNotFoundError(LookupError):
    """目标记忆不存在或不属于当前主体。"""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_utc(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value).isoformat().replace("+00:00", "Z")
    return str(value)


def _enum_str(value: object) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def _normalize_value(value: str | None) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _compile_slot_patterns() -> list[tuple[str, re.Pattern[str]]]:
    """从 SLOT_TEMPLATES 派生文本反解析正则（按前缀长度降序，避免短前缀抢先匹配）。"""
    compiled: list[tuple[int, str, re.Pattern[str]]] = []
    for slot, template in SLOT_TEMPLATES.items():
        if "{0}" not in template:
            continue
        prefix, suffix = template.split("{0}", 1)
        prefix_core = prefix.rstrip()
        ending = rf"\s*{re.escape(suffix.lstrip())}"
        if slot == "works_at":
            # Both legacy and verb-specific labels compare the place alone.
            ending = rf"(?:{ending}| (?:{WORK_ACTIVITY_PATTERN}))"
        pattern_str = rf"^{re.escape(prefix_core)}\s*(.+?){ending}$"
        compiled.append((len(prefix_core), slot, re.compile(pattern_str)))
    compiled.sort(key=lambda item: (-item[0], item[1]))
    return [(slot, pat) for _, slot, pat in compiled]


_SLOT_PATTERNS: list[tuple[str, re.Pattern[str]]] = _compile_slot_patterns()
_SLOT_PATTERN_MAP: dict[str, re.Pattern[str]] = dict(_SLOT_PATTERNS)


def _serialize_item(row: object) -> dict[str, Any]:
    return {
        "memory_id": str(getattr(row, "id", "")),
        "text": str(getattr(row, "text", "")),
        "value": str(getattr(row, "value", "")),
        "origin": _enum_str(getattr(row, "origin", None)),
        "confidence": float(getattr(row, "confidence", 0.0) or 0.0),
        "created_at": _iso_utc(getattr(row, "created_at", None)),
        "source_event_ids": list(getattr(row, "source_event_ids", None) or []),
    }


def _row_sort_key(row: object) -> tuple[str, str]:
    return (_iso_utc(getattr(row, "created_at", None)) or "", str(getattr(row, "id", "")))


def detect_conflicts_in_rows(
    rows: Sequence[object],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """纯函数：扫描给定行集合中的现行记忆冲突簇。"""
    now_utc = _as_utc(now or datetime.now(UTC))

    single_groups: dict[tuple[str, str], list[object]] = {}
    pref_groups: dict[tuple[str, str], dict[str, list[object]]] = {}

    for row in rows:
        if getattr(row, "kind", None) != "assertion":
            continue
        if bool(getattr(row, "retracted", False)):
            continue
        if getattr(row, "archived_at", None) is not None:
            continue
        valid_until = getattr(row, "valid_until", None)
        if valid_until is not None and _as_utc(valid_until) <= now_utc:
            continue

        slot = str(getattr(row, "slot", None) or "").strip()
        raw_value = str(getattr(row, "value", None) or "").strip()
        if not slot or not raw_value:
            continue

        norm_val = _normalize_value(raw_value)
        if not norm_val:
            continue

        visibility = _enum_str(getattr(row, "visibility", None))

        if is_single_value(slot):
            single_groups.setdefault((slot, visibility), []).append(row)
        elif slot in ("likes", "dislikes"):
            bucket = pref_groups.setdefault((norm_val, visibility), {"likes": [], "dislikes": []})
            bucket[slot].append(row)

    conflicts: list[dict[str, Any]] = []

    for (slot, visibility), group in single_groups.items():
        distinct_values = {_normalize_value(getattr(r, "value", None)) for r in group}
        if len(distinct_values) < 2:
            continue
        ordered = sorted(group, key=_row_sort_key)
        conflicts.append(
            {
                "conflict_id": f"single_value:{slot}:{visibility}",
                "kind": "single_value_slot",
                "slot": slot,
                "visibility": visibility,
                "reason": "同一单值槽位存在多条现行不同陈述",
                "items": [_serialize_item(r) for r in ordered],
            }
        )

    for (norm_val, visibility), bucket in pref_groups.items():
        if not bucket["likes"] or not bucket["dislikes"]:
            continue
        ordered = sorted(bucket["likes"] + bucket["dislikes"], key=_row_sort_key)
        conflicts.append(
            {
                "conflict_id": f"opposite_preference:{norm_val}:{visibility}",
                "kind": "opposite_preference",
                "slot": "likes/dislikes",
                "visibility": visibility,
                "reason": "同一对象同时存在喜欢与不喜欢的现行陈述",
                "items": [_serialize_item(r) for r in ordered],
            }
        )

    conflicts.sort(key=lambda item: item["conflict_id"])
    return conflicts


def _extract_hit_slot_value(hit: object) -> tuple[str, str] | None:
    """从 MemoryHit 提取 (slot, value)：优先使用 fact_slot，其次按 SLOT_TEMPLATES 反解析。"""
    fact_slot = str(getattr(hit, "fact_slot", None) or "").strip()
    explicit_value = str(getattr(hit, "value", None) or "").strip()
    text = str(getattr(hit, "text", None) or "").strip()

    if fact_slot:
        if explicit_value:
            return fact_slot, explicit_value
        pattern = _SLOT_PATTERN_MAP.get(fact_slot)
        if pattern is not None and text:
            match = pattern.match(text)
            if match:
                val = match.group(1).strip()
                if val:
                    return fact_slot, val
        if text:
            return fact_slot, text
        return None

    if not text:
        return None
    for slot, pattern in _SLOT_PATTERNS:
        match = pattern.match(text)
        if match:
            val = match.group(1).strip()
            if val:
                return slot, val
    return None


def find_conflicting_hit_ids(
    hits: Sequence[object],
    *,
    now: datetime | None = None,
) -> set[str]:
    """纯函数：识别召回命中集合中存在现行矛盾的 memory_id（供读侧仲裁）。"""
    now_utc = _as_utc(now or datetime.now(UTC))

    single_groups: dict[str, list[tuple[str, str]]] = {}
    pref_likes: dict[str, set[str]] = {}
    pref_dislikes: dict[str, set[str]] = {}

    for hit in hits:
        memory_id = str(getattr(hit, "memory_id", None) or "").strip()
        if not memory_id:
            continue
        if getattr(hit, "kind", None) != "assertion":
            continue
        if _enum_str(getattr(hit, "origin", None)) == "model_inference":
            continue
        valid_until = getattr(hit, "valid_until", None)
        if valid_until is not None and _as_utc(valid_until) <= now_utc:
            continue

        extracted = _extract_hit_slot_value(hit)
        if extracted is None:
            continue
        slot, raw_value = extracted
        norm_val = _normalize_value(raw_value)
        if not norm_val:
            continue

        if is_single_value(slot):
            single_groups.setdefault(slot, []).append((memory_id, norm_val))
        elif slot == "likes":
            pref_likes.setdefault(norm_val, set()).add(memory_id)
        elif slot == "dislikes":
            pref_dislikes.setdefault(norm_val, set()).add(memory_id)

    conflicting: set[str] = set()
    for entries in single_groups.values():
        if len({val for _, val in entries}) >= 2:
            conflicting.update(mid for mid, _ in entries)
    for norm_val in pref_likes.keys() & pref_dislikes.keys():
        conflicting.update(pref_likes[norm_val])
        conflicting.update(pref_dislikes[norm_val])
    return conflicting


async def scan_subject_conflicts(
    session: AsyncSession,
    *,
    subject_id: str,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """查询指定主体当前的现行记忆冲突簇（受清除墓碑硬门保护）。"""
    if await has_open_purge(session, subject_id=subject_id):
        return []
    now_utc = _as_utc(now or datetime.now(UTC))
    rows = list(
        (
            await session.execute(
                select(MemoryRow).where(
                    MemoryRow.subject_id == subject_id,
                    MemoryRow.kind == "assertion",
                    MemoryRow.retracted.is_(False),
                    MemoryRow.archived_at.is_(None),
                    MemoryRow.slot.is_not(None),
                    MemoryRow.value.is_not(None),
                    or_(MemoryRow.valid_until.is_(None), MemoryRow.valid_until > now_utc),
                )
            )
        ).scalars()
    )
    return detect_conflicts_in_rows(rows, now=now_utc)


async def resolve_conflict(
    session: AsyncSession,
    *,
    subject_id: str,
    action: str,
    target_memory_ids: Sequence[str],
    keep_memory_id: str | None = None,
    reason: str = "用户确认",
    now: datetime | None = None,
) -> dict[str, Any]:
    """按用户选择原子裁决冲突记忆，绝不跨主体操作。"""
    if action not in VALID_CONFLICT_ACTIONS:
        raise ValueError(f"不支持的冲突裁决动作: {action}")
    target_ids = list(dict.fromkeys(mid.strip() for mid in target_memory_ids if isinstance(mid, str) and mid.strip()))
    if not target_ids:
        raise ValueError("target_memory_ids 不能为空")
    if action != "retract_all" and (not keep_memory_id or keep_memory_id not in target_ids):
        raise ValueError("keep_memory_id 必须指定且属于 target_memory_ids")

    if await has_open_purge(session, subject_id=subject_id):
        raise ConflictNotFoundError("记忆不存在")

    now_utc = _as_utc(now or datetime.now(UTC))
    rows = list(
        (
            await session.execute(
                select(MemoryRow).where(
                    MemoryRow.subject_id == subject_id,
                    MemoryRow.id.in_(target_ids),
                )
            )
        ).scalars()
    )
    if len(rows) != len(target_ids):
        raise ConflictNotFoundError("记忆不存在")

    reason_text = (reason or "用户确认")[:500]
    affected_ids: list[str] = []

    if action == "keep_one":
        for row in rows:
            if row.id == keep_memory_id:
                continue
            row.retracted = True
            row.retract_reason = reason_text
            row.retracted_at = now_utc
            row.superseded_by = keep_memory_id
            affected_ids.append(row.id)
    elif action == "mark_historical":
        for row in rows:
            if row.id == keep_memory_id:
                continue
            row.valid_until = now_utc
            row.fact_phase = "historical"
            row.superseded_by = keep_memory_id
            affected_ids.append(row.id)
    else:  # retract_all
        for row in rows:
            row.retracted = True
            row.retract_reason = reason_text
            row.retracted_at = now_utc
            affected_ids.append(row.id)

    await session.flush()
    return {
        "action": action,
        "keep_memory_id": keep_memory_id if action != "retract_all" else None,
        "affected_memory_ids": affected_ids,
        "updated_count": len(affected_ids),
    }


__all__ = [
    "VALID_CONFLICT_ACTIONS",
    "ConflictNotFoundError",
    "detect_conflicts_in_rows",
    "find_conflicting_hit_ids",
    "resolve_conflict",
    "scan_subject_conflicts",
]
