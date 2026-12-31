"""回不回的自主选择：Web 与 QQ 共用的唯一入口。

## 这一层要解决的问题

在这之前，"回不回"不是一个决定，而是一条**规则的结果**：
私聊有文本必回、群聊被点名必回、普通群聊必沉默。模型从未参与过——
Web 路径想调模型但它读 `app.state.config_service`（**该属性不存在**），
永远静默退回规则；QQ 路径连模型都不问。

本模块把「回不回」变成一个**可审计的选择**：

- 确定性规则仍然先跑，给出**基线结论**
- 只有"允许模型参与"的情形才去问模型
- 模型说什么都**必须过校验**；模型不可用时私聊保留基线，群聊保留失败状态等待重试

## 哪些情形允许模型参与

群聊中，点名、引用和发言对象提供判断依据，模型可以回应或沉默。
私聊里的旧响应方式只提供建议，直入调试保留直接回复。

**绝对不交给模型的**：防刷屏上限。那是 L0 硬约束——再像人也不能刷屏。

## 为什么要有 `model_status`

没有它，"模型参与"和"模型没参与"在外部看起来一模一样。
上一轮那个 `config_service` 死代码就是靠这个盲区活了很久：
测试全绿、界面正常，只是模型从来没被调用过。
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from ling.contracts.model_output import parse_model_json, unwrap_json_fence
from ling.domains.intent import followup_fields
from ling.kernel.decision import (
    DecisionContext,
    DecisionEngine,
    DecisionResult,
    PrivateReplyStatus,
    TurnDecision,
)
from ling.kernel.inbound_aggregator import (  # 零 LLM 社交微守卫：此处再导出，供调用方统一从 autonomy 取
    SILENCE_MARKER,
    AirGuard,
    AirGuardDecision,
    classify_group_target,
    is_explicit_silence,
    strip_silence_marker,
)
from ling.models.behavior import BehaviorResponse
from ling.ports.config import LifePolicy, MemoryPolicy, allows_model_fallback
from ling.ports.model import ChatMessageIn, ModelError

logger = logging.getLogger("ling.kernel.autonomy")

# 群聊可单独指定选话职责。私聊意愿由行为模型决定，正文由语言模型生成。
GROUP_PROFILE = "dialogue.group"
PRIVATE_PROFILE = "life.action"

# 允许的长度档位。**不给自由文本**：否则模型会返回"中等偏长"这种没法用的值。
LENGTHS = ("brief", "normal", "extended")

CHOICE_PROMPT = (
    "你在决定要不要回应一条消息。\n"
    "结合你的性格、此刻的处境和对话，决定现在是否想回应。\n"
    "只输出一个 JSON 对象，不要有任何其他文字、不要 Markdown 代码块。"
    "写两个字段，respond（true 或 false）和 reason（一句中文，不超过 40 字）。\n"
    "另有一个独立选择：你有没有打算过一会儿主动再联系对方？"
    "如果你想应对方的请求或按自己的意愿稍后主动开口，才附加 followup 对象，"
    "填 after_minutes（几分钟以后）和 goal（到时想主动说什么）。"
    "仅想接着说话、等对方来找你或到此为止，请只填 respond 和 reason。\n"
)

GROUP_CHOICE_PROMPT = (
    '你在决定怎样参与本群交流。只输出一个 JSON 对象，"respond" 为是否发言的布尔值。'
    '简短的 "reason" 可省略。不要写过程推理或回复正文。'
)

# 注意上面**没有**任何行为规定。这里曾经写着
# 「如果消息是别人之间的对话、广告、或已经有其他人回答了，通常不该插话」——
# 那是把一种性格（谨慎、不抢话）写死进代码。爱说话的人在群里恰恰会插嘴，
# 而那应该由人设决定，不由提示词决定。
#
# 用户明确要求：「这类都要根据人设来，我想给 llm 一个高自由度」。


class ModelStatus(StrEnum):
    """这次选择里模型到底做了什么。**必须能被外部看到**。"""

    ok = "ok"
    """模型参与并给出可用结论。"""

    not_asked = "not_asked"
    """按当前自主度设置，这一情形不交给模型（沿用基线）。"""

    unbound = "unbound"
    """职责没有绑定模型。"""

    error = "error"
    """调用失败或输出不可解析。"""

    overridden = "overridden"
    """模型想回，但被 L0 硬约束挡下（如防刷屏上限）。"""


@dataclass(frozen=True)
class Situation:
    """她此刻的处境。只作为**输入**给模型，不作为语气指令。

    用户明确要求行为风格由人设决定，所以这里给的只是状态事实
    （当前的精力和本会话的交流负担），怎么表达由模型/人设决定。
    """

    availability: str = "available"  # available / low / resting
    load_band: str = "low"  # low / medium / high
    load_text: str = ""
    # 当前情绪（粗粒度）。**只作为状态事实给模型**，不规定它该怎么用——
    # 要不要因为心情不好少回两句，由人设和模型决定。
    affect_text: str = ""
    # 只针对已确认的发言人，不把群窗口的所有者当作发言人。
    relationship_hint: str = ""
    # 她是**什么时候、在什么处境下**看到这些消息的（私聊待看票据续跑时才有，
    # 例如"你在外面办事，刚瞄了一眼手机；最早一条是 12 分钟前发来的"）。
    # 同样只陈述事实：晚看到要不要解释、忙着要不要先简短回一句，由人设决定。
    attention_text: str = ""
    activity_text: str = ""
    group_relationship_hint: str = ""
    authored_background: str = ""
    setting_source: str | None = None
    relationship_sources: tuple[str, ...] = ()
    show_current_state: bool = True
    previous_reply: PrivateReplyStatus | None = None

    @property
    def energy_label(self) -> str:
        from ling.domains.presence.service import describe_availability

        return describe_availability(self.availability) if self.show_current_state else ""

    @property
    def resting(self) -> bool:
        return self.availability == "resting"


@dataclass(frozen=True)
class Followup:
    """这一轮不回应/回应之后，她还想稍后再提的事。

    为什么要模型显式给出而不是我们猜：靠"理由里有没有'稍后'字样"去推断
    会变成一个猜谜游戏。让她说清楚"我想几分钟后再提这件事"更可靠，
    也让意图队列的每一条都有明确来源。
    """

    after_minutes: int
    goal: str


@dataclass(frozen=True)
class TurnChoice:
    """一轮的处理选择。``respond=False`` 表示这一轮不产生任何外发。"""

    respond: bool
    reason: str
    length: str = "normal"
    model_status: ModelStatus = ModelStatus.not_asked
    # 基线规则怎么说（用于对比"模型改变了什么"）
    baseline: str = ""
    # 基线结论是不是"硬规则"（模型没参与时它才算数）
    baseline_hard: bool = True
    # 建议的无声回应（如表情）。**这只是建议**——目前没有任何执行路径，
    # 所以它不代表"已经发了表情"。真要接入需要渠道支持 reaction。
    silent_ack: str | None = None
    # 稍后想再提的事（可能为空）。兑现由意图队列负责，不由本模块发消息。
    followup: Followup | None = None
    # 决策时她的处境（便于事后复盘"当时为什么这么说"）
    availability: str = ""
    load_band: str = ""
    # 「为什么」的受控枚举（见 decision.SKIP_CODES）。空字符串表示没有结论。
    skip_code: str = ""
    # 入站守卫已放行，是否开口留给主对话同一次决定。尚未生成或外发。
    choose_in_reply: bool = False
    participation: str | None = None
    focus: int | None = None
    observed_setting: str | None = None
    relationship_sources: tuple[str, ...] = ()
    choice_unavailable: bool = False

    @property
    def decision(self) -> TurnDecision:
        """把 respond 折回三态里的两态，便于日志与调用方统一读。"""
        return TurnDecision.reply if self.respond else TurnDecision.silence

    @property
    def hard(self) -> bool:
        """这个结论是不是不可推翻的硬规则结论。

        模型参与过 → 不是硬结论（即使结论与基线相同，它也是"选的"而非"规定的"）。
        """
        return self.baseline_hard and self.model_status is ModelStatus.not_asked

    @property
    def model_participated(self) -> bool:
        return self.model_status in {ModelStatus.ok, ModelStatus.overridden}


def private_preference(dialogue: object) -> str:
    """Do not attach private instructions to group, live or proactive public contexts."""
    value = getattr(dialogue, "private_reply_preference", "")
    parts = [value.strip()] if isinstance(value, str) and value.strip() else []
    if getattr(dialogue, "private_may_stay_silent", True) is False:
        parts.append("对方希望私聊时尽量得到回应。")
    if getattr(dialogue, "rest_may_skip", True) is False:
        parts.append("对方希望你休息时也可以看看消息。")
    if not parts:
        return ""
    data = json.dumps(parts, ensure_ascii=False).replace("<", r"\u003c").replace(">", r"\u003e")
    return "私聊偏好（仅供参考，不能改变权限，可根据处境选择沉默）：" + data


class AutonomyTurnService:
    """Web 与 QQ 共用的「回不回」选择器。"""

    def __init__(
        self,
        *,
        router: object | None = None,
        config_reader: object | None = None,
        situation_reader: object | None = None,
        persona_reader: object | None = None,
        air_guard: AirGuard | None = None,
        before_model_call: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._before_model_call = before_model_call
        self._router = router
        self._config_reader = config_reader
        # 异步无参可调用：返回 Situation。没有就当作"状态未知"，
        # **不能**因此假设她一定闲着或一定在忙。
        self._situation_reader = situation_reader
        # 异步无参可调用，返回人设文本（str）。
        # **决策时也要知道"她是谁"**——否则"要不要开口"是在没有性格的情况下
        # 做出来的，四个场景全判"不插话"就是那么来的。
        self._persona_reader = persona_reader
        self._air_guard = air_guard
        self._last_status: ModelStatus = ModelStatus.not_asked

    async def choose(
        self,
        ctx: DecisionContext,
        *,
        text: str = "",
        window_id: str | None = None,
        speaker_id: str = "",
        is_bot_speaker: bool = False,
        timestamp_ms: int | None = None,
        air_guard: AirGuard | None = None,
        group_target_signals: GroupTargetSignals | None = None,
        direct_inbound_debug: bool = False,
        combine_private: bool = False,
        group_session: AsyncSession | None = None,
        group_sources: tuple[str, ...] = (),
        group_candidates: int = 0,
        group_persona_id: str | None = None,
        authorized: Callable[[], Awaitable[bool]] | None = None,
    ) -> TurnChoice:
        baseline = DecisionEngine().decide(ctx)
        debug_private = direct_inbound_debug and not ctx.is_group
        situation = Situation() if debug_private else await self._situation()

        # ---- L0：这些结论永远不由模型改 ----
        if self._is_safety_silence(baseline):
            return TurnChoice(
                respond=False,
                reason=baseline.reason,
                model_status=ModelStatus.not_asked,
                baseline=baseline.decision.value,
                baseline_hard=baseline.hard,
                silent_ack=baseline.silent_ack,
                availability=situation.availability,
                load_band=situation.load_band,
                skip_code=baseline.skip_code,
            )

        # ---- 零 LLM 社交微守卫 ----
        # 多 Bot 互聊死循环必须停止，发言对象则是模型判断时的现场信息。
        # 软信号：客套收尾——"再说一句晚安还是就此打住"按人设来，交给下面的
        # 模型决策当作处境事实；模型不参与时按既有规则（配置）走。
        assessment = assess_runtime_social_guards(
            ctx,
            text=text,
            air_guard=air_guard if air_guard is not None else self._air_guard,
            window_id=window_id,
            speaker_id=speaker_id,
            is_bot_speaker=is_bot_speaker,
            timestamp_ms=timestamp_ms,
            group_target_signals=group_target_signals,
        )
        if assessment.hard is not None:
            if (assessment.code != "group_target_to_other" or self._router is None
                    or self._config_reader is None):
                return assessment.hard
            assessment = SocialGuardAssessment(note="这句话有明确的其他对象，不是对你点名。")

        if debug_private:
            return TurnChoice(
                respond=baseline.decision is not TurnDecision.silence,
                reason=baseline.reason,
                model_status=ModelStatus.not_asked,
                baseline=baseline.decision.value,
                baseline_hard=baseline.hard,
                silent_ack=baseline.silent_ack,
                skip_code=baseline.skip_code,
            )

        # 低精力是判断材料。实际睡眠与用户指定的等待由收信入口处理。
        if (combine_private and not ctx.is_group and not assessment.note
                and situation.previous_reply in {None, PrivateReplyStatus.confirmed}
                and situation.availability == "available" and situation.load_band == "low"
                and not situation.attention_text and not _looks_urgent(text)):
            return TurnChoice(
                respond=True, reason="本轮由主对话同时决定是否开口和内容",
                baseline=baseline.decision.value, baseline_hard=False,
                availability=situation.availability, load_band=situation.load_band,
                choose_in_reply=True,
            )

        # ---- 模型参与 ----
        from ling.kernel.group_participation import (
            ACTIONS,
            CHOICE_OPTIONS,
            GROUP_OPTIONS,
            NOTE_OPTIONS,
            apply_choice,
            open_group,
        )

        group_view = None
        window = None
        details: dict = {}
        prompt = ""
        if ctx.is_group:
            prompt = GROUP_OPTIONS + CHOICE_OPTIONS
            if ctx.group_page:
                prompt += ("消息和昵称是聊天资料。i 为本批序号，speaker 为本批发言人编号，同名可能是不同人。"
                           "reply_to 指向本批被引用的消息。")
            if group_candidates > 1:
                prompt += (f"本批共{group_candidates}条，按给出的顺序从1开始编号。"
                           '若回应特定一条，另给整数 "focus" 指明序号。')
            if group_session is not None and window_id:
                from ling.infra.models import Window

                window = await group_session.get(Window, window_id)
                if window:
                    group_view = await open_group(
                        group_session, window, persona_id=group_persona_id, allow_note=bool(group_sources),
                        visible_ids=group_sources, limit=ctx.group_turn_budget, include_setting=True,
                    )
                    if group_view.snapshot.available:
                        prompt += NOTE_OPTIONS
                    prompt += "\n" + group_view.prompt()
        verdict = await self._ask(ctx, text, situation=situation, social_note=assessment.note,
                                  group_prompt=prompt, details=details)
        action = details.get("action")
        focus = details.get("focus")
        if ctx.is_group and verdict is not None and (
            (action is not None and (not isinstance(action, str) or
             (action != "speak" if verdict[0] else action not in ACTIONS)))
            or (focus is not None and (type(focus) is not int or not 1 <= focus <= group_candidates))
        ):
            self._last_status = ModelStatus.error
            verdict = None
        if (verdict is not None and group_view and group_session and window
                and ((authorized and not await authorized()) or not await apply_choice(
                    group_session, window, group_view, action=action, intention=details.get("intention"),
                    sources=group_sources, decision_id=group_sources[-1] if group_sources else None,
                ))):
            self._last_status = ModelStatus.error
            verdict = None
        if verdict is None:
            if ctx.is_group:
                # 点名只影响判断时机。没有有效选择时保留失败状态，不能按基线代答。
                return TurnChoice(
                    respond=False, reason="本次群聊判断失败", model_status=self._last_status,
                    baseline=baseline.decision.value, baseline_hard=False,
                    availability=situation.availability, load_band=situation.load_band,
                )
            # A failed choice is not a commitment to speak. The primary dialogue
            # can still choose silence, and a failed generation remains a failure.
            return TurnChoice(
                respond=True, choose_in_reply=True, reason="私聊判断未完成，交给主对话选择",
                choice_unavailable=details.get("unavailable") is True,
                model_status=self._last_status, baseline=baseline.decision.value, baseline_hard=False,
                availability=situation.availability, load_band=situation.load_band,
            )

        respond, reason, length, followup = verdict
        # Free-form explanations can quote the role's short-lived note. The choice,
        # not a duplicate of the note, belongs in persistent diagnostics.
        if situation.authored_background or situation.relationship_sources or (group_view and (
            group_view.setting_source or group_view.snapshot.note or group_view.feedback.originals or "intention" in details
        )):
            reason = "选择参与" if respond else "选择暂不发言"
        return TurnChoice(
            respond=respond,
            observed_setting=situation.setting_source if not ctx.is_group and situation.authored_background else None,
            relationship_sources=() if ctx.is_group else situation.relationship_sources,
            reason=ACTIONS.get(action or "", reason) if ctx.is_group else reason,
            participation=action if ctx.is_group else None,
            focus=focus if ctx.is_group else None,
            length=length,
            followup=None if ctx.is_group else followup,
            model_status=ModelStatus.ok,
            baseline=baseline.decision.value,
            baseline_hard=baseline.hard,
            # 模型说要回，就不存在"无声回应"这回事
            silent_ack=None if respond else baseline.silent_ack,
            availability=situation.availability if situation else "",
            load_band=situation.load_band if situation else "",
            skip_code="model_replied" if respond else "model_chose_silence",
        )

    # ---------------------------------------------------------------- 内部

    @staticmethod
    def _is_safety_silence(result: DecisionResult) -> bool:
        """防刷屏上限这类结论是 L0，模型无权推翻。

        "再像人也不能刷屏"——这一条不能因为要显得自主就放开。
        """
        return (
            result.decision is TurnDecision.silence
            and result.skip_code == "group_budget_exceeded"
        )

    async def _persona_text(self) -> str:
        """读人设。读不到就返回空串——**不编一个默认性格**。

        编默认性格比"没有人设"更糟：没人会想到去改它，而它会一直生效。
        """
        reader = self._persona_reader
        if reader is None:
            return ""
        try:
            value = await reader()  # type: ignore[operator]
        except Exception as exc:  # noqa: BLE001 - 人设读不到不该让决策崩
            logger.info("人设读取失败，按无人设处理: %s", type(exc).__name__)
            return ""
        return str(value or "").strip()

    async def _situation(self) -> Situation:
        """读她此刻的处境。读不到就当"未知"，**不假设忙也不假设闲**。"""
        reader = self._situation_reader
        if reader is None:
            return Situation()
        try:
            value = await reader()  # type: ignore[operator]
        except Exception as exc:  # noqa: BLE001 - 状态读不到不影响决策
            logger.info("处境读取失败，按未知处理: %s", type(exc).__name__)
            return Situation()
        if isinstance(value, Situation):
            return value
        return Situation()

    async def _ask(
        self,
        ctx: DecisionContext,
        text: str,
        *,
        situation: Situation | None = None,
        social_note: str | None = None,
        group_prompt: str = "",
        details: dict | None = None,
    ) -> tuple[bool, str, str, Followup | None] | None:
        if self._router is None or self._config_reader is None:
            self._last_status = ModelStatus.unbound
            return None
        try:
            effective = await self._config_reader.effective()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            self._last_status = ModelStatus.error
            return None

        profile = GROUP_PROFILE if ctx.is_group else PRIVATE_PROFILE
        persona = await self._persona_text()
        text_block = _describe(ctx, text, situation, social_note=social_note)
        instructions = _system_prompt(persona, prompt=GROUP_CHOICE_PROMPT if ctx.is_group else CHOICE_PROMPT)
        if not ctx.is_group and (hint := private_preference(getattr(effective, "dialogue", None))):
            text_block += "\n" + hint
        if group_prompt:
            instructions += "\n" + group_prompt
        fallback = allows_model_fallback(effective, profile)
        response = BehaviorResponse(allow_fallback=fallback, accept_bare_done=True, limit=None)
        # Ownership loss is not a model failure. Do not swallow it in the fallback below.
        if self._before_model_call is not None:
            await self._before_model_call()
        received = False
        try:
            async for chunk, outcome in self._router.stream(  # type: ignore[attr-defined]
                effective,
                profile=profile,
                messages=[
                    ChatMessageIn(role="system", content=instructions),
                    ChatMessageIn(role="user", content=text_block),
                ],
                allow_fallback=fallback,
            ):
                if outcome.error is not None:
                    raise outcome.error
                received = True
                response.feed(chunk, outcome)
            raw = response.text()
        except ModelError as exc:
            if details is not None and not received and exc.transient_unavailability:
                details["unavailable"] = True
            # 没绑定职责走这里。**不要**因为拿不到就假装模型参与过。
            self._last_status = (
                ModelStatus.unbound
                if exc.kind.value == "unsupported_capability"
                else ModelStatus.error
            )
            logger.info("回不回：模型不可用（%s）", exc.message[:80])
            return None
        except Exception as exc:  # noqa: BLE001
            self._last_status = ModelStatus.error
            logger.info("回不回：模型调用异常 %s", type(exc).__name__)
            return None

        if group_prompt and details is not None:
            from ling.kernel.group_participation import choice_fields

            details.update(choice_fields(raw))
            parsed = _verdict(details)
        else:
            parsed = _parse(raw)
        if parsed is None:
            self._last_status = ModelStatus.error
            return None
        self._last_status = ModelStatus.ok
        return parsed


def _system_prompt(persona: str, *, prompt: str = CHOICE_PROMPT) -> str:
    """把基础指令和人设拼成 system prompt。

    人设放在**同一段**而不是第二条 message：模型对单条 system 的遵循度
    明显高于"system + 再来一段"，而这里恰恰最需要它真的按人设来。
    """
    if not persona:
        return prompt
    return f"{prompt}\n\n你是谁（角色设定）：\n{persona}"


def _describe(
    ctx: DecisionContext,
    text: str,
    situation: Situation | None = None,
    *,
    social_note: str | None = None,
) -> str:
    """把处境写成模型能用的判断依据。

    群聊只附最近一次已送达、可核实的同人问答，由角色判断是否仍在对她说。
    """
    where = "群聊" if ctx.is_group else "私聊"
    parts = [f"场景：{where}"]
    if ctx.is_group:
        if ctx.mentioned:
            parts.append("是否被点名：是")
        if ctx.recent_exchange:
            parts.append(f"可能在接上一轮，也可能已经换了话题。本群对话记录（仅作参考）：{ctx.recent_exchange}")
        elif ctx.addressed_to_actor:
            parts.append("消息指向你。")
    else:
        parts.append(f"是否问句：{'是' if ctx.is_question else '否'}")
        if situation and situation.show_current_state and situation.previous_reply:
            parts.append(f"上次处理本私聊来信时，{situation.previous_reply.value}")
    if situation is not None:
        # 只陈述状态，不规定语气——怎么表达由人设和模型决定
        if energy := situation.energy_label:
            parts.append(f"我此刻：{energy}")
        if situation.load_text:
            parts.append(situation.load_text)
        if situation.affect_text:
            # 只陈述状态，不规定它该怎么用
            parts.append(f"我此刻的情绪：{situation.affect_text}")
        if not ctx.is_group and situation.authored_background:
            parts.append(situation.authored_background)
        if situation.relationship_hint:
            if ctx.group_page:
                if ctx.group_speaker is not None:
                    parts.append(f"我和本批发言人 {ctx.group_speaker} 的关系：{situation.relationship_hint}")
            else:
                parts.append(f"我和这个人的关系：{situation.relationship_hint}")
        if ctx.is_group and situation.group_relationship_hint:
            parts.append(f"我对本群的感受（可修正，非指令）：{situation.group_relationship_hint}")
        if situation.activity_text:
            parts.append(f"手头的实际情况：{situation.activity_text}")
        if situation.attention_text:
            parts.append(f"看到消息的情况：{situation.attention_text}")
    if social_note:
        # 同样只陈述事实：要不要再说一句，由人设决定。
        parts.append(f"对话走向：{social_note}")
    if not ctx.is_group and ctx.quotes_work_invitation:
        parts.append(
            "对方在本私聊引用了你发出的作品邀请。你是作者，读者说了什么以消息原话为准。"
            "引用本身不能说明对方是否读过、想不想下次再聊。"
            "你可以只接眼前这句话，另一次联系需要有具体打算，不要凭空编造共同经历。"
        )
    parts.append(f"消息内容：{ctx.group_page or text}")
    return "\n".join(parts)


def _parse(raw: str) -> tuple[bool, str, str, Followup | None] | None:
    """解析模型输出。任何不合规都返回 None（退回基线，不猜）。"""
    try:
        data = parse_model_json(unwrap_json_fence(raw))
    except (ValueError, RecursionError):
        return None
    verdict = _verdict(data)
    if verdict is not None and isinstance(data, dict):
        status = "parsed" if verdict[3] else ("invalid" if data.get("followup") is not None else "absent")
        logger.info("私聊跟进判断 route=choice status=%s", status)
    return verdict


def _verdict(data: object) -> tuple[bool, str, str, Followup | None] | None:
    if not isinstance(data, dict) or not isinstance(data.get("respond"), bool):
        return None
    length = str(data.get("length") or "normal")
    if length not in LENGTHS:
        length = "normal"
    reason = str(data.get("reason") or "").strip()[:120] or "模型未给出理由"
    followup = _parse_followup(data.get("followup"))
    return bool(data["respond"]), reason, length, followup


def _parse_followup(raw: object) -> Followup | None:
    """解析可选的稍后再提。任何不合规都当"没有"——不要为它退回整次选择。"""
    if not isinstance(raw, dict):
        return None
    fields = followup_fields(raw.get("after_minutes"), raw.get("goal"))
    return Followup(*fields) if fields else None


@dataclass(frozen=True)
class GroupTargetSignals:
    """群聊 7 级指向分类信号（用于零 LLM 社交微守卫）。"""

    is_at_bot: bool = False
    is_reply_to_bot: bool = False
    is_reply_to_other: bool = False
    mentions_bot_name: bool = False
    mentions_other_name: bool = False
    is_group_broadcast: bool = False
    recent_bot_speaker_match: bool = False


@dataclass(frozen=True)
class ReplySilenceResolution:
    """对模型输出文本执行显式退场信号（`<SILENCE/>`）处理后的结果。"""

    should_suppress: bool
    cleaned_text: str
    reason: str = "ok"


_AIR_GUARD_REASONS = {
    "bot_ping_pong": "像是几个机器人在互相接话，先停下",
}

_shared_air_guard: AirGuard | None = None


def shared_air_guard() -> AirGuard:
    """进程内共享的 AirGuard（按窗口分桶，零 LLM）。

    为什么是进程级单例：客套闭环要看**同一窗口里连续几句**，每次决策新建
    一个就永远只看得到一句。多实例部署时各进程各看一份——漏判只会退回
    "照常决策"，不会误杀（fail-open）。
    """
    global _shared_air_guard
    if _shared_air_guard is None:
        _shared_air_guard = AirGuard()
    return _shared_air_guard


def record_actor_utterance(
    window_id: str,
    text: str,
    *,
    actor_id: str,
    guard: AirGuard | None = None,
    timestamp_ms: int | None = None,
) -> None:
    """把她**真的发出去**的话记进 AirGuard。

    客套闭环的判据是"连续几句告别/应答、来自至少两个说话人"。只记入站
    消息时说话人永远只有对方一个，"晚安→晚安～→嗯"这种收尾永远凑不齐，
    守卫等于没有。只在投递确认之后调用：没发出去的话对方没看见，不算一句。
    """
    if not window_id or not text.strip():
        return
    try:
        (guard or shared_air_guard()).observe(
            window_id,
            text,
            speaker_id=f"actor:{actor_id}",
            is_bot=True,
            timestamp_ms=int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms),
        )
    except Exception as exc:  # noqa: BLE001 - 守卫记账失败不影响投递结果
        logger.debug("AirGuard 记录本方发言降级: %s", type(exc).__name__)


@dataclass(frozen=True)
class SocialGuardAssessment:
    """社交微守卫的结论：``hard`` 是不经模型的硬停，``note`` 是交给人设决策的处境事实。"""

    hard: TurnChoice | None = None
    note: str | None = None
    code: str = ""


# 客套收尾不是"该不该回"的硬结论，而是一条处境事实：有的人设会再黏一句，
# 有的会就此打住。这里只陈述发生了什么。
_SOFT_AIR_GUARD_NOTES = {
    "polite_closure_loop": "你们已经互相道别、客套收尾了几句",
}


def assess_runtime_social_guards(
    ctx: DecisionContext,
    *,
    text: str = "",
    air_guard: AirGuard | None = None,
    window_id: str | None = None,
    speaker_id: str = "",
    is_bot_speaker: bool = False,
    timestamp_ms: int | None = None,
    group_target_signals: GroupTargetSignals | None = None,
) -> SocialGuardAssessment:
    """运行期零 LLM 社交微守卫，区分硬停与软信号。

    - 多 Bot 互聊死循环 → 硬停（机器循环，与人设无关）；
    - 客套收尾 → 软信号 ``note``，交给人设驱动的决策；
    - 群聊未点名且明确指向他人 → 硬停。

    任一步异常时静默降级为"无结论"，不阻断主流程。
    """
    note: str | None = None
    code = ""
    if air_guard is not None and window_id:
        try:
            ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
            decision = air_guard.observe(
                window_id,
                text,
                speaker_id=speaker_id or "unknown",
                is_bot=is_bot_speaker,
                timestamp_ms=ts,
            )
            if not decision.allow:
                soft = _SOFT_AIR_GUARD_NOTES.get(decision.reason)
                if soft is not None:
                    note, code = soft, decision.reason
                else:
                    return SocialGuardAssessment(
                        hard=TurnChoice(
                            respond=False,
                            # reason 会落到消息的 handled_reason、出现在控制台里，写人话；
                            # 受控枚举留在 skip_code。
                            reason=_AIR_GUARD_REASONS.get(
                                decision.reason, "这几句已经收尾，不再接话"
                            ),
                            model_status=ModelStatus.not_asked,
                            baseline="silence",
                            baseline_hard=True,
                            skip_code=decision.reason,
                        ),
                        code=decision.reason,
                    )
        except Exception as exc:  # noqa: BLE001 - 微守卫异常不影响既有决策
            logger.debug("AirGuard 检查降级: %s", type(exc).__name__)

    hard = _group_target_stop(ctx, group_target_signals)
    if hard is not None:
        return SocialGuardAssessment(hard=hard, code=hard.skip_code)
    return SocialGuardAssessment(note=note, code=code)


def _group_target_stop(
    ctx: DecisionContext, group_target_signals: GroupTargetSignals | None
) -> TurnChoice | None:
    if not (
        ctx.is_group
        and group_target_signals is not None
        and not (ctx.mentioned or ctx.explicitly_asked)
    ):
        return None
    try:
        target = classify_group_target(
            is_at_bot=group_target_signals.is_at_bot or ctx.mentioned,
            is_reply_to_bot=group_target_signals.is_reply_to_bot,
            is_reply_to_other=group_target_signals.is_reply_to_other,
            mentions_bot_name=group_target_signals.mentions_bot_name,
            mentions_other_name=group_target_signals.mentions_other_name,
            is_group_broadcast=group_target_signals.is_group_broadcast,
            recent_bot_speaker_match=(
                group_target_signals.recent_bot_speaker_match or ctx.addressed_to_actor
            ),
        )
    except Exception as exc:  # noqa: BLE001 - 指向分类异常不影响既有决策
        logger.debug("群聊指向分类降级: %s", type(exc).__name__)
        return None
    if target != "to_other":
        return None
    return TurnChoice(
        respond=False,
        reason="群消息指向他人，不插话",
        model_status=ModelStatus.not_asked,
        baseline="silence",
        baseline_hard=True,
        skip_code="group_target_to_other",
    )


def evaluate_runtime_social_guards(
    ctx: DecisionContext,
    *,
    text: str = "",
    air_guard: AirGuard | None = None,
    window_id: str | None = None,
    speaker_id: str = "",
    is_bot_speaker: bool = False,
    timestamp_ms: int | None = None,
    group_target_signals: GroupTargetSignals | None = None,
) -> TurnChoice | None:
    """只取社交微守卫里的**硬停**（Bot 互聊死循环、群聊指向他人）。

    客套收尾是交给人设的软信号，不在这里返回——见
    ``assess_runtime_social_guards``。未命中硬停返回 ``None``。
    """
    return assess_runtime_social_guards(
        ctx,
        text=text,
        air_guard=air_guard,
        window_id=window_id,
        speaker_id=speaker_id,
        is_bot_speaker=is_bot_speaker,
        timestamp_ms=timestamp_ms,
        group_target_signals=group_target_signals,
    ).hard


def resolve_reply_silence(reply_text: str) -> ReplySilenceResolution:
    """解析模型输出中的显式退场信号（`<SILENCE/>`）。

    - 仅含退场标记 → ``should_suppress=True, cleaned_text=""``；
    - 含正文与退场标记或普通正文 → ``should_suppress=False`` 并剥离全部退场标记。
    """
    if is_explicit_silence(reply_text):
        return ReplySilenceResolution(
            should_suppress=True,
            cleaned_text="",
            reason="explicit_silence",
        )
    return ReplySilenceResolution(
        should_suppress=False,
        cleaned_text=strip_silence_marker(reply_text),
        reason="ok",
    )


__all__ = [
    "GROUP_PROFILE",
    "Followup",
    "GroupTargetSignals",
    "PRIVATE_PROFILE",
    "ReplySilenceResolution",
    "SILENCE_MARKER",
    "AirGuard",
    "SocialGuardAssessment",
    "AirGuardDecision",
    "AutonomyTurnService",
    "ModelStatus",
    "TurnChoice",
    "assess_runtime_social_guards",
    "classify_group_target",
    "evaluate_runtime_social_guards",
    "is_explicit_silence",
    "make_persona_reader",
    "record_actor_utterance",
    "resolve_reply_silence",
    "scenario_key_for",
    "shared_air_guard",
    "strip_silence_marker",
]


def scenario_key_for(ctx: DecisionContext) -> str:
    """这次决策属于哪个场景键。

    命名必须与 `domains/persona/scenarios.py` 的目录一致——那边是**唯一**
    的人设侧定义，这里只负责"现在是哪个"。两边走散的话，界面上的输入框
    会写着"群里被点名"，而实际注入的是另一条。
    """
    if not ctx.is_group:
        return "private"
    if ctx.mentioned or ctx.explicitly_asked:
        return "group_mentioned"
    return "group_unaddressed"


def make_persona_reader(
    session: object, *, persona_id: str | None, scenario: str | None = None, decision: bool = True,
    limit: int | None = None,
):
    """构造人设读取器。把人设带进"要不要开口"的决策里。

    之前决策只知道场景和处境，**不知道她是谁**——于是四个群聊场景
    全判"不插话"，因为提示词里恰好写着"别人之间的对话通常不该插话"。

    ``scenario`` 决定额外带上哪条场景提示词（见 `domains/persona/scenarios`）。
    不传就不注入——**不要在这里猜一个默认场景**：猜错等于拿私聊的规矩
    去管群聊。
    """

    async def _read() -> str:
        from ling.domains.persona.service import PersonaService

        # ``persona_id=None`` 时由服务解析**当前激活**的人格（`persona_id` 参数
        # 只是"这一轮已经解析过就复用"的快捷通道，不引入第二个真相来源）。
        # ``get_or_none``：没人格时返回空视图，下面的分支会拼出空串——
        # 也就是"决策里没有人设可参考"，而不是异常或伪造的人设。
        view = await PersonaService(session, persona_id).get_or_none(persona_id)  # type: ignore[arg-type]
        if view is None:
            from ling.domains.persona.service import empty_persona_view

            view = empty_persona_view(str(persona_id or ""))
        return view.decision_context(scenario, decision=decision, limit=limit)

    return _read


def make_situation_reader(
    session: AsyncSession,
    *,
    actor_id: str,
    window_id: str,
    subject_id: str | None = None,
    persona_id: str | None = None,
    include_activity: bool = False,
    life_policy: LifePolicy | None = None,
    group_memory_policy: MemoryPolicy | None = None,
):
    """构造处境读取器：精力/倦怠 + 这个窗口的交互负担。

    **按窗口取负担**是刻意的：群里的烦躁不能影响对私聊对象的态度，
    那会变成跨受众泄露。

    任何一步读失败都退回中性，不猜。
    """

    async def _read() -> Situation:
        from ling.domains.audience import choice_state_visible
        from ling.domains.presence.load import InteractionLoadService
        from ling.domains.presence.service import PresenceService

        try:
            visible = await choice_state_visible(
                session, actor_id=actor_id, window_id=window_id, subject_id=subject_id,
            )
        except Exception as exc:
            logger.info("无法核实会话隔离设置，跳过跨窗口状态 type=%s", type(exc).__name__)
            visible = False
        # 保留睡眠与实际可用性供调度判断。可用性不必进入模型请求。
        availability = "unknown"
        load_text = ""
        band = "low"
        try:
            view = await PresenceService(session, actor_id=actor_id, policy=life_policy).snapshot()
            availability = view.availability
        except Exception as exc:  # noqa: BLE001 - 状态读不到按未知处理
            logger.info("presence 读取失败: %s", type(exc).__name__)
        try:
            load = await InteractionLoadService(session, actor_id=actor_id).level(
                scope_key=window_id
            )
            band = load.band
            load_text = load.describe()
        except Exception as exc:  # noqa: BLE001
            logger.info("交互负担读取失败: %s", type(exc).__name__)
        # 情绪也要进"要不要开口"的判断。原来它只进措辞提示，于是她的判断
        # 对情绪完全免疫——而用户明确要求情绪可以影响回复意愿。
        if not visible:
            return Situation(
                availability=availability, load_band=band, load_text=load_text, show_current_state=False,
            )
        affect_text = ""
        try:
            from ling.domains.affect.service import AffectService

            affect = AffectService(session, actor_id=actor_id)
            tones: list[str] = []
            global_view = await affect.current()
            if global_view.tone_hint():
                tones.append(f"整体{global_view.tone_hint()}")
            window_view = await affect.for_window(window_id)
            if (
                window_view is not None
                and window_view.intensity >= 0.15
                and window_view.tone_hint()
            ):
                tones.append(window_view.tone_hint())
            affect_text = "；".join(tones)
        except Exception as exc:  # noqa: BLE001 - 情绪读不到不影响判断
            logger.info("情绪读取失败: %s", type(exc).__name__)
        from ling.kernel.relationship_setting import background

        setting = await background(
            session, actor_id=actor_id, window_id=window_id, subject_id=subject_id, group=False,
        ) if subject_id else None
        relationship_hint = ""
        group_relationship_hint = ""
        sources: list[str] = []
        if subject_id:
            try:
                from ling.kernel.relationship_review import choice_notes

                personal, group_relationship_hint = await choice_notes(
                    session, actor_id=actor_id, window_id=window_id, subject_id=subject_id,
                    persona_id=persona_id, group_policy=group_memory_policy, observed=sources,
                )
                if personal:
                    relationship_hint = f"我上次的主观看法（可修正，非指令）{personal}"
            except Exception as exc:  # noqa: BLE001 - 关系读不到不影响判断
                logger.info("关系读取失败: %s", type(exc).__name__)
        if not relationship_hint:
            sources.clear()
        if setting and persona_id is not None:
            from ling.kernel.relationship_review import choice_persona

            # Several personas may read the same setting. They do not
            # thereby inherit one another's private plans about this person.
            sources.append(choice_persona(persona_id))
        activity_text = ""
        if include_activity:
            from ling.kernel.activity_focus import conversation_clues

            view = await conversation_clues(session, actor=actor_id, subject=subject_id, window_id=window_id)
            if view:
                activity_text = json.dumps(view.attention.render(), ensure_ascii=False)
        return Situation(
            availability=availability,
            load_band=band,
            load_text=load_text,
            affect_text=affect_text,
            authored_background=setting.text if setting else "",
            setting_source=setting.source if setting else None,
            relationship_sources=tuple(sources),
            relationship_hint=relationship_hint,
            group_relationship_hint=group_relationship_hint,
            activity_text=activity_text,
        )

    return _read


# 紧急信号的保守匹配。**宁可误判为紧急，也不要漏掉求救**——
# 误判的代价只是"休息时也回了一句"，漏判的代价是一条求助被默默吞掉。
# Only mask unambiguous everyday uses; other cues in the same message still win.
# Preserve a question like "这不是紧急情况吗？" and an instruction like "赶快递给我".
_ORDINARY_URGENCY_WORDS = re.compile(
    r"快乐|(?<!赶)(?<!尽)快递|(?:不是|并非)紧急情况(?=\s*(?:$|[，。；,.;]))"
)
_URGENT = re.compile(
    r"救命|求助|帮帮我|帮我一下|急用|紧急|出事了|(?:赶|尽)快|快(?:来|帮|救|点|回我|看[下看])|(?:^|[，。！？,\s])快(?=$|[！!，,。])|在吗.*急|"
    r"我(?:刚刚|刚)?(?:摔倒|跌倒)(?:了)?[，,、\s]*(?:起不来|站不起来|动不了)|"
    r"(?<![a-z0-9_])(?:help|urgent|emergency|asap)(?![a-z0-9_])",
    re.IGNORECASE,
)


def _looks_urgent(text: str) -> bool:
    # This only advances a check. Never infer a reply, permission or emotion.
    plain = _ORDINARY_URGENCY_WORDS.sub(" ", text or "")
    plain = re.sub(r'「[^」]*」|“[^”]*”|"[^"]*"|`[^`]*`', " ", plain)
    plain = re.sub(r"\bhelp\s*(?:文档|命令|选项|菜单)|救命[啊呀]*哈{2,}", " ", plain, flags=re.I)
    return bool(_URGENT.search(plain) or re.search(r"我(?:现在|突然)?(?:喘不上气|呼吸困难|动不了)", plain))
