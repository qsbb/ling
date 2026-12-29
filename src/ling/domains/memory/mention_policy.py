"""有分寸的记忆策略与从句级归因门（Sprint B2）。

本模块提供纯确定性、无外部 I/O 的记忆提及策略、反应调权闭环、
本人询问时的适用范围、从句级个人事实准入以及记忆召回延迟熔断器。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Coroutine
from typing import Any, Literal, TypeVar

from ling.domains.personal_facts import (
    clause_level_personal_fact_gate as clause_level_personal_fact_gate,
)

MentionPolicy = Literal["direct", "soft_echo", "tone_only", "avoid_unless_asked"]
DecayTier = Literal["standard", "promise_slow", "scar_slow"]

T = TypeVar("T")

MENTION_POLICY_ORDER: tuple[MentionPolicy, ...] = (
    "direct",
    "soft_echo",
    "tone_only",
    "avoid_unless_asked",
)

_DECAY_HALF_LIFE_DAYS: dict[DecayTier, float] = {
    "standard": 30.0,
    "promise_slow": 90.0,
    "scar_slow": 180.0,
}

# 负向反应：尴尬、否认、不适、明确拒绝继续提及
_NEGATIVE_REACTION_RE = re.compile(
    r"(?:"
    r"别提这个|别再提|不要提|不想聊这个|不想提|别说了|翻篇"
    r"|搞错了|记错了|不是我|没有这回事|瞎说|胡说|才没有|根本不是|不是那样"
    r"|好尴尬|尴尬死|社死|太羞耻|好丢人|别揭短|揭伤疤|不舒服|戳痛处|有点难受"
    r")"
)

# 温暖确认：对得上且流露正向反馈，允许 soft_echo -> direct
_WARM_CONFIRMATION_RE = re.compile(
    r"(?:"
    r"对呀|对对|没错|是的呢|亏你还记得|居然还记得|你还记得呀|记性真好|谢谢你还记得"
    r")"
)

def effective_decay_half_life_days(tier: DecayTier) -> float:
    """返回指定衰减档位对应的有效半衰期（天）。"""
    if tier not in _DECAY_HALF_LIFE_DAYS:
        raise ValueError(f"Unknown decay tier: {tier!r}")
    return _DECAY_HALF_LIFE_DAYS[tier]


def adjust_mention_policy_from_reaction(
    current: MentionPolicy,
    user_next_reply: str,
) -> tuple[MentionPolicy, str]:
    """根据用户下一轮反应，确定性地调整记忆提及策略。

    - 检测到尴尬、否认、不适或明确拒绝（如“别提这个/不想聊这个/搞错了”）时，
      沿 ``direct -> soft_echo -> tone_only -> avoid_unless_asked`` 逐级降权；
    - 无负向信号且检测到温暖确认（如“对呀/亏你还记得”）时，
      仅允许从 ``soft_echo`` 温和升权至 ``direct``；
    - 绝不自动从 ``avoid_unless_asked`` 升权。
    """
    if current not in MENTION_POLICY_ORDER:
        raise ValueError(f"Unknown mention policy: {current!r}")

    reply = (user_next_reply or "").strip()
    if not reply:
        return current, "unchanged:empty_reply"

    if _NEGATIVE_REACTION_RE.search(reply):
        idx = MENTION_POLICY_ORDER.index(current)
        if idx >= len(MENTION_POLICY_ORDER) - 1:
            return current, "unchanged:already_avoid_unless_asked"
        demoted = MENTION_POLICY_ORDER[idx + 1]
        return demoted, "demoted:negative_reaction"

    if _WARM_CONFIRMATION_RE.search(reply):
        if current == "avoid_unless_asked":
            return current, "unchanged:avoid_unless_asked_locked"
        if current == "soft_echo":
            return "direct", "promoted:warm_confirmation"
        return current, f"unchanged:{current}"

    return current, "unchanged:neutral_reply"


def mention_policy_for_request(policy: MentionPolicy, *, asked: bool) -> MentionPolicy:
    """提及范围随本次询问变化。记录时间、证据强弱和角色措辞各自独立。"""
    if policy not in MENTION_POLICY_ORDER:
        raise ValueError(f"Unknown mention policy: {policy!r}")
    if asked and policy == "avoid_unless_asked":
        return "direct"
    if asked and policy == "tone_only":
        return "soft_echo"
    return policy


async def with_recall_budget_breaker[T](
    coro: Coroutine[Any, Any, T],
    *,
    timeout_seconds: float | None = None,
    fallback: T | None = None,
) -> tuple[T | None, bool]:
    """只在显式要求的时间到期时熔断，服务自身的超时留给调用者区分。"""
    timer = asyncio.timeout(timeout_seconds)
    try:
        async with timer:
            result = await coro
    except TimeoutError:
        if not timer.expired():
            raise
        return fallback, True
    return result, False
