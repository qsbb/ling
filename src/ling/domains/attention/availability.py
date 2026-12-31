"""当前场景只说明占用情况和对话中能说的部分，不推导角色多久查看消息。"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["FREE", "Availability", "read_availability"]

_LABELS = {
    "free": "有空",
    "errand": "在外面办事",
    "focus": "手头有事在做",
    "rest": "在歇着",
    "asleep": "在睡觉",
}


@dataclass(frozen=True)
class Availability:
    """Internal scheduling state; ordinary dialogue may have a narrower view."""

    kind: str
    # Restrict the scene information exposed to an ordinary conversation.
    ordinary_kind: str | None = None

    @property
    def ordinary(self) -> Availability:
        return self if self.ordinary_kind is None else Availability(self.ordinary_kind)

    @property
    def busy(self) -> bool:
        return self.kind != "free"

    @property
    def asleep(self) -> bool:
        return self.kind == "asleep"

    @property
    def label(self) -> str:
        return _LABELS.get(self.kind, "在忙")


FREE = Availability("free")


def read_availability(
    *,
    scene_state: str | None,
    scene_activity_id: str | None = None,
    scene_expired: bool = False,
) -> Availability:
    """只看当前可核实的占用。过期场景按未知处理。"""
    state = "" if scene_expired else str(scene_state or "")
    if state == "rest":
        # 睡眠只由身体的生效区间证明。计划、旧作息和醒来前留下的场景不足以断言睡着。
        return Availability("rest") if scene_activity_id else FREE
    if state in {"errand", "focus"}:
        return Availability(state)
    return FREE
