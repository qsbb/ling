"""角色对一个步骤的预期。只用于内部注意力判断，不证明真实设备操作或账号权限。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

DEVICES = ("phone", "computer")
_FACTS = ("available", "in_use", "notices")
_DESCRIPTIONS = ("importance", "situation", "stop")

ATTENTION_INSTRUCTION = (
    "每个新安排都填完整的 attention 对象，内含 importance、situation、stop、phone、computer。"
    "importance 用一句话说打断这一步有何影响，"
    "situation 写眼下的具体情形，stop 写可以停下或必须回来的条件，均不超过120字。"
    "phone 和 computer 各写一个对象，available 表示方便打开聊天，in_use 表示正在用此设备，"
    "notices 表示能察觉新提醒，分别填 true、false 或未知 null，可选 purpose 简述用途。"
    "按这一步的实际预期分别判断，如投屏时在用电脑也可能不能切换。不要设查看频率或写私聊内容。"
)


def _description(value: object) -> str:
    if isinstance(value, str) and 0 < len(clean := " ".join(value.split())) <= 120:
        return clean
    raise ValueError("attention 的文字须在 1 到 120 字之间")


def plan_attention(value: object) -> dict[str, Any] | None:
    """省略的字段可继承。显式 null 表示这一步没有把握，不以父项填充。"""
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {*_DESCRIPTIONS, *DEVICES}:
        raise ValueError("attention 只能填写重要性、情形、停点与两种设备的预期")
    result: dict[str, Any] = {}
    for key, item in value.items():
        if item is None:
            result[key] = None
        elif key in _DESCRIPTIONS:
            result[key] = _description(item)
        else:
            if not isinstance(item, dict) or item.keys() - {*_FACTS, "purpose"}:
                raise ValueError(f"attention.{key} 的设备描述不合约")
            device: dict[str, object] = {}
            for name, fact in item.items():
                if fact is None:
                    device[name] = None
                elif name == "purpose":
                    device[name] = _description(fact)
                elif isinstance(fact, bool):
                    device[name] = fact
                else:
                    raise ValueError(f"attention.{key}.{name} 只接受布尔值或 null")
            result[key] = device
    return result or None


def inherit_attention(*steps: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """沿同一安排从粗到细赋值，不修改原计划，也不带入相邻步骤的设备状态。"""
    result: dict[str, Any] = {}
    for step in steps:
        for key, item in (step or {}).items():
            if key in DEVICES and item is not None:
                device = {**(result.get(key) or {}), **item}
                if "in_use" in item and item["in_use"] is not True and "purpose" not in item:
                    device.pop("purpose", None)
                result[key] = device
            else:
                result[key] = item
    return result or None


def device_options(
    step: Mapping[str, Any] | None, *, continuing: bool = False,
) -> tuple[str, ...]:
    """没察觉任何提醒就不会被动打开。察觉和实际打开可发生在不同设备上。"""
    devices = {name: (step or {}).get(name) or {} for name in DEVICES}
    known = [d for d in devices.values() if any(d.get(name) is not None for name in _FACTS)]
    if not continuing and known and all(d.get("notices") is False for d in known):
        return ()
    # Unknown on both is compatible with old plans. When a device is explicitly
    # described, don't invent a second available device to get around a restriction.
    described = any(device.get("available") is not None or device.get("in_use") is True
                    for device in devices.values())
    return tuple(
        name for name, device in devices.items() if device.get("available") is not False
        and (not described or device.get("available") is True or device.get("in_use") is True)
    )
