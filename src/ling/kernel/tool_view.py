"""工具视图编译器、/stop 全局急停注册表与有界工具执行预算（Sprint B4）。

本模块在调用 LLM 前完成工具权限裁剪、动态 enum 注入与急停拦截，
并在单轮工具执行期间提供确定性的去重与次数上限控制。
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from collections.abc import Mapping, Sequence
from typing import Any


class EmergencyStopRegistry:
    """线程/异步安全的按作用域（``global`` 或 ``window_id``）急停注册表。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stopped_scopes: set[str] = set()

    @staticmethod
    def _normalize_scope(scope: str) -> str:
        normalized = (scope or "").strip()
        return normalized or "global"

    def activate(self, scope: str = "global") -> None:
        """激活指定作用域的急停开关。"""
        key = self._normalize_scope(scope)
        with self._lock:
            self._stopped_scopes.add(key)

    def clear(self, scope: str = "global") -> None:
        """解除指定作用域的急停开关。"""
        key = self._normalize_scope(scope)
        with self._lock:
            self._stopped_scopes.discard(key)

    def is_stopped(self, scope: str = "global") -> bool:
        """检查指定作用域是否处于急停状态；``global`` 急停覆盖所有作用域。"""
        key = self._normalize_scope(scope)
        with self._lock:
            return "global" in self._stopped_scopes or key in self._stopped_scopes


def _extract_tool_name(tool: Mapping[str, Any]) -> str | None:
    function_block = tool.get("function")
    if isinstance(function_block, Mapping):
        name = function_block.get("name")
        return str(name) if name else None
    name = tool.get("name")
    return str(name) if name else None


def _extract_tool_properties(tool: dict[str, Any]) -> dict[str, Any] | None:
    function_block = tool.get("function")
    if isinstance(function_block, dict):
        params = function_block.get("parameters")
        if isinstance(params, dict):
            props = params.get("properties")
            return props if isinstance(props, dict) else None
    for schema_key in ("parameters", "input_schema"):
        params = tool.get(schema_key)
        if isinstance(params, dict):
            props = params.get("properties")
            if isinstance(props, dict):
                return props
    return None


def compile_tool_view(
    tools: Sequence[dict[str, Any]],
    *,
    role: str,
    allowed_tools: set[str] | None,
    dynamic_enums: dict[str, dict[str, list[str]]] | None = None,
    stop_active: bool = False,
) -> list[dict[str, Any]]:
    """按权限与急停状态裁剪工具列表，并无副作用地注入动态 enum。

    - ``stop_active=True`` 时 fail-closed 返回 ``[]``；
    - ``allowed_tools`` 为空集合时 fail-closed 返回 ``[]``；
    - 仅对命中的工具执行深拷贝，再按 ``dynamic_enums[tool_name][param_name]``
      写入非空 ``enum``，或安全移除空 ``enum`` 列表。
    """
    _ = role  # 保留角色参数供调用方显式声明视图上下文
    if stop_active:
        return []

    if allowed_tools is not None and len(allowed_tools) == 0:
        return []

    compiled: list[dict[str, Any]] = []
    for tool in tools:
        tool_name = _extract_tool_name(tool)
        if not tool_name:
            continue
        if allowed_tools is not None and tool_name not in allowed_tools:
            continue

        tool_copy = copy.deepcopy(tool)
        if dynamic_enums and tool_name in dynamic_enums:
            props = _extract_tool_properties(tool_copy)
            if props is not None:
                for param_name, enum_values in dynamic_enums[tool_name].items():
                    param_schema = props.get(param_name)
                    if not isinstance(param_schema, dict):
                        continue
                    if enum_values:
                        param_schema["enum"] = list(enum_values)
                    else:
                        param_schema.pop("enum", None)

        compiled.append(tool_copy)

    return compiled


class ToolRunBudget:
    """单轮工具调用的有界预算器：去重相同调用并限制总次数与单工具次数。"""

    def __init__(
        self,
        max_calls_per_turn: int = 4,
        max_calls_per_tool: int = 2,
    ) -> None:
        if max_calls_per_turn < 0 or max_calls_per_tool < 0:
            raise ValueError("Budget limits must be non-negative")
        self.max_calls_per_turn = max_calls_per_turn
        self.max_calls_per_tool = max_calls_per_tool
        self._total_calls = 0
        self._per_tool_calls: dict[str, int] = {}
        self._seen_calls: set[tuple[str, str]] = set()

    @staticmethod
    def canonical_args_hash(args: Mapping[str, Any] | None) -> str:
        """计算规范化参数的 SHA-256 摘要，忽略 dict 键顺序差异。"""
        payload = json.dumps(
            args or {},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @property
    def total_calls(self) -> int:
        return self._total_calls

    def calls_for_tool(self, tool_name: str) -> int:
        return self._per_tool_calls.get(tool_name, 0)

    def check_and_record(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """校验并记录一次工具调用；被拒绝时不消耗预算。"""
        args_hash = self.canonical_args_hash(args)
        signature = (tool_name, args_hash)
        if signature in self._seen_calls:
            return False, "duplicate_call"

        if self._total_calls >= self.max_calls_per_turn:
            return False, "turn_budget_exceeded"

        tool_count = self._per_tool_calls.get(tool_name, 0)
        if tool_count >= self.max_calls_per_tool:
            return False, "tool_budget_exceeded"

        self._seen_calls.add(signature)
        self._total_calls += 1
        self._per_tool_calls[tool_name] = tool_count + 1
        return True, "allowed"

    def reset(self) -> None:
        """重置当前轮次的调用计数与去重集合。"""
        self._total_calls = 0
        self._per_tool_calls.clear()
        self._seen_calls.clear()
