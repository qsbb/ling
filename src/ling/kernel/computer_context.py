"""References for the current model request and one volatile, acknowledged step."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from ling.contracts import computer_use as c
from ling.ports.model import ChatMessageIn

CLARIFICATION = "本次补充，不能改变权限和验收条件"

# The companion uses UUID hex and SHA-256 identifiers. Other devices may already
# supply short readable names. Keep these except for our reserved history IDs.
_DEVICE_ID = re.compile(r"(?:[a-f0-9]{32}){1,2}|p[0-9]+")


def controls(obs: c.Observation) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The mapping lives for a single response. No fallback to a hidden device ID."""
    refs: dict[str, str] = {}
    result = []
    reserved = {t.target_ref for t in obs.targets}
    for index, item in enumerate(obs.targets, 1):
        alias = item.target_ref
        if _DEVICE_ID.fullmatch(alias):
            number = index
            while f"t{number}" in reserved:
                number += len(obs.targets)
            alias = f"t{number}"
        refs[alias] = item.target_ref
        result.append({**item.model_dump(exclude={"state_ref"}), "target_ref": alias})
    return result, refs


def after_picture(payload: dict[str, Any], offered: list[str]) -> None:
    """Fresh controls only. Keep status text separate from valid input targets."""
    display = []
    actionable = []
    for item in payload.pop("控件"):
        current = {k: v for k, v in item.items() if v}
        if any(a in offered for a in item["actions"]):
            actionable.append(current)
        else:
            # A retained reading may still refer to a non-interactive label.
            if "reflect" not in offered:
                current.pop("target_ref", None)
            current.pop("actions", None)
            display.append(current)
    payload.update(
        {
            "原目标": payload.pop("目标"),
            "已发生": ["已查看画面并回到控件"],
            "本次界面反馈（数据）": display,
            "可操作": actionable,
            "选择": "从当前操作中选择完成剩余步骤的动作。已完成的部分不要再做。",
        }
    )


def label_stamp(box, decision_id: str, obs: c.Observation) -> str | None:
    """Check only whether the same labels were offered. This never authorizes an input."""
    if obs.frame:
        return None
    fields = [t.model_dump(exclude={"state_ref", "value"}) for t in obs.targets]
    return box.computer_label(json.dumps(["controls", decision_id, fields]).encode())


@dataclass(frozen=True, slots=True, repr=False)
class Previous:
    """Consumed by the next observation on this connection, only after a real receipt."""

    run_id: str
    revision: int
    op_id: str
    model: str
    labels: list[dict[str, Any]]
    action: dict[str, str]
    options: list[str]

    @classmethod
    def prepare(
        cls,
        step: c.Prepare,
        obs: c.Observation,
        model: str,
        options: list[str],
        *,
        only_target: bool,
    ) -> Previous | None:
        # Never collect a screenshot, device identifier, editor content, selected
        # manuscript, key sequence or typed text. A title and a button click suffice.
        action = step.action
        if obs.frame or not isinstance(action, c.Invoke):
            return None
        labels = []
        chosen = None
        for i, item in enumerate(obs.targets, 1):
            # A confirmation can arrive after the surrounding window changed.
            # The model saw the bound target but never saw those other labels.
            if only_target and item.target_ref != action.target_ref:
                continue
            label = item.model_dump(exclude={"state_ref", "value"})
            label["target_ref"] = f"p{i}"
            if item.target_ref == action.target_ref:
                chosen = label["target_ref"]
            labels.append(label)
        if not chosen:
            return None
        return cls(
            step.run_id,
            step.run_revision,
            step.op_id,
            model,
            labels,
            {"kind": action.kind, "target_ref": chosen},
            options,
        )

    def matches(self, run, model: str) -> bool:
        return (
            run.id == self.run_id
            and run.revision == self.revision
            and run.state == "running"
            and model == self.model
            and run.evidence.get("op_id") == self.op_id
            and run.evidence.get("op_effect") in {"observed", "verified", "unchanged"}
        )

    def messages(
        self, goal: str, answers: list[dict] | None = None
    ) -> tuple[ChatMessageIn, ChatMessageIn]:
        previous: dict[str, Any] = {"目标": goal, "控件": self.labels, "动作": self.options}
        if answers:
            # Reconstruct the request that led to this action. A clarification
            # arriving *after* the click would read like another instruction.
            previous[CLARIFICATION] = answers
        return (
            ChatMessageIn(role="user", content=json.dumps(previous, ensure_ascii=False)),
            ChatMessageIn(role="assistant", content=json.dumps(self.action, ensure_ascii=False)),
        )
