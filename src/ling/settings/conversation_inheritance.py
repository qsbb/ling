"""会话对话设置的逐字段继承与来源解析。

此模块只负责合并标量值；调用方仍须校验人格是否存在以及存取权限。
缺键表示继承，显式的 ``False`` 和 ``persona_id=None`` 都是覆盖值。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, TypeVar

from ling.infra.group_limits import GroupLimit, valid_limit

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ling.ports.config import EffectiveConfig

Source = Literal["global", "instance", "session"]
T = TypeVar("T")


@dataclass(frozen=True)
class ResolvedField[T]:
    value: T
    source: Source


@dataclass(frozen=True)
class ResolvedConversationSettings:
    persona_id: ResolvedField[str | None]
    private_may_stay_silent: ResolvedField[bool]
    group_attention_deferred: ResolvedField[bool]
    group_turn_budget: ResolvedField[GroupLimit]
    rest_may_skip: ResolvedField[bool]

    def apply_dialogue(self, config: EffectiveConfig) -> EffectiveConfig:
        """复制全局配置并叠加对话策略，保留其余设置。

        人格需要单独固定首次读取的内容，不能仅用 ``None`` 改写全局 ID。
        """
        return replace(
            config,
            dialogue=replace(
                config.dialogue,
                private_may_stay_silent=self.private_may_stay_silent.value,
                group_attention_deferred=self.group_attention_deferred.value,
                group_turn_budget=self.group_turn_budget.value,
                rest_may_skip=self.rest_may_skip.value,
            ),
        )


_BOOLEAN_FIELDS = frozenset(
    {
        "private_may_stay_silent",
        "group_mention_requires_reply",  # 兼容旧库中尚未清理的布尔值，解析时忽略。
        "group_attention_deferred",
        "rest_may_skip",
    }
)
_FIELDS = _BOOLEAN_FIELDS | {"persona_id", "group_turn_budget"}


def validate_conversation_overrides(overrides: Mapping[str, object]) -> None:
    """拒绝错误值，避免非法覆盖被静默当作继承。"""
    for key, value in overrides.items():
        if key not in _FIELDS:
            raise ValueError(f"不支持的对话设置字段: {key}")
        if key in _BOOLEAN_FIELDS:
            if type(value) is not bool:
                raise ValueError(f"{key} 必须是布尔值")
        elif key == "group_turn_budget":
            if not valid_limit(value):
                raise ValueError("group_turn_budget 需要不限或有效的时长和轮数")
        elif value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError("persona_id 必须是非空人格 ID 或 null")


def apply_conversation_change(
    current: dict[str, object], set_values: dict[str, object], clear_fields: list[str],
) -> dict[str, object]:
    """预览和落库共用相同校验。已退役的字段只允许读取和清除。"""
    if "group_mention_requires_reply" in set_values:
        raise ValueError("不支持的对话设置字段: group_mention_requires_reply")
    updated = {**current, **set_values}
    for field in clear_fields:
        updated.pop(field, None)
    validate_conversation_overrides(updated)
    return updated


def resolve_conversation_settings(
    config: EffectiveConfig,
    *,
    instance_overrides: Mapping[str, object] | None = None,
    session_overrides: Mapping[str, object] | None = None,
) -> ResolvedConversationSettings:
    """按会话、实例、全局顺序逐字段解析，且不修改输入。"""
    instance = {} if instance_overrides is None else instance_overrides
    session = {} if session_overrides is None else session_overrides
    validate_conversation_overrides(instance)
    validate_conversation_overrides(session)

    def choose(key: str, global_value: T) -> ResolvedField[T]:
        if key in session:
            return ResolvedField(session[key], "session")  # type: ignore[arg-type]
        if key in instance:
            return ResolvedField(instance[key], "instance")  # type: ignore[arg-type]
        return ResolvedField(global_value, "global")

    dialogue = config.dialogue
    return ResolvedConversationSettings(
        persona_id=choose("persona_id", config.persona_id or None),
        private_may_stay_silent=choose(
            "private_may_stay_silent", dialogue.private_may_stay_silent
        ),
        group_attention_deferred=choose(
            "group_attention_deferred", dialogue.group_attention_deferred
        ),
        group_turn_budget=choose("group_turn_budget", dialogue.group_turn_budget),
        rest_may_skip=choose("rest_may_skip", dialogue.rest_may_skip),
    )
