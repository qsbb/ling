"""「她现在有没有空看手机」：把精力与场景折成一个可用于排票据的结论。

## 为什么单独一层

`PresenceService.view().availability` 只看精力/社交负担（available / low /
resting），`scene` 只说此刻在做什么（chat / focus / rest / errand / unknown）。
「有空才回」要的是第三样东西：**消息来了她多久会看到**。这里只做这一件事，
纯函数、不读库、不读时钟，方便逐条单测。

## 规则（全部是试运行初值，不是行为学结论，需真实会话回放调整）

| 处境 | 判定 | 多久瞄一眼通知 |
| --- | --- | --- |
| 精力 available / low，场景 chat / unknown / 过期 | 有空 | 立即（只做连发合并） |
| 场景 errand（在外面办事） | 忙 | 3 分钟 |
| 场景 focus（手头有事） | 忙 | 12 分钟 |
| 场景 rest 且挂着活动（在歇着） | 忙 | 25 分钟 |
| 精力 resting（累了在休息） | 忙 | 20 分钟 |
| 场景 rest 且没有活动（睡眠锚点/作息外） | 睡着 | 不瞄；每 15 分钟复查一次是否醒了 |

- **同一个人连着发会更早去看**：每多一条，剩余等待减半，最少 1 分钟——像手机
  一直在震。睡着时不缩短（静音）。私聊只有一个发送人，不存在"话多的人垄断
  注意力"的问题（那条限制属于群聊，见 docs/ATTENTION-DESIGN.md §4.1）。
- **紧急内容永远立即处理**，由调用方在排票据前判断。
- 抖动用窗口 id 的固定哈希（±20%），同一窗口行为可复现。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import timedelta

__all__ = [
    "FREE",
    "GLANCE_DELAYS",
    "MIN_GLANCE",
    "SLEEP_RECHECK",
    "Availability",
    "glance_delay",
    "read_availability",
]

#: 忙的类型 → 第一条通知后多久瞄一眼（试运行初值，未验证）。
GLANCE_DELAYS: dict[str, timedelta] = {
    "errand": timedelta(minutes=3),
    "focus": timedelta(minutes=12),
    "rest": timedelta(minutes=25),
    "resting": timedelta(minutes=20),
}

#: 连发缩短等待的下限。
MIN_GLANCE = timedelta(minutes=1)

#: 睡着时多久复查一次「醒了没」。复查只读状态，不进决策、不调模型。
SLEEP_RECHECK = timedelta(minutes=15)

_LABELS = {
    "free": "有空",
    "errand": "在外面办事",
    "focus": "手头有事在做",
    "rest": "在歇着",
    "resting": "有点累，在休息",
    "asleep": "在睡觉",
}


@dataclass(frozen=True)
class Availability:
    """Internal scheduling state; ordinary dialogue may have a narrower view."""

    kind: str
    # None means no restriction; otherwise use the scene-independent energy projection.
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
    presence_availability: str | None,
    scene_state: str | None,
    scene_activity_id: str | None = None,
    scene_expired: bool = False,
) -> Availability:
    """把精力与场景折成一个结论。读不到的部分按"不知道"处理，**不猜她在忙**。

    场景优先于精力：睡着/办事/专注是她此刻在做的事，精力只是状态。
    场景过期等于未知（"我还在读书"说三天是本项目明令禁止的事实伪造）。
    """
    state = "" if scene_expired else str(scene_state or "")
    if state == "rest":
        # 睡眠锚点覆盖时 worker 只提交 rest、不挂活动；作息外同理。
        # 挂着活动的 rest 是日程里的"歇一会儿"，醒着。
        return Availability("rest" if scene_activity_id else "asleep")
    if state in {"errand", "focus"}:
        return Availability(state)
    if str(presence_availability or "") == "resting":
        return Availability("resting")
    return FREE


def _jitter_ratio(window_id: str, count: int) -> float:
    digest = hashlib.sha256(f"{window_id}:{count}".encode()).digest()
    # 0.8 .. 1.2
    return 0.8 + (digest[0] / 255.0) * 0.4


def glance_delay(availability: Availability, *, pending_count: int, window_id: str) -> timedelta:
    """从这段消息的**第一条**起，多久之后她会瞄一眼。

    有空 → 0（交给连发合并）；睡着 → :data:`SLEEP_RECHECK`（复查而不是瞄）。
    """
    if not availability.busy:
        return timedelta(0)
    if availability.asleep:
        return SLEEP_RECHECK
    base = GLANCE_DELAYS.get(availability.kind, GLANCE_DELAYS["focus"])
    extra = max(0, int(pending_count) - 1)
    shortened = base / (2**min(extra, 8))
    delay = shortened * _jitter_ratio(window_id, pending_count)
    return max(MIN_GLANCE, delay)
