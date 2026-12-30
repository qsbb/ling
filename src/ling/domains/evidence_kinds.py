"""Pure completion tags and evidence classification, independent of source lookups."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal


class EvidenceKind(StrEnum):
    """完成证据的种类。值写进 ``completion_evidence`` 前缀，是机器契约。"""

    clock_only = "clock_only"
    simulated_outcome = "simulated_outcome"
    observed = "observed"
    user_confirmed = "user_confirmed"


ScheduleOutcome = Literal[
    "pending", "elapsed", "skipped", "delegated", "simulating", "simulated", "unverified",
]
SCHEDULE_CHOICE = "schedule_choice:"
SCHEDULE_STEP = "schedule_step:"


def schedule_choice(row: object) -> str | None:
    """Only the action coordinator writes these tags. User-editable checkpoints are not evidence."""
    choices = [
        ref.removeprefix(SCHEDULE_CHOICE) for ref in getattr(row, "source_event_ids", None) or ()
        if isinstance(ref, str) and ref.startswith(SCHEDULE_CHOICE)
    ]
    return choices[0] if len(choices) == 1 else None


def schedule_sources(row: object) -> tuple[str, ...]:
    root = getattr(row, "schedule_segment_id", None)
    if not isinstance(root, str) or not root:
        return ()
    return (root, *(
        ref.removeprefix(SCHEDULE_STEP) for ref in getattr(row, "source_event_ids", None) or ()
        if isinstance(ref, str) and ref.startswith(SCHEDULE_STEP)
    ))


def schedule_outcome(row: object) -> ScheduleOutcome | None:
    """A schedule opportunity, an accepted simulation and an independent receipt are distinct.

    Older workers promoted the title to simulated evidence after two ticks.
    Preserve those rows for inspection without counting them as experiences.
    """
    if not getattr(row, "schedule_segment_id", None) or getattr(row, "origin", None) != "simulated":
        return None
    state = getattr(row, "state", None)
    choice = schedule_choice(row)
    if state == "proposed" and not choice:
        return "pending"
    if state == "cancelled":
        if choice == "elapsed":
            return "elapsed"
        if choice == "rest":
            return "skipped"
        if choice in {"act", "work", "direction", "resume_work", "resume_activity", "reflect", "reread", "desktop"}:
            return "delegated"
    started = getattr(row, "started_at", None)
    if choice in {"simulate", "body"} and started:
        if state == "running":
            return "simulating"
        observed = getattr(row, "simulation_observed_at", None)
        ended = getattr(row, "ended_at", None)
        if (
            state == "completed" and observed and ended and started <= observed <= ended
            and activity_evidence_kind(row) == EvidenceKind.simulated_outcome
        ):
            return "simulated"
    return "unverified"


#: 能进"事实"读侧的种类。``clock_only`` 永远不在里面。
FACT_KINDS: frozenset[EvidenceKind] = frozenset(
    {EvidenceKind.observed, EvidenceKind.user_confirmed}
)

#: ``completion_evidence`` 的结构化前缀：``kind=<token>;``。
COMPLETION_EVIDENCE_PREFIX = "kind="

#: ``self_experiences.source_event_ids`` 里的证据种类标签：``evidence:<token>``。
EVIDENCE_TAG_PREFIX = "evidence:"

_ACTIVITY_TAG_PREFIX = "activity:"

# 锚定字符串最开头：只有 `kind=<小写字母/下划线>;` 才算结构化段。
_KIND_HEAD = re.compile(r"^kind=([a-z_]+);")

# 结构化来源 → 证据种类。
# 注意这是**来源**（活动怎么来的），不是"证据文本写了什么"；两者混用会让
# "模型自称做完了"重新变成事实。写侧只有显式给了 evidence_kind 才可能偏离它。
_KIND_BY_ORIGIN: dict[str, EvidenceKind] = {
    "tool_receipt": EvidenceKind.observed,
    "user_stated": EvidenceKind.user_confirmed,
}


def evidence_kind_from_origin(origin: object) -> EvidenceKind:
    """按 ``origin`` 结构化列判定种类；判不出来 → 最保守的 ``clock_only``。"""
    return _KIND_BY_ORIGIN.get(str(origin or "").strip(), EvidenceKind.clock_only)


def encode_completion_evidence(kind: EvidenceKind, text: str) -> str:
    """把种类写进 ``completion_evidence`` 前缀。

    ``text`` 自带的旧前缀会被剥掉再重写——服务层决定种类，调用方文本不参与。
    """
    _ignored, body = parse_completion_evidence(text)
    return f"{COMPLETION_EVIDENCE_PREFIX}{kind.value};{body}"


def parse_completion_evidence(raw: str | None) -> tuple[EvidenceKind, str]:
    """拆出 ``(种类, 人读文本)``。

    - 有合法前缀 → 前缀就是权威（文本部分原样返回）；
    - 没有前缀（历史值）/ 未知种类 → ``clock_only``（保守一侧），
      文本原样返回，用于展示，不丢信息。
    """
    value = (raw or "").strip()
    match = _KIND_HEAD.match(value)
    if match is None:
        return EvidenceKind.clock_only, value
    try:
        kind = EvidenceKind(match.group(1))
    except ValueError:
        # 前缀是我们不认识的种类：不猜，按最保守处理，文本保持原样。
        return EvidenceKind.clock_only, value
    return kind, value[match.end() :].strip()


def activity_evidence_kind(row: object) -> EvidenceKind:
    """活动行/视图的证据种类。

    ``ActivityView`` 已经把种类算成独立字段（对外的 ``completion_evidence`` 是
    剥掉前缀的人读文本），所以先看这个字段；之后再按存储层的 ``completion_evidence``
    前缀判定。没有前缀的历史值再退回 ``origin``（结构化列）——仍然判不出来就是
    ``clock_only``。没有任何证据时同样 ``clock_only``。
    """
    declared = getattr(row, "evidence_kind", None)
    if declared is not None:
        try:
            return EvidenceKind(str(declared))
        except ValueError:
            return EvidenceKind.clock_only
    raw = getattr(row, "completion_evidence", None)
    if not str(raw or "").strip():
        return EvidenceKind.clock_only
    if _KIND_HEAD.match(str(raw).strip()) is not None:
        return parse_completion_evidence(raw)[0]
    return evidence_kind_from_origin(getattr(row, "origin", None))


def experience_evidence_kind(row: object) -> EvidenceKind:
    """自我经历行的证据种类（来自 ``source_event_ids`` 的 ``evidence:`` 标签）。"""
    for item in getattr(row, "source_event_ids", None) or []:
        tag = str(item).strip()
        if not tag.startswith(EVIDENCE_TAG_PREFIX):
            continue
        try:
            return EvidenceKind(tag[len(EVIDENCE_TAG_PREFIX) :].strip())
        except ValueError:
            return EvidenceKind.clock_only
    # 没有标签 = 改造前派生的历史行：无法判定 → 最保守的一侧。
    return EvidenceKind.clock_only


def is_fact_eligible(row: object) -> bool:
    """这一行能不能进"事实"读侧。

    两种行都能传：

    - ``ActivityRow`` / ``ActivityView``：按 ``completion_evidence`` 前缀
      （历史值退回 ``origin``）判定，且必须 ``state == "completed"``；
    - ``SelfExperienceRow``：按 ``source_event_ids`` 的 ``evidence:`` 标签判定。
      这只是"行自己声称的"，跨表复核见 :func:`fact_eligible_experiences`。

    判不出来一律 ``False``——宁可少认一条事实，也不能把时钟当经历。
    """
    if hasattr(row, "completion_evidence"):
        if str(getattr(row, "state", "completed")) != "completed":
            return False
        return getattr(row, "origin", None) != "simulated" and activity_evidence_kind(row) in FACT_KINDS
    return experience_evidence_kind(row) in FACT_KINDS


def experience_source_event_ids(activity_id: str, kind: EvidenceKind) -> list[str]:
    """派生经历时写进 ``source_event_ids`` 的标签：来源 + 证据种类。"""
    return [f"{_ACTIVITY_TAG_PREFIX}{activity_id}", f"{EVIDENCE_TAG_PREFIX}{kind.value}"]


def activity_ids_of_experience(row: object) -> list[str]:
    """经历行指向的来源活动 id（``activity:<id>`` 标签）。"""
    ids: list[str] = []
    for item in getattr(row, "source_event_ids", None) or []:
        tag = str(item).strip()
        if tag.startswith(_ACTIVITY_TAG_PREFIX):
            activity_id = tag[len(_ACTIVITY_TAG_PREFIX) :].strip()
            if activity_id:
                ids.append(activity_id)
    return ids
