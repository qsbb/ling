"""Display already-authorized activity records without turning a plan into its result."""

from __future__ import annotations

from ling.domains.evidence_kinds import (
    EvidenceKind,
    parse_completion_evidence,
    schedule_choice,
    schedule_outcome,
)
from ling.infra.models import ActivityRow

# A scheduled simulation witnesses participation in the category only. Its title
# may contain alternatives, a desired result, a quotation or a private commitment.
_ACTIVITIES = {
    "meal": "用餐活动", "work": "工作", "study": "学习", "reading": "阅读",
    "exercise": "运动", "walk": "散步", "walking": "散步", "chore": "日常事务",
    "errand": "外出办事", "leisure": "休闲活动", "social": "社交活动", "hobby": "兴趣活动",
    "rest": "休息", "commute": "通勤", "free": "自由活动", "music": "音乐活动",
    "commitment": "固定安排",
}
# Only the action and extent belong here. BodyEpisode keeps movements,
# sensations, interpretations and private reasons out of these descriptions.
_BODY = {
    "eat": ("进食", "吃了东西", "吃了一部分"),
    "drink": ("喝水", "喝了水", "喝了一部分水"),
    "practice": ("练习", "做了练习", "做了部分练习"),
    "voice": ("用嗓", "有用嗓记录", "有部分用嗓记录"),
    "prepare": ("做准备", "做了准备", "做了部分准备"),
    "notice": ("留意感受", "留意了自己的感受", "留意了部分感受"),
    "sleep": ("入睡", "曾入睡", None),
    "rest": ("小休", "开始了小休", None),
}


def simulation_body_label(kind: str, outcome: str) -> str | None:
    """A neutral short name for an already confirmed simulation result."""
    entry = _BODY.get(kind)
    if entry and outcome == "done":
        return entry[0]
    if entry and outcome == "partial" and entry[2]:
        return entry[0] + "（部分）"
    return None


def observed_body_action(kind: str, outcome: str) -> str | None:
    """Describe just the recorded action. Even successful rest only proves its onset."""
    entry = _BODY.get(kind)
    if not entry:
        return None
    if outcome == "done":
        return entry[1]
    return entry[2] if outcome == "partial" else None


def _body_results() -> dict[str, tuple[str, str]]:
    """Map only short names emitted by a body writer, including its old partial suffix."""
    results = {}
    for kind, (name, _, _) in _BODY.items():
        for outcome in ("done", "partial"):
            label = simulation_body_label(kind, outcome)
            wording = observed_body_action(kind, outcome)
            if label and wording:
                results[label] = label, wording
                if outcome == "partial":
                    results[name + "（进行了部分）"] = label, wording
    return results


_BODY_RESULTS = _body_results()


def simulation_label(row: object) -> str | None:
    """Short name for ActivityRow or ActivityView after scope and scene checks."""
    if schedule_outcome(row) not in {"simulating", "simulated"}:
        return None
    if hasattr(row, "simulation_name"):  # ActivityView carries only the safe label.
        return row.simulation_name
    action = getattr(row, "simulation_action", None)
    if schedule_choice(row) == "body":
        observed = getattr(row, "simulation_observed_at", None)
        started = getattr(row, "started_at", None)
        if not observed or not started or observed < started:
            return None
        result = _BODY_RESULTS.get(action or "")
        return result[0] if result else None
    if action == "固定安排":
        return "固定安排"
    return _ACTIVITIES.get(getattr(row, "kind", ""), "日常活动")


def simulation_category(row: object) -> str | None:
    """Name the activity without treating a private, momentary action as its duration."""
    if schedule_choice(row) == "body" and schedule_outcome(row) in {"simulating", "simulated"}:
        return "日常活动"
    return simulation_label(row)


def simulation_text(row: ActivityRow, *, ended: bool) -> str:
    """The caller witnesses a live scene or settles the observed segment."""
    if schedule_choice(row) == "body":
        result = _BODY_RESULTS.get(row.simulation_action or "")
        progress = result[1] if result and simulation_label(row) else "具体动作未核实"
        return ("模拟活动已结束，" if ended else "这段时间的模拟记录显示，") + progress + "。"
    name = simulation_label(row) or "日常活动"
    if ended:
        return f"本次模拟{name}已结束。只确认参与，未核实实际成果。"
    verb = "正在进行" if name.endswith(("活动", "事务", "安排")) else "正在"
    return f"模拟生活中{verb}{name}。"


def shared_simulation(row: ActivityRow) -> str:
    """A completed scheduled segment confirms participation, never its planned outcome."""
    if row.schedule_segment_id:
        return simulation_text(row, ended=True)
    return _ACTIVITIES.get(row.kind, row.kind)


def displayed_evidence(row: ActivityRow) -> tuple[EvidenceKind, str]:
    """Project old automatic summaries on read. Preserve authored receipts verbatim."""
    kind, text = parse_completion_evidence(row.completion_evidence)
    action = row.simulation_action
    if action and schedule_outcome(row) == "simulated" and text in {
        f"模拟生活中参与了「{action}」，未核实实际成果",
        f"模拟生活中已进行「{action}」",
    }:
        return kind, simulation_text(row, ended=True)
    return kind, text
