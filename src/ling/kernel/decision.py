"""私聊与群聊的基线选择。

窗口发言预算等可核实的约束由程序执行。私聊是否要求回应、是否可稍后处理和
模型是否愿意参与由 AutonomyTurnService 结合生效设置判断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from ling.domains.personal_facts import reported_speech
from ling.infra.group_limits import (
    MAX_MINUTES,
    RECENT_MINUTES,
    GroupLimit,
    exhausted,
    maximum,
    period,
)


class GroupAddress(StrEnum):
    """本条入站的指向依据，不代表角色已经决定回应。"""

    at_self = "at_self"
    quote_self = "quote_self"
    name = "name"
    at_other = "at_other"
    quote_other = "quote_other"
    unknown_quote = "unknown_quote"
    ordinary = "ordinary"

    @property
    def addressed(self) -> bool:
        return self in (GroupAddress.at_self, GroupAddress.quote_self, GroupAddress.name)


class TurnDecision(StrEnum):
    """这一轮她怎么处置。

    曾经有个 `defer` 成员：声明了但**没有任何代码产出或消费它**。
    而"延后"这件事在系统里已经有活的实现——`deferred_by_floor`
    （发言权仲裁）和 `deferred_attention`（注意力层）。
    三个名字表示同一个概念，迟早会有人用错那个不生效的。
    所以删掉，而不是留着"以后可能用"。
    """

    """一轮对话的四种候选（设计文档 §6.1）。"""

    reply = "reply"
    clarify = "clarify"
    silence = "silence"


class PrivateReplyStatus(StrEnum):
    """上一条私聊来信的处理结果。只传事实，不带旧消息、草稿或错误原文。"""

    generation_failed = "回复生成失败，没有发出这条回复。"
    send_failed = "回复发送失败。"
    uncertain = "回复的发送结果尚未确认。"
    partial = "平台只确认发出了部分回复。"
    confirmed = "平台已确认发出回复，不能据此判断对方是否已读。"


@dataclass(frozen=True)
class DecisionContext:
    """裁决所需的确定性事实。全部由服务端解析，模型/客户端不能伪造。"""

    is_group: bool
    # 是否被明确点名（@、回复角色消息、叫角色名）
    mentioned: bool = False
    # 这轮是直接对角色说的吗（私聊恒为 True；群聊看是否指向角色）
    addressed_to_actor: bool = False
    # 消息是否含明确指令性问句
    is_question: bool = False
    # 群内近期角色已发言次数（用于防刷屏）
    recent_actor_turns: int = 0
    # 该窗口 5 分钟内的发言次数上限
    group_turn_budget: GroupLimit = "unlimited"
    # 用户明确要求回答（"ling 你说呢"）
    explicitly_asked: bool = False
    # 消息是否只是表情/图片等无文本内容
    has_meaningful_text: bool = True
    # A prior exchange informs the model. It grants no mention or quota exemption.
    recent_exchange: str = ""
    # Already bounded and serialized as a complete, locally numbered group page.
    group_page: str = ""
    group_speaker: int | None = None
    # A verified private reply target, independent of what the reader thinks.
    quotes_work_invitation: bool = False


# 「为什么没回」的**受控枚举**。
#
# 为什么不让它自由文本：自由文本没法聚合。想问"最近她因为什么不回消息"时，
# 得到的是几十种措辞各异的句子。事实用枚举，措辞放 reason。
SKIP_CODES: frozenset[str] = frozenset(
    {
        "private_direct",  # 私聊直接对话，应当回复（不是跳过，便于统计分母）
        "clarify_no_text",  # 私聊收到无文本内容，先澄清
        "group_mentioned",  # 群里被点名/明确要求
        "group_thread_continuation",  # 接着她的话说，属于延续
        "group_no_meaningful_text",  # 纯表情/图片
        "group_budget_exceeded",  # 群内发言配额用尽
        "group_question_not_addressed",  # 泛问句，未指向她
        "group_not_addressed",  # 普通群聊，未指向她
        "model_chose_silence",  # 弹性区间里模型决定不接话
        "model_replied",  # 弹性区间里模型决定接话
        "resting",  # 她在休息/忙，这条先放着
        "access_denied",  # 出入许可拦下
        "quiet_hours",  # 勿扰时段
        "duplicate_event",  # 重复事件
        "no_meaningful_text",  # 通用：没有可回的内容
        "connector_unavailable",  # 渠道不可用，投不出去
    }
)


@dataclass
class DecisionResult:
    decision: TurnDecision
    reason: str
    # 「为什么」的机器可读结论。必须落在 SKIP_CODES 里——
    # reason 是给人看的措辞，skip_code 是拿来检索聚合的事实。
    skip_code: str = "group_not_addressed"
    # True 表示这是硬规则结论，不需要也不允许模型推翻
    hard: bool = True
    # 需要在群里"无声存在"时的建议动作（表情回应等），平台不支持则为 None
    silent_ack: str | None = None


# 明确的点名模式：@ 已在平台层剥离，这里处理文字点名
_NAMES = ("ling", "小ling", "阿岚", "灵")
_QUESTION_PATTERNS = re.compile(r"[?？]|(?:吗|呢|怎么|为什么|如何|多少|哪[个里]|是不是|能不能|可不可以)")
_EXPLICIT_ASK = re.compile(r"(ling|你)(?:来|说|回答|讲|看看)")
# 纯表情/无实质内容
_EMOJI_ONLY = re.compile(r"^[\s\U0001F300-\U0001FAFF\u2600-\u27BF~`!@#$%^&*()_\-+=<>?,./;:'\"\[\]{}|\\]+$")


def classify_text(text: str, *, display_name: str | None = None) -> tuple[bool, bool, bool]:
    """返回 (是否问句, 是否文字点名, 是否明确要求)。"""
    stripped = (text or "").strip()
    if not stripped:
        return False, False, False
    # 只有缺少运行时人设的历史调用沿用旧称呼。明确空名不再匹配任何称呼。
    names = _NAMES if display_name is None else (display_name.strip(),)
    if not names[0]:
        return bool(_QUESTION_PATTERNS.search(stripped)), False, False
    aliases = "|".join(re.escape(name) for name in names)
    calls = re.finditer(
        rf"(?:^|[\s，。！、,:：?？!])(?:{aliases})(?=$|[\s，。！、,:：?？!]|你)",
        stripped, re.IGNORECASE,
    )
    named = False
    for call in calls:
        # “他说，灵，你看看”中的称呼属于转述。后一句仍然可以直接叫她。
        prefix = stripped[:call.start()].rstrip(" \t，,：:")
        if prefix.endswith("说") and reported_speech(re.split(r"[，。！？,!?：:\n]", prefix)[-1]):
            continue
        named = True
        break
    return bool(_QUESTION_PATTERNS.search(stripped)), named, named and bool(_EXPLICIT_ASK.search(stripped))


class DecisionEngine:
    """计算基线和预算限制。是否交给模型由当前窗口的策略决定。"""

    def decide(self, ctx: DecisionContext) -> DecisionResult:
        # ---------- 私有对话：直接对角色说话 ----------
        if not ctx.is_group:
            if not ctx.has_meaningful_text:
                # 空消息在私聊里也回一句澄清，而不是沉默（沉默会被当成坏了）
                return DecisionResult(
                    decision=TurnDecision.clarify,
                    reason="私聊收到无文本内容，先问清对方想说什么",
                    skip_code="clarify_no_text",
                )
            return DecisionResult(
                decision=TurnDecision.reply,
                reason="私聊里用户直接对角色说话，必须回应",
                skip_code="private_direct",
            )

        # ---------- 群聊：硬性不答 ----------
        if not ctx.has_meaningful_text:
            return DecisionResult(
                decision=TurnDecision.silence,
                reason="群聊里的纯表情/图片不构成对角色的发问，不插话",
                skip_code="group_no_meaningful_text",
                silent_ack="react",
            )

        # 点名优先处理并豁免普通发言预算，是否回应交给模型。
        if ctx.mentioned or ctx.explicitly_asked:
            return DecisionResult(
                decision=TurnDecision.reply,
                reason="群里被点名，优先判断是否回应",
                skip_code="group_mentioned",
            )

        # 群内已刷屏：硬性不答，避免变成噪音源
        if exhausted(ctx.group_turn_budget, ctx.recent_actor_turns):
            return DecisionResult(
                decision=TurnDecision.silence,
                reason=(
                    f"本群已占用 {ctx.recent_actor_turns} 轮（含待确认）"
                    f"（{period(ctx.group_turn_budget)} 分钟上限 {maximum(ctx.group_turn_budget)}），本轮不插话"
                ),
                skip_code="group_budget_exceeded",
                silent_ack="react",
            )

        # 明确指向角色但没点名（例如接着角色的话追问）：可答
        if ctx.addressed_to_actor:
            return DecisionResult(
                decision=TurnDecision.reply,
                reason="消息接着角色的话说，属于对话延续",
                skip_code="group_thread_continuation",
                hard=False,
            )

        # 没点名但含问句：可答可不答 → 交给模型判断（弹性区间）
        if ctx.is_question:
            return DecisionResult(
                decision=TurnDecision.silence,
                reason="群聊里的泛问句，未指向角色；默认不接话，交由模型判断是否值得插话",
                skip_code="group_question_not_addressed",
                hard=False,
            )

        # 其余：硬性沉默
        return DecisionResult(
            decision=TurnDecision.silence,
            reason="群聊里的普通聊天，没有指向角色，不插话",
            skip_code="group_not_addressed",
            silent_ack="react",
        )

    @staticmethod
    def has_meaningful_text(text: str) -> bool:
        stripped = (text or "").strip()
        if not stripped:
            return False
        return not bool(_EMOJI_ONLY.match(stripped))


@dataclass
class GroupTurnBudget:
    """群内发言频率（单进程内存态；多实例需换持久化）。"""

    window_id: str
    window_seconds: int = RECENT_MINUTES * 60
    limit: int | None = None
    _marks: list[float] = field(default_factory=list)

    def mark(self, now: float) -> None:
        self._marks.append(now)
        self._prune(now)

    def count(self, now: float, *, minutes: int | None = None) -> int:
        self._prune(now)
        cutoff = now - (self.window_seconds if minutes is None else minutes * 60)
        return sum(mark >= cutoff for mark in self._marks)

    def _prune(self, now: float) -> None:
        cutoff = now - max(self.window_seconds, MAX_MINUTES * 60)
        self._marks = [m for m in self._marks if m >= cutoff]


class GroupBudgetRegistry:
    """按窗口维护群聊发言预算。"""

    def __init__(self, *, window_seconds: int = RECENT_MINUTES * 60, limit: int | None = None) -> None:
        self._budgets: dict[str, GroupTurnBudget] = {}
        self._window_seconds = window_seconds
        self._limit = limit

    def budget(self, window_id: str) -> GroupTurnBudget:
        budget = self._budgets.get(window_id)
        if budget is None:
            budget = GroupTurnBudget(
                window_id=window_id,
                window_seconds=self._window_seconds,
                limit=self._limit,
            )
            self._budgets[window_id] = budget
        return budget

    def snapshot(self, window_id: str, now: float) -> dict[str, object]:
        budget = self.budget(window_id)
        return {
            "window_id": window_id,
            "count": budget.count(now),
            "limit": budget.limit,
            "window_seconds": budget.window_seconds,
        }


__all__ = [
    "DecisionContext",
    "DecisionEngine",
    "DecisionResult",
    "GroupBudgetRegistry",
    "GroupTurnBudget",
    "TurnDecision",
    "classify_text",
]
