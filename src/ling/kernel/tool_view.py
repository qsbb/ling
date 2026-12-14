"""工具视图编译器、工具急停注册表与有界工具执行预算（Sprint B4）。

本模块在调用 LLM 前完成工具权限裁剪、动态 enum 注入与急停拦截，
并在单轮工具执行期间提供确定性的去重与次数上限控制。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ling.infra.json_store import atomic_write_json, lock_json

EMERGENCY_STOP_FILENAME = "tool-emergency-stop.json"

logger = logging.getLogger(__name__)


class EmergencyStopRegistry:
    """线程/异步安全的按作用域（``global`` 或 ``window_id``）急停注册表。"""

    def __init__(self, path: Path | Callable[[], Path] | None = None) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._stopped_scopes: dict[str, datetime] = {}
        self._generations: dict[str, str] = {}

    @staticmethod
    def _normalize_scope(scope: str) -> str:
        normalized = (scope or "").strip()
        return normalized or "global"

    def _file_path(self) -> Path | None:
        return self._path() if callable(self._path) else self._path

    @classmethod
    def _read_state(cls, path: Path) -> tuple[dict[str, datetime], dict[str, str]]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, {}
        except RecursionError as exc:
            raise ValueError("急停状态文件嵌套过深") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("scopes"), dict):
            raise ValueError("急停状态文件缺少 scopes 对象")
        scopes: dict[str, datetime] = {}
        for scope, value in payload["scopes"].items():
            if scope != cls._normalize_scope(scope) or not isinstance(value, str):
                raise ValueError("急停作用域或激活时间格式无效")
            activated_at = datetime.fromisoformat(value)
            if activated_at.tzinfo is None:
                raise ValueError("急停激活时间缺少时区")
            scopes[scope] = activated_at
        generations = payload.get("generations", {})
        if not isinstance(generations, dict) or not all(isinstance(v, str) for v in generations.values()):
            raise ValueError("急停记录版本无效")
        return scopes, generations

    def permit(self, scope: str = "global") -> str | None:
        """停用后再恢复只能取得新凭证，其他会话的局部暂停不影响本会话。"""
        key = self._normalize_scope(scope)
        path = self._file_path()
        with self._lock:
            try:
                scopes, generations = (
                    self._read_state(path) if path is not None else (self._stopped_scopes, self._generations)
                )
            except (OSError, ValueError):
                return None
            if "global" in scopes or key in scopes:
                return None
            return generations.get("global", "") + "/" + generations.get(key, "")

    @contextmanager
    def _edit(self) -> Iterator[dict[str, datetime]]:
        path = self._file_path()
        if path is None:
            with self._lock:
                yield self._stopped_scopes
            return
        with lock_json(path):
            scopes, generations = self._read_state(path)
            previous = scopes.copy()
            yield scopes
            if scopes != previous:
                for key in scopes.keys() - previous.keys():
                    generations[key] = scopes[key].isoformat()
                for key in previous.keys() - scopes.keys():
                    generations[key] = previous[key].isoformat()
                atomic_write_json(path, {
                    "generations": generations,
                    "scopes": {scope: activated_at.isoformat() for scope, activated_at in scopes.items()},
                })

    def activate(self, scope: str = "global") -> None:
        """激活指定作用域的急停开关。"""
        key = self._normalize_scope(scope)
        with self._edit() as scopes:
            activated = scopes.setdefault(key, datetime.now(UTC))
            if self._file_path() is None:
                self._generations[key] = activated.isoformat()

    def clear(self, scope: str = "global") -> None:
        """解除指定作用域的急停开关。"""
        key = self._normalize_scope(scope)
        with self._edit() as scopes:
            scopes.pop(key, None)

    def snapshot(self) -> dict[str, datetime] | None:
        """返回激活作用域及时间，状态文件不可读时返回 None。"""
        path = self._file_path()
        if path is None:
            with self._lock:
                return self._stopped_scopes.copy()
        try:
            # 读小文件即可，原子替换保证读出的始终是完整的一版。
            return self._read_state(path)[0]
        except (OSError, ValueError) as exc:
            # 无法确认之前是否已急停时，按全局急停处理，避免故障悄悄恢复工具执行。
            logger.warning("急停状态不可读，按全局急停处理 path=%s type=%s", path, type(exc).__name__)
            return None

    def is_stopped(self, scope: str = "global") -> bool:
        """检查指定作用域是否处于急停状态；``global`` 急停覆盖所有作用域。"""
        key = self._normalize_scope(scope)
        scopes = self.snapshot()
        return scopes is None or "global" in scopes or key in scopes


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
