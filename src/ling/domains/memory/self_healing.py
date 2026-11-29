"""从明确的本人陈述中识别并应用记忆冲突裁决。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ling.audit import audit_event
from ling.domains.memory.conflicts import (
    ConflictNotFoundError,
    resolve_conflict,
    scan_subject_conflicts,
)
from ling.domains.memory.extract import SLOT_TEMPLATES
from ling.infra.models import Subject

# 与 conflicts.scan_subject_conflicts 返回的现行簇结构一致。
ConflictCluster = dict[str, Any]
HealKind = Literal["mark_historical", "keep_one"]


@dataclass(frozen=True)
class AutoHealAction:
    conflict_id: str
    action: HealKind
    keep_memory_id: str
    target_memory_ids: list[str]
    reason: str
    evidence_turn_id: str | None = None


_THIRD_PARTY = re.compile(
    r"(?:我(?:的)?|我们(?:的)?)?(?:朋友|同事|同学|室友|家人|妈妈|爸爸|爸妈|老板|孩子)"
    r"|(?:他|她|他们|她们|别人|你)(?:说|讲|告诉|提到)|据说|听说|转述"
)
_AMBIGUOUS = re.compile(
    r"[?\"“”‘’「」『』]|(?:吗|么|吧)$|也许|可能|或许|大概|应该|好像|不确定|不清楚|说不清"
    r"|都不错|都行|都可以|不一定|开玩笑|反话|呵呵|才怪|怎么可能|如果|假如"
)
_ACKNOWLEDGMENTS = {"对", "对的", "是的", "没错", "嗯"}
_CLAUSE = re.compile(r"[,，。;；!！\n]+")
_VALUE = r"(?P<value>.+?)"

_SLOT_STATEMENTS = {
    "lives_in": re.compile(
        r"(?:我\s*)?(?:(?:(?:现在|目前|如今|一直|确实|的确)\s*)*(?:住在?|居住在|定居在)"
        r"|(?:(?:早就|已经|现在|如今|刚刚|刚)\s*)?(?:搬到|搬去)了?)\s*" + _VALUE + r"(?:了)?"
    ),
    "name": re.compile(
        r"(?:我\s*(?:(?:现在|其实|已经)\s*)?叫|(?:我\s*)?(?:(?:现在|其实|已经)\s*)?"
        r"(?:改叫|改名叫|改名为|(?:的)?名字(?:是|叫)))\s*" + _VALUE + r"(?:了)?"
    ),
    "works_at": re.compile(
        r"(?:我\s*)?(?:(?:现在|目前|如今|已经)\s*)?在\s*" + _VALUE + r"\s*(?:工作|上班|上学|读书)(?:了)?"
    ),
    "birthday": re.compile(r"(?:我(?:的)?\s*)?生日(?:是|在)\s*" + _VALUE),
    "health": re.compile(r"(?:我\s*)?(?:现在|目前)\s*(?:的?身体状况是|的?健康状况是)\s*" + _VALUE),
}
_HISTORICAL = re.compile(_VALUE + r"\s*(?:是|那是)(?:以前|过去|之前)(?:的事|的|了)?")
_BARE_DIRECTIVE = {
    "lives_in": re.compile(r"^(?:住|居住|定居)|^搬(?:到|去)(?!了).*(?<!了)$"),
    "name": re.compile(r"^(?:现在\s*)?改(?:叫|名叫|名为).*(?<!了)$"),
    "works_at": re.compile(r"^在"),
}
_PREFERENCE = re.compile(
    r"(?:我\s*)?(?:(?:现在|目前|其实|确实|的确|真的|还是|仍然|一直|已经)\s*)*"
    r"(?P<polarity>不再喜欢|不喜欢|讨厌|喜欢)(?:的是)?\s*" + _VALUE + r"(?:了)?"
)


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _match_slot(slot: str, clauses: list[str], items: list[dict]) -> str | None:
    pattern = _SLOT_STATEMENTS.get(slot)
    if pattern is None or len(clauses) > 2:
        return None
    current_clause = clauses[0]
    historical = None
    if len(clauses) == 2:
        historical = _HISTORICAL.fullmatch(clauses[1])
        if historical is None:
            historical = _HISTORICAL.fullmatch(clauses[0])
            current_clause = clauses[1]
        if historical is None:
            return None
    directive = _BARE_DIRECTIVE.get(slot)
    if directive is not None and directive.search(current_clause):
        return None
    current = pattern.fullmatch(current_clause)
    if current is None:
        return None
    value = _normalize(current["value"])
    matches = [item["memory_id"] for item in items if _normalize(item["value"]) == value]
    if len(matches) != 1:
        return None
    if historical is not None:
        alternatives = {_normalize(item["value"]) for item in items} - {value}
        if _normalize(historical["value"]) not in alternatives:
            return None
    return matches[0]


def _match_preference(clauses: list[str], items: list[dict]) -> str | None:
    if len(clauses) != 1 or (statement := _PREFERENCE.fullmatch(clauses[0])) is None:
        return None
    value = _normalize(statement["value"])
    if not value or any(_normalize(item["value"]) != value for item in items):
        return None
    sides: dict[str, list[str]] = {"likes": [], "dislikes": []}
    prefixes = {slot: _normalize(SLOT_TEMPLATES[slot].split("{0}")[0]) for slot in sides}
    for item in items:
        text = _normalize(item["text"])
        for slot, ids in sides.items():
            prefix = prefixes[slot]
            if text.startswith(prefix) and text.removeprefix(prefix).strip() == value:
                ids.append(item["memory_id"])
    if not all(sides.values()) or sum(map(len, sides.values())) != len(items):
        return None
    selected = sides["likes" if statement["polarity"] == "喜欢" else "dislikes"]
    return selected[0] if len(selected) == 1 else None


def detect_conflict_resolution(
    user_text: str, active_conflicts: list[ConflictCluster], *, evidence_turn_id: str | None = None,
) -> list[AutoHealAction]:
    """只接受一个可唯一归属到已召回现行冲突的明确裁决。"""
    text = unicodedata.normalize("NFKC", user_text).casefold().strip()
    if _THIRD_PARTY.search(text) or _AMBIGUOUS.search(text.rstrip("。.!！ ")):
        return []
    clauses = [clause.strip(" .\t") for clause in _CLAUSE.split(text) if clause.strip(" .\t")]
    if clauses and clauses[0] in _ACKNOWLEDGMENTS:
        clauses = clauses[1:]
    if not clauses:
        return []

    actions: list[AutoHealAction] = []
    for conflict in active_conflicts:
        items = conflict["items"]
        target_ids = [item["memory_id"] for item in items]
        if len(target_ids) < 2 or len(set(target_ids)) != len(target_ids):
            continue
        if conflict["kind"] == "single_value_slot":
            keep_id = _match_slot(conflict["slot"], clauses, items)
            action: HealKind = "mark_historical"
            reason = "用户明确确认当前值"
        elif conflict["kind"] == "opposite_preference":
            keep_id = _match_preference(clauses, items)
            action = "keep_one"
            reason = "用户明确确认当前偏好"
        else:
            continue
        if keep_id is not None:
            actions.append(AutoHealAction(conflict["conflict_id"], action, keep_id, target_ids, reason, evidence_turn_id))
    return actions if len(actions) == 1 else []


async def apply_auto_heal(session: AsyncSession, *, subject_id: str, actions: list[AutoHealAction]) -> int:
    """在调用方事务中裁决仍然现行的冲突，返回已裁决的冲突数。"""
    if not actions:
        return 0
    # 与记忆写入使用同一主体锁，避免并发自愈或新断言使检测结果过时。
    await session.execute(select(Subject.id).where(Subject.id == subject_id).with_for_update())
    active = {cluster["conflict_id"]: cluster for cluster in await scan_subject_conflicts(session, subject_id=subject_id)}
    audit_entries: dict[str, tuple[AutoHealAction, int]] = {}
    for action in actions:
        cluster = active.get(action.conflict_id)
        if cluster is None or action.conflict_id in audit_entries:
            continue
        expected_action = "mark_historical" if cluster["kind"] == "single_value_slot" else "keep_one"
        current_ids = {item["memory_id"] for item in cluster["items"]}
        if (
            action.action != expected_action
            or action.keep_memory_id not in current_ids
            or set(action.target_memory_ids) != current_ids
        ):
            continue
        try:
            result = await resolve_conflict(
                session, subject_id=subject_id, action=action.action, target_memory_ids=action.target_memory_ids,
                keep_memory_id=action.keep_memory_id, reason=action.reason,
            )
        except ConflictNotFoundError:
            continue
        if result["updated_count"]:
            audit_entries[action.conflict_id] = (action, result["updated_count"])

    for action, updated_count in audit_entries.values():
        audit_event(
            "memory.conflict.auto_healed", actor="system", target_type="memory", target_id=action.keep_memory_id,
            reason_code=action.action, attributes={"updated_count": updated_count, "evidence_turn_id": action.evidence_turn_id},
        )
    return len(audit_entries)
