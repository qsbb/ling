"""References for the current model request and one volatile, acknowledged step."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field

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
            if "reflect" not in offered and "report" not in offered:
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


def _document(target: c.Target) -> bool:
    return (
        target.role == c.READ_ONLY_DOCUMENT
        and not {"set_value", "type_text"}.intersection(target.actions)
        and bool(target.value.strip())
    )


def label_stamp(box, decision_id: str, obs: c.Observation, *, review: bool) -> str | None:
    """Check whether the same sources were offered. This never authorizes an input."""
    if obs.frame:
        return None
    fields = [
        t.model_dump(exclude={"state_ref"} if review and _document(t) else {"state_ref", "value"})
        for t in obs.targets
    ]
    return box.computer_label(json.dumps(["controls", decision_id, fields]).encode())


@dataclass(frozen=True, slots=True, repr=False)
class Previous:
    """Consumed by the next observation on this connection, only after a real receipt."""

    run_id: str
    revision: int
    op_id: str
    model: str
    received_at: datetime
    truncated: bool
    labels: list[dict[str, Any]]
    documents: dict[str, str]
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
        review: bool,
        received_at: datetime,
    ) -> Previous | None:
        # Carry no screenshot, device identifier, editable value, manuscript or keystroke.
        # A document excerpt stays separate from the ordinary action history.
        action = step.action
        if obs.frame or not isinstance(action, c.Invoke):
            return None
        labels = []
        documents = {}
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
            if review and not only_target and _document(item):
                # Number the values after the names, within the same non-actionable namespace.
                label["value_ref"] = f"p{len(obs.targets) + i}"
                documents[label["value_ref"]] = item.value
            labels.append(label)
        if not chosen:
            return None
        return cls(
            step.run_id,
            step.run_revision,
            step.op_id,
            model,
            received_at,
            only_target or obs.truncated,
            labels,
            documents,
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


def excerpts(
    controls: list[dict[str, Any]],
    previous: Previous | None,
    *,
    received_at: datetime,
    truncated: bool,
) -> dict[str, c.ControlExcerpt]:
    """Only displayed fields can be quoted. A value gets its own non-actionable alias."""
    result: dict[str, c.ControlExcerpt] = {}
    if previous:
        for item in previous.labels:
            if item["name"].strip():
                result[item["target_ref"]] = c.ControlExcerpt(
                    step="previous",
                    field="name",
                    text=item["name"],
                    received_at=previous.received_at,
                    truncated=previous.truncated,
                )
        for ref, text in previous.documents.items():
            result[ref] = c.ControlExcerpt(
                step="previous",
                field="value",
                text=text,
                received_at=previous.received_at,
                truncated=previous.truncated,
            )
    reserved = {t["target_ref"] for t in controls}
    for number, item in enumerate(controls, 1):
        if item["name"].strip():
            result[item["target_ref"]] = c.ControlExcerpt(
                step="current",
                field="name",
                text=item["name"],
                received_at=received_at,
                truncated=truncated,
            )
        if item["value"].strip():
            while f"v{number}" in reserved:
                number += len(controls)
            alias = f"v{number}"
            result[alias] = c.ControlExcerpt(
                step="current",
                field="value",
                text=item.pop("value"),
                received_at=received_at,
                truncated=truncated,
            )
            item["value_ref"] = alias
    return result


def for_review(
    payload: dict[str, Any],
    sources: dict[str, c.ControlExcerpt],
    previous: Previous | None,
    *,
    can_invoke: bool,
) -> None:
    now: dict[str, Any] = {ref: t.text for ref, t in sources.items() if t.step == "current"}
    if not previous:
        payload["原文编号"] = now
        payload["验收依据"] = (
            "先核对目标要求查看的每一项。未打开的页面不代表资料缺失。"
            "如果还需查看且有相应按钮，用 invoke 打开。已有足够依据或确实缺资料时用 report，"
            "只引用与目标相关的原文，说明判断和无法确认的部分。"
            if can_invoke
            else "只引用界面实际显示的有关原文，用 report 说明能确认与不能确认的部分。"
        )
        return
    # Keep the actual action and labels beside the new reading. Never replay old
    # controls as actionable. The two source maps have disjoint keys.
    payload["可用操作"] = payload.pop("动作")
    current = payload.pop("控件")
    payload["可操作的控件"] = [item for item in current if item["actions"]]
    payload["上一步已做"] = previous.action
    payload["原目标"] = payload.pop("目标")
    earlier: dict[str, Any] = {ref: t.text for ref, t in sources.items() if t.step == "previous"}
    if previous.documents:
        # In a side-by-side reading, associate each body with its own title
        # while keeping the two fields independently quotable.
        for parts, items in ((earlier, previous.labels), (now, current)):
            for item in items:
                if (ref := item.get("value_ref")) and item["target_ref"] in parts:
                    parts[ref] = {"控件": item["target_ref"], "正文": parts[ref]}
    payload["上一步读到的原文（只可引用）"] = earlier
    if previous.truncated:
        payload["上一步只取得部分文字"] = True
    payload["本次读到的原文"] = now
    payload["本步选择"] = (
        "请先回答原问题。根据上一步和本次的原文，尽量用 report 引用已有依据，给出判断。"
        "如仍需补充，可继续操作。"
        "需要对照不同的资料时，sources 分别引用各份相关原文，缺页提示也可以引用。"
        "先简述所见，再给出一个结论，不必写编号。"
    )
    if previous.documents:
        payload["本步选择"] += "引用正文时，只列正文所在的原文编号。"


class Report(c.Strict):
    """Names a subset of this request's excerpts. Never accepts a proposed quote."""

    kind: Literal["report"]
    sources: Annotated[list[c.Ref], Field(min_length=1)]
    conclusion: c.Goal

    def resolve(self, available: dict[str, c.ControlExcerpt]) -> c.ReviewReport:
        if len(set(self.sources)) != len(self.sources) or any(
            ref not in available for ref in self.sources
        ):
            raise ValueError("引用的控件文字已失效或重复")
        report = c.ReviewReport(
            conclusion=self.conclusion, sources=[available[ref] for ref in self.sources]
        )
        if len(report.model_dump_json().encode()) > c.MAX_TEXT_FRAME:
            raise ValueError("摘录超出单次文字传输范围")
        return report
