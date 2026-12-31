"""入站桥：把渠道事件跑成一轮真实对话。

**为什么需要这一层**：`connectors/qq/ingress.py` 之前只做到"验签 → 去重 →
解析身份 → 准备窗口"就返回了，不创建轮次、不调接话决策、不发送回复。
结果连接器能收到消息，用户却没法在 QQ 里真的聊天。

Web 路径（`api/routes/chat.py`）有完整的轮次流水线，但它依赖 FastAPI 的
Request/SSE。渠道入站没有 Request，所以把那段流水线抽到这里，
让渠道和 Web 共用同一套决策、上下文、生成与投递逻辑。

两条硬约束：
1. **不能绕过接话决策**：群里该沉默就沉默（`decision=silence` 不发送）
2. **不能绕过投递层**：发送走 DeliveryService，留下 Operation 与回执，
   这样"发了没有"可对账，而不是发出去就不管了
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import re
import time
import uuid
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict, cast

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from ling.audit import behavior_event
from ling.contracts.v1 import (
    InteractionEnvelope,
    LightInteractionAction,
    ReplyTarget,
)
from ling.domains.conversation.service import (
    PLATFORM_MESSAGE_ID_SCOPE,
    PLATFORM_MESSAGE_ORIGIN_SCOPE,
    UNREAD_ATTENTION_STATES,
    ConversationService,
    MessageView,
    ReplyReceiptTarget,
    ReplyReference,
    platform_message_origin_key,
)
from ling.domains.identity.service import IdentityService
from ling.domains.media.service import MediaEvidenceError, MediaEvidenceService
from ling.inbound_diagnostics import GENERATION_FAILURES
from ling.infra import group_routing
from ling.infra.group_budget import reserve_turn, settle_turn
from ling.infra.group_claims import (
    can_reverse_wake,
    direct_selection_key,
    eligible_for_group_poll,
    pending_direct_source,
)
from ling.infra.group_limits import GroupLimit, exhausted, period
from ling.infra.models import GroupArrival, IdempotencyKey, Message, Operation, Turn, Window
from ling.infra.platform_messages import media_event_key
from ling.infra.security import new_id
from ling.kernel.autonomy import (
    AutonomyTurnService,
    GroupTargetSignals,
    ModelStatus,
    TurnChoice,
    _looks_urgent,
    make_persona_reader,
    make_situation_reader,
    record_actor_utterance,
    scenario_key_for,
    shared_air_guard,
)
from ling.kernel.decision import DecisionContext, GroupAddress, classify_text
from ling.kernel.group_arrivals import group_registered, inputs_current
from ling.kernel.living_effects import flush_effects, queue_for_target, queue_incoming
from ling.kernel.living_receipts import default_onebot_origin, previous_private_reply
from ling.kernel.onebot_group_pilot import dispatch as pilot_dispatch
from ling.kernel.private_reply import TicketResume
from ling.kernel.qq_browse import QQBrowse, mentioned_card_kinds
from ling.kernel.turn import describe_turn_failure
from ling.kernel.visibility import (
    group_id_from_window_ref,
    is_group_visibility,
    is_group_window_ref,
)
from ling.logging_setup import emit_event
from ling.models.call_evidence import collect_calls, record_delivery
from ling.ops.diagnostics import ACTION_FAILURES, reason_text
from ling.ops.turn_telemetry import TURN_TELEMETRY_FILENAME, TurnTelemetryStore
from ling.ports.channel import GroupHistoryAccess
from ling.ports.config import EffectiveConfig
from ling.ports.model import DEFAULT_MODEL_TIMEOUT_SECONDS

if TYPE_CHECKING:
    from ling.config import Settings
    from ling.infra.models import Turn
    from ling.infra.security import SecretBox
    from ling.kernel.cadence import GroupInterestPlan
    from ling.kernel.inbound_intake import MixedAudioClaim
    from ling.kernel.sleep_interrupt import Wake
    from ling.models.router import ModelRouter
    from ling.ports.channel import ChannelConnector, GroupJargonAudience
    from ling.settings.window_policy import RuntimeWindowSnapshot

logger = logging.getLogger("ling.kernel.bridge")


async def _voice_delivery_still_allowed(session: AsyncSession, message: Message) -> bool:
    """Recheck the completed turn immediately before an external voice send."""
    if not message.turn_id:
        return False
    turn = await session.get(Turn, message.turn_id, populate_existing=True)
    window = await session.get(Window, message.window_id, populate_existing=True)
    if turn is None or turn.state != "completed" or window is None or window.archived:
        return False
    if is_group_visibility(window.visibility) and not await group_routing.permitted(
        session, window.id, turn_id=turn.id,
    ):
        return False
    newer_user_message = await session.scalar(
        select(Message.id)
        .where(
            Message.window_id == message.window_id,
            Message.role == "user",
            Message.sequence > message.sequence,
        )
        .limit(1)
    )
    return newer_user_message is None

# ---------------------------------------------------------------- 出站节奏/限速
#
# 依据 docs/OUTBOUND-DELIVERY-RESEARCH.md §5 P1-2：
# - AstrBot 的 1.5–3.5 秒随机停顿是**拟人节奏**，不是限速；
# - MaiBot 用"打字时长"（中文 0.3 s/字）拟人，也不是限速；
# - 两家都没有真正的令牌桶，NapCat 侧也没有频控（§4.5）。
#
# 所以这里补三件真需要的事，全部是**工程初值、未经真实会话验证**：
# 1. 段间**最小间隔 + 抖动**：避免机械节奏被识别成机器人；
# 2. 每窗口**令牌桶**：同一个人连收 5 条会烦，群里更是刷屏；
# 3. 同窗口**串行发送**：两个并发轮次不能把两段话交错着发出去。
#
# 基础间隔**复用** `chunking.PART_DELAY_SECONDS`（1.2 s）：它本来就是这个
# 用途，而且测试把它改成 0 时整套节奏（含令牌桶）一起关掉，不必另加开关。
PART_INTERVAL_JITTER = (0.85, 1.25)
SEND_BUCKET_CAPACITY = 3.0  # 每窗口突发 3 段
SEND_BUCKET_REFILL_SECONDS = 3.0  # 之后每 3 秒补 1 段
WINDOW_GATE_LIMIT = 256  # 进程内最多保留多少个窗口的闸门

# 平台事件流的静默保护，给上下文与工具留出原有余量。
TURN_WAIT_TIMEOUT_SECONDS = DEFAULT_MODEL_TIMEOUT_SECONDS + 60


def turn_wait_seconds(config: object) -> float:
    if not isinstance(config, EffectiveConfig):
        return TURN_WAIT_TIMEOUT_SECONDS
    return TURN_WAIT_TIMEOUT_SECONDS + max(0.0, config.model_timeout("dialogue.fast") - DEFAULT_MODEL_TIMEOUT_SECONDS)


async def _sleep(seconds: float) -> None:
    """段间停顿。单独抽出来是为了测试能把它换掉（不必真等）。"""
    if seconds > 0:
        await asyncio.sleep(seconds)


def _part_interval_base() -> float:
    """段间基础间隔（秒）。0 = 关掉节奏与令牌桶（测试用）。"""
    from ling.capabilities.chunking import PART_DELAY_SECONDS

    return float(PART_DELAY_SECONDS or 0.0)


class WindowSendGate:
    """一个窗口的出站闸门：**串行** + 最小间隔 + 令牌桶。

    进程内实现。跨进程的"谁在说话"由发言租约（`kernel/speak_lease.py`）管，
    但那条租约在生成结束时就释放了，而投递发生在那之后——所以发送这一层
    仍然需要自己的串行闸：两个并发轮次各自分段发送时，绝不能让同一窗口的
    两段话交错（用户看到的是 A1 B1 A2 B2）。

    跨进程的重复发送由**段级幂等**（`IdempotencyKey("delivery_part", …)`）
    挡住；这里只管节奏与顺序。
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._tokens = SEND_BUCKET_CAPACITY
        self._stamp = time.monotonic()

    async def pace(self, *, first: bool, typing_seconds: float = 0.0) -> float:
        """持锁时调用。打字与段间等待同时计时，随后再取一个令牌。

        返回实际等待秒数（只用于日志/测试断言）。
        """
        waited = 0.0
        base = _part_interval_base()
        if base <= 0:
            return waited
        if not first:
            low, high = PART_INTERVAL_JITTER
            delay = max(typing_seconds, base * random.uniform(low, high))
            await _sleep(delay)
            waited += delay
        self._refill()
        if self._tokens < 1.0:
            wait = (1.0 - self._tokens) * SEND_BUCKET_REFILL_SECONDS
            await _sleep(wait)
            waited += wait
            self._refill()
        self._tokens = max(0.0, self._tokens - 1.0)
        return waited

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = max(0.0, now - self._stamp)
        self._stamp = now
        self._tokens = min(
            SEND_BUCKET_CAPACITY,
            self._tokens + elapsed / SEND_BUCKET_REFILL_SECONDS,
        )


_SEND_GATES: dict[str, WindowSendGate] = {}


def _gate_for(window_ref: str) -> WindowSendGate:
    gate = _SEND_GATES.get(window_ref)
    if gate is None:
        if len(_SEND_GATES) >= WINDOW_GATE_LIMIT:
            _SEND_GATES.pop(next(iter(_SEND_GATES)), None)
        gate = WindowSendGate()
        _SEND_GATES[window_ref] = gate
    return gate


def reset_send_gates() -> None:
    """清空进程内闸门（测试用；生产不需要）。"""
    _SEND_GATES.clear()


def _event_message_id_hint(external_event_id: str) -> str | None:
    """从外部事件 id 里猜出平台 message_id。

    兜底用：连接器提供了 `platform_message_id_for_event` 时优先问它。
    OneBot 与 qqbot 的拼法都是 ``"<账号>:<平台 message_id>"``，
    所以取第一个冒号后面的部分。
    """
    value = str(external_event_id or "")
    if not value:
        return None
    if ":" in value:
        tail = value.split(":", 1)[1]
        return tail or None
    return value


@dataclass
class BridgeResult:
    """一次入站处理的结局（供日志与测试断言）。"""

    accepted: bool
    reason: str
    # 她**做了什么**（一句话，例如「先放着，等她刷到」）。与 ``reason``
    # （为什么这么做）刻意分开：日志层把它拼成「动作（理由）」。
    # 以前动作也写在 reason 里，日志就成了「先放着，等她刷到（群里的普通
    # 消息，先放着，等她刷到）」——同一句话说两遍。
    # 为空表示由日志层按 decision 决定（"回了" / "没接话"）。
    action: str | None = None
    subject_id: str | None = None
    window_id: str | None = None
    turn_id: str | None = None
    decision: str | None = None
    reply_text: str | None = None
    delivered: bool = False
    # 本条消息登记的媒体证据 id（图片/语音等）。空表示没有媒体。
    media_evidence_ids: list[str] = field(default_factory=list)
    # 媒体没能登记时的原因（通常是缺授权）。**不能静默忽略**。
    media_note: str | None = None
    # 看见之后怎么处置的：replied | ignored。
    # 沉默时**消息仍然落库**——"她选择不回"和"她没收到"必须能分开。
    handled_as: str | None = None
    # 分段投递：一条逻辑回复拆成几段、成功发出去几段。
    # parts_sent < parts_total 表示**部分送达**，不能对外说"发出去了"。
    parts_total: int = 0
    parts_sent: int = 0
    delivery_uncertain: bool = False
    retry_sticker: bool = False
    retry_choice: bool = False
    # Observation only. Do not use these values to authorize a send or change dispatch.
    processing_status: str | None = None
    processing_reason: str | None = None
    processing_stage: str | None = None
    processing_hard_rule: bool | None = None
    processing_setting: dict[str, str | bool | GroupLimit] | None = None
    processing_next_check_at: datetime | None = None
    processing_busy_kind: str | None = None
    processing_ticket_id: str | None = None
    processing_defer_id: str | None = None
    processing_pending_id: str | None = None
    processing_asr_id: str | None = None
    processing_message_id: str | None = None
    processing_message_ids: tuple[str, ...] = ()
    processing_observed_at: datetime | None = None


@dataclass
class _ReceiptTimes:
    """Capture fresh acknowledgements only, never an idempotent skip."""

    started: float
    first_ms: float | None = None
    last_ms: float | None = None
    delivery_ms: float | None = None
    total_ms: float | None = None
    before_generation_ms: float | None = None

    @classmethod
    def start(cls, received_at: datetime | None) -> _ReceiptTimes:
        # 入站是渠道记录的本机时间。只在生成开始时跨一次时钟，后续取单调时钟。
        now = datetime.now(UTC)
        timing = cls(time.monotonic())
        if received_at is not None and received_at.utcoffset() is not None and received_at <= now:
            timing.before_generation_ms = (now - received_at).total_seconds() * 1000
        return timing

    @property
    def reply_wait_ms(self) -> float | None:
        if self.first_ms is None or self.before_generation_ms is None:
            return None
        return self.before_generation_ms + self.first_ms

    def finish(self, delivery_started: float) -> None:
        ended = time.monotonic()
        self.delivery_ms = (ended - delivery_started) * 1000
        self.total_ms = (ended - self.started) * 1000

    def confirm(self) -> None:
        self.last_ms = (time.monotonic() - self.started) * 1000
        if self.first_ms is None:
            self.first_ms = self.last_ms


@dataclass(frozen=True)
class ReplyDelivery:
    parts_sent: int
    parts_total: int
    uncertain: bool = False
    has_operation: bool = False
    group_muted: bool = False
    confirmed_text: str = ""
    last_operation_id: str | None = None
    receipt_state: str | None = None
    reason_code: str | None = None

    @property
    def delivered(self) -> bool:
        return self.parts_total > 0 and self.parts_sent == self.parts_total


_PROVIDER_FAILURE_CODES = frozenset({
    "provider_unavailable", "provider_timeout", "provider_error", "rate_limited",
    "quota_exhausted", "unauthorized", "secret_missing",
    "model_first_response_timeout", "model_total_timeout", "global_quota_exhausted", "quota_unavailable",
})
_SAFE_GENERATION_CODES = _PROVIDER_FAILURE_CODES | {
    "unsupported_capability", "config_invalid", "cancelled", "internal",
}


class _DeliveryDiagnostic(TypedDict):
    processing_status: str
    processing_reason: str
    processing_stage: str


def _delivery_diagnostic(delivery: ReplyDelivery) -> _DeliveryDiagnostic:
    if delivery.delivered:
        return {"processing_status": "replied", "processing_reason": "delivery_confirmed", "processing_stage": "send"}
    if delivery.group_muted:
        return {"processing_status": "ignored", "processing_reason": "group_reply_delivery_disabled", "processing_stage": "send"}
    if 0 < delivery.parts_sent < delivery.parts_total:
        reason = "delivery_partial"
    elif delivery.uncertain:
        reason = "delivery_uncertain"
    else:
        reason = "delivery_not_confirmed"
    return {"processing_status": "failed", "processing_reason": reason, "processing_stage": "send"}


@dataclass
class TurnResult:
    """一轮生成跑完之后，`bridge` 需要知道的**全部**事实。

    为什么不是一个四元组：这份东西每加一项都在回答同一个问题——"她到底
    说出去没有、没说出去是因为什么"。四元组只能塞下正文/状态/表达/错误，
    于是「生成了但被发言仲裁压住」「说了 37 个字全被标记洗空」这两类
    **必须区分**的结局被压成同一个"没有可交付文本"，运维只能猜。
    """

    # 清洗过、真正可以交付的正文（空 = 这一轮没有可交付的话）
    text: str = ""
    state: str = "unknown"
    expression: dict | None = None
    # ``turn.failed`` 的 error 原样字典（code/message/retriable[/detail]）
    error: dict | None = None
    # 生成了内容但**没有对外交付**时的原因（`turn.completed` 的
    # ``suppressed_reason``：另一个窗口正在说话 / 中途失去发言权）。
    suppressed_reason: str | None = None
    # 出口清洗**之前**的原始字数：区分「模型没说话」与「说了被洗空」
    raw_chars: int = 0
    # 这一轮**生成超时**了（没有等到 turn.completed/failed）。
    # 正文可能还在路上，也可能已经落库；总之**不能记成"回了"**。
    timed_out: bool = False
    wait_seconds: float | None = None
    # 超时时已经流出来的字数（0 = 一个字都还没生成）。
    partial_chars: int = 0
    # 她想引用但 id 对不上（被降级为普通消息）。留痕，别让它静默消失。
    quote_dropped: str | None = None
    deferred: bool = False
    deferred_due_at: datetime | None = None
    deferred_id: str | None = None
    silent: bool = False
    operation_unconfirmed: bool = False
    recall_result: dict[str, str | None] | None = None
    actions: list[LightInteractionAction] = field(default_factory=list)
    reply_target: ReplyTarget | None = None
    reply_message_id: str | None = None
    parts_sent: int = 0
    parts_total: int = 0

    @property
    def suppressed(self) -> bool:
        return bool(self.suppressed_reason)


def _generation_code(result: TurnResult) -> str:
    error = result.error or {}
    detail = str(error.get("diagnostic_code") or "")
    return detail if detail in GENERATION_FAILURES else str(error.get("code") or "")


def describe_no_text(result: TurnResult) -> str:
    """轮次跑完了却没有可交付正文：**必须说出是哪一种**。

    三条完全不同的路，处置也完全不同，以前它们都只说一句
    「轮次结束但没有可交付文本（state=completed）」：

    - 被发言仲裁压住 → 另一个窗口正在说话（等内容/等租约，不是模型问题）
    - 正文被出口清洗洗空 → 只写了 ``<<看视频 m3>>`` / 半截标记（查标记）
    - 模型真的什么都没输出 → 查模型/上下文/提示词

    带 ``error`` 的那条（``state=failed``）保持原有措辞不变：它是线上
    2026-11-07 事故里唯一能据以行动的句子，改它等于把已知的锚点拔掉。
    """
    state = result.state
    code = _generation_code(result)
    if result.suppressed_reason:
        return (
            f"她生成了 {result.raw_chars} 字但没有对外交付："
            f"{result.suppressed_reason}"
        )
    if code in ACTION_FAILURES:
        return f"{ACTION_FAILURES[code]}，未发送（{code}）"
    if code in GENERATION_FAILURES:
        return f"{GENERATION_FAILURES[code]}，未进入发送"
    if code:
        return f"轮次结束但没有可交付文本（state={state}，error={code}）"
    if result.raw_chars:
        return (
            f"正文被出口清洗洗空了（原始 {result.raw_chars} 字，"
            "例如只写了「<<看视频 m3>>」这类标记或半截标记）"
        )
    return f"轮次结束但没有可交付文本（state={state}）"


def describe_delivery(delivery: ReplyDelivery) -> str:
    """投递结果按收到的回执统计。缺少回执时保留送达结果的不确定性。"""
    if delivery.delivered:
        return "已回复"
    if delivery.group_muted:
        return f"群聊回复投递已关闭（已确认 {delivery.parts_sent}/{delivery.parts_total} 段）"
    if delivery.parts_total == 0:
        return "未规划出可发送的段"
    if delivery.parts_sent > 0:
        return f"部分确认送达（{delivery.parts_sent}/{delivery.parts_total} 段）"
    status = "未确认送达" if delivery.uncertain else "未送达"
    return f"{status}（0/{delivery.parts_total} 段）"


def describe_timeout(result: TurnResult) -> str:
    """生成超时时**必须说清**"有没有东西、在哪儿"。

    三种结局完全不同，而它们以前共用同一句「轮次结束但没有可交付文本」：
    - 已经生成了一部分（且已落库）→ 正文没丢，只是还没投递；
    - 一个字都没生成 → 这一轮真的没有内容；
    - 请求了停止但收尾还没跑完 → 正文会在收尾时落库。
    """
    seconds = int(result.wait_seconds if result.wait_seconds is not None else TURN_WAIT_TIMEOUT_SECONDS)
    if result.partial_chars <= 0:
        return (
            f"生成超时（{seconds} 秒）：还没有生成任何内容，已请求停止；"
            "这一轮没有投递（不会记成已回复）"
        )
    return (
        f"生成超时（{seconds} 秒）：已生成 {result.partial_chars} 字，"
        "正文已落库、尚未投递（交给对账任务续发，不会重复发送已发段）"
    )


class WindowOriginConflictError(RuntimeError):
    """历史窗口存在无法自动判定的实例归属。"""


@dataclass(frozen=True)
class _ContactQuote:
    """Only the current turn may complete this native link when it opens the message."""

    message_id: str
    native_id: str
    quoted_id: str
    instance: str
    account: str

    async def matches(self, db: AsyncSession) -> bool:
        return self.native_id == await db.scalar(select(IdempotencyKey.result_ref).where(
            IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE, IdempotencyKey.key == self.message_id,
        ))

    async def after_read(self, db: AsyncSession, window_id: str, subject_id: str) -> None:
        from ling.infra.models import utcnow
        from ling.kernel.agenda_contact_feedback import record_native_contact_feedback

        if not await self.matches(db) or await IdentityService(db).resolve_account(self.instance, self.account) != subject_id:
            return
        window = await db.get(Window, window_id, populate_existing=True)
        source = await db.scalar(select(Message).where(
            Message.id == self.message_id, Message.window_id == window_id, Message.seen_at.is_not(None),
        ).execution_options(populate_existing=True))
        if window is not None and source is not None:
            await record_native_contact_feedback(
                db, window=window, subject_id=subject_id, source=source,
                quoted_platform_id=self.quoted_id, now=utcnow(),
            )


async def deliver_text(
    session: AsyncSession, *, connector: ChannelConnector, window_ref: str, actor_id: str,
    subject_id: str, text: str, turn_id: str | None, typing_speed: float,
    before_send: Callable[[], Awaitable[bool]], delivery_allowed: Callable[[str], Awaitable[bool]],
    proactive: dict | None = None, on_part: Callable[[Any, int, int, str], Awaitable[None]] | None = None,
    instance_key: tuple[str, str] | None = None, is_group: bool = False, debug: bool = False,
    expression: dict | None = None, actions: list[LightInteractionAction] | None = None,
    reply_target: ReplyTarget | None = None, receipt: ReplyReceiptTarget | None = None,
    receipts: _ReceiptTimes | None = None, group_max_parts: int | None = None,
    legacy_group_plan: bool = False,
) -> ReplyDelivery:
    """One plan, pacing gate, authorization and receipt loop for all conversation text."""
    from ling.capabilities.chunking import part_typing_seconds, plan_parts
    from ling.capabilities.delivery import DeliveryService, group_reply_budget
    from ling.contracts.v1 import OperationState
    from ling.ports.channel import OutboundMessage

    # 渠道硬上限：能拿到就用，拿不到让 `plan_parts` 用保守兜底。
    # 不传这个值就等于"假设渠道没有上限"——正是尾段被整条拒收的成因。
    caps = getattr(connector, "capabilities", None)
    limit = None
    if callable(caps):
        with contextlib.suppress(Exception):
            limit = int(caps().max_text_length) or None

    # 同一轮重投复用段号和开始投递时的条数上限。
    plan_id = f"plan_{turn_id}" if turn_id else f"plan_{uuid.uuid4().hex[:16]}"
    use_plan = turn_id is not None
    service = DeliveryService(session, before_send=before_send)
    saved_budget = None
    if is_group and use_plan and not legacy_group_plan:
        legacy_group_plan, saved_budget = await service.original_group_plan(plan_id)
    private_budget = None if is_group else await service.private_reply_budget(
        connector, window_ref, plan_id if use_plan else None,
    )
    budget = saved_budget or group_reply_budget(
        connector, window_ref, group_max_parts,
    )
    parts = plan_parts(
        text,
        is_group=is_group,
        max_part_chars=limit,
        max_group_parts=budget, max_private_parts=private_budget,
        legacy_group_plan=legacy_group_plan,
    )
    if not parts and actions:
        parts = [""]
    if not parts:
        return ReplyDelivery(parts_sent=0, parts_total=0)

    # 引用段已经是**核对过的真 id**：`turn._finalize` 用上下文里真的渲染
    # 出来的 `[msg_id:…]` 白名单核过一遍，连接器发之前还会再核一遍
    # "这个 id 我到底见过没有"（NapCat 对无效 reply 只会静默丢该段）。
    # 这里只负责把它塞进出站消息。
    gate = _gate_for(window_ref)
    sent = skipped = 0
    outcome = None
    attempted = 0
    uncertain = False
    sendable = parts[:budget] if is_group and not legacy_group_plan else parts
    for index, part in enumerate(sendable, 1):
        part_expression = {} if is_group and index > 1 else (expression or {})
        payload_extra = {
            **(proactive or {}),
            "reply_plan": plan_id,
            "part_ordinal": index,
            "parts_total": len(parts),
            "group_paragraphs": is_group and not legacy_group_plan,
            "group_max_parts": budget if is_group and not legacy_group_plan else None,
            **({"private_max_parts": private_budget} if private_budget is not None else {}),
            ("group_part_max_chars" if is_group else "private_part_max_chars"): limit,
            **({"reply_message_id": receipt.message_id, "reply_attempt": receipt.attempt,
                **default_onebot_origin(connector, instance_key, window_ref)}
               if receipt and receipt.message_id else {}),
        }
        async with gate.lock:
            # 节奏与令牌桶都在锁内：同一窗口的两个轮次不会交错发送。
            await gate.pace(
                first=debug or attempted == 0,
                typing_seconds=part_typing_seconds(part, typing_speed),
            )
            if not await delivery_allowed("\n".join(parts[:sent])):
                break
            outcome = await service.deliver(
                connector=connector,  # type: ignore[arg-type]
                message=OutboundMessage(
                    operation_id=f"op_{uuid.uuid4().hex[:16]}",
                    window_ref=window_ref,
                    text=part,
                    is_group=is_group,
                    # **她自己选的**表达方式。代码不再替她决定"群里就该 @"——
                    # 那是把人设的判断写死在代码里。这里只负责"选了就做到"。
                    mentions=list(part_expression.get("at") or []),
                    reply_to=part_expression.get("quote"),
                    poke_targets=list(part_expression.get("poke") or []),
                    actions=list(actions or []) if index == 1 else [],
                    reply_target=reply_target if index == 1 else None,
                ),
                actor_id=actor_id,
                subject_id=subject_id,
                payload_extra=payload_extra,
                require_proactive=proactive is not None,
                plan_id=plan_id if use_plan else None,
                part_ordinal=index if use_plan else None,
            )
            if on_part is not None:
                await on_part(outcome, index, len(parts), "\n".join(parts[:index]))
            if not outcome.skipped and outcome.delivered:
                if receipts is not None:
                    receipts.confirm()
                if is_group and receipt and turn_id:
                    await settle_turn(session, receipt.window_id, turn_id, confirmed=index, uncertain=False)
            # 每段结束就提交：已发的段与段键必须**先落库**，否则重投时
            # 看不到它们，等于幂等键不存在。
            await session.commit()

        if outcome.state is OperationState.cancelled:
            return ReplyDelivery(sent, len(parts), group_muted=True, confirmed_text="\n".join(parts[:sent]),
                                 last_operation_id=outcome.operation_id, reason_code=getattr(outcome, "reason_code", None))
        if outcome.skipped:
            if outcome.state is OperationState.succeeded:
                # 这一段上一次真的发出去过 → 跳过，但算进"已送达段数"：
                # 平台上确实有这一段，报 0/N 会误导运维。
                sent += 1
                skipped += 1
                continue
            # uncertain / 运行中：**绝不重发**（重发就是重复消息）。
            # 后面的段也不能抢跑：顺序错乱比少一段更难解释。
            uncertain = True
            emit_event(
                logger,
                logging.WARNING,
                event_name="delivery_uncertain_skipped",
                message="这一段上一次结果未知，不重发；本轮停在这里等对账",
                attributes={
                    "channel": getattr(connector, "connector_id", ""),
                    "operation_id": outcome.operation_id,
                    "part_ordinal": index,
                    "parts_total": len(parts),
                    "reason": outcome.detail[:200],
                },
            )
            break
        attempted += 1
        # `delivered` 是**唯一**判据，不再在这里另写一种拼法
        if not outcome.delivered:
            if outcome.state is OperationState.uncertain and outcome.operation_id:
                # 不确定 → **立刻对一次账**（有 id 走 get_msg，没 id 走历史比对）。
                # 查到就继续；查不到就保持 uncertain 交给周期对账，**不重发**。
                outcome = await service.reconcile(
                    connector, outcome.operation_id  # type: ignore[arg-type]
                )
                if on_part is not None:
                    await on_part(outcome, index, len(parts), "\n".join(parts[:index]))
                if outcome.state is OperationState.succeeded:
                    if receipts is not None:
                        receipts.confirm()
                    if is_group and receipt and turn_id:
                        await settle_turn(session, receipt.window_id, turn_id, confirmed=index, uncertain=False)
                await session.commit()
                if outcome.state is OperationState.succeeded:
                    if sent == 0 and debug:
                        InboundBridge._log_first_debug_delivery(turn_id)
                    sent += 1
                    continue
            uncertain = outcome.state is OperationState.uncertain
            # 「为什么没送达」的唯一权威记录：状态、错误码、第几段。
            # 不记正文——投递失败不代表可以把内容抄进日志。
            emit_event(
                logger,
                logging.WARNING,
                event_name="delivery_failed",
                message=(
                    "这一段未确认送达，停止后续段" if uncertain else "这一段没送达，停止后续段"
                ),
                attributes={
                    "channel": getattr(connector, "connector_id", ""),
                    "delivery_state": str(getattr(outcome, "state", "")),
                    "error_code": str(
                        getattr(getattr(outcome, "receipt", None), "state", "") or ""
                    ),
                    "detail": (outcome.detail or "")[:200],
                    "part_ordinal": index,
                    "parts_total": len(parts),
                    "retriable": bool(getattr(outcome, "retriable", False)),
                    "is_group": is_group,
                },
            )
            break
        if sent == 0 and debug:
            InboundBridge._log_first_debug_delivery(turn_id)
        sent += 1

    if sent < len(parts):
        # 分段投递的**汇总**：前面几段已经真的发出去了，后面的段既不重试
        # 也不补发（渠道明确拒收时盲目重发只会刷屏）。所以必须把
        # 「发了几段、还剩几段没尝试」说清楚——否则事后只能从
        # `operations` 里数行，而**没尝试发的那几段根本没有行**
        # （没有 operation / 没有回执），DB 里看不出它们存在。
        emit_event(
            logger,
            logging.WARNING,
            event_name="delivery_aborted",
            message=(
                f"投递中止：{sent}/{len(parts)} 段已发出，"
                f"剩余 {len(parts) - sent} 段没有尝试发送"
            ),
            attributes={
                "channel": getattr(connector, "connector_id", ""),
                "parts_sent": sent,
                "parts_total": len(parts),
                "parts_not_attempted": len(parts) - sent,
                "parts_skipped_already_sent": skipped,
                "is_group": is_group,
            },
        )

    return ReplyDelivery(
        parts_sent=sent, parts_total=len(parts), uncertain=uncertain, confirmed_text="\n".join(parts[:sent]),
        last_operation_id=outcome.operation_id if outcome else None,
        receipt_state=str(outcome.receipt.state) if outcome and outcome.receipt else None,
        reason_code=getattr(outcome, "reason_code", None),
    )


class InboundBridge:
    """渠道事件 → 一轮对话 → 回复。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        coordinator: object,
        connector: ChannelConnector,
        secret_box: object,
        router: object | None = None,
        test_mode_default: bool = True,
        # 群里回复是否 @ 发言人。多人说话时靠它分清在回谁。
        group_mention_on_reply: bool = True,
        # 普通私聊可独立建档，登录身份另行验证。
        auto_register_private: bool = True,
        # 这条消息只能看、不能主动回（准入判定的 `observe_only`）。
        # 与 `_defer_group_attention` 的区别：那个是**配置**说"群消息先放着"，
        # 这个是**这条消息**没有回复资格——哪怕配置允许立即回，也不该开口。
        observe_only: bool = False,
        reply_when_addressed: bool = False,
        # 由可信路由或网关传入稳定实例身份，不从账号命名空间推断。
        trusted_instance_key: tuple[str, str] | None = None,
        # ``None`` = 用**当前激活**的人格（`domains/persona/current.py`，
        # 真相来源是已发布配置的 `persona_id`）。写死一个 id 等于"在设置里
        # 切换人格之后，入站消息仍然按旧人格处理"。
        persona_id: str | None = None,
        actor_id: str = "actor_ling",
        settings: Settings | None = None,
        # 本进程有没有在跑私聊待看票据循环（`kernel/attention_tickets_runtime`）。
        # **没有循环就绝不把消息放进票据**——收下了却没人去看，等于丢消息。
        attention_tickets: bool = False,
        audio_claim: MixedAudioClaim | None = None,
        managed_receivers: set[group_routing.ManagedReceiver] | None = None,
        verified_group_event: str | None = None,
    ) -> None:
        self._group_arrival: GroupArrival | None = None
        self._managed_receivers = managed_receivers or set()
        self._verified_group_event = verified_group_event
        self._audio_claim = audio_claim
        self._settings = settings
        self._attention_tickets = attention_tickets
        self._ticket: TicketResume | None = None
        # 票据续跑时这一段一起看的消息（最后一条之外的那些）。投递前的撤回
        # 检查要覆盖它们：对方撤回了其中一条，基于它写的回复也不该再发。
        self._merged_message_ids: tuple[str, ...] = ()
        self._mention_ids: tuple[str, ...] = ()
        self._session = session
        self._coordinator = coordinator
        self._connector = connector
        # 「回不回」需要模型参与（可选）。没有 router 时退回确定性规则，
        # 但**会如实标记 model_status**，不再静默。
        self._router = router
        # 配置读失败时的兜底。默认延后——见 _defer_group_attention 的说明。
        self._group_attention_deferred = True
        self.direct_inbound_debug = False
        self._secret_box = secret_box
        self._test_mode_default = test_mode_default
        self._group_mention_on_reply = group_mention_on_reply
        self._auto_register_private = auto_register_private
        self._independent_contact = False
        self._observe_only = observe_only
        self._reply_when_addressed = reply_when_addressed
        self._trusted_instance_key = trusted_instance_key
        self._legacy_message_origin: str | None = None
        self._default_persona_id = persona_id
        self._persona_id = persona_id
        self._actor_id = actor_id
        self._runtime_snapshot: RuntimeWindowSnapshot | None = None
        self.diagnostic_addressed: bool | None = None
        self.diagnostic_message_id: str | None = None
        self.diagnostic_turn_id: str | None = None
        self.diagnostic_wake_source_id: str | None = None
        self.diagnostic_stage: str = "processing"

    async def handle(
        self,
        envelope: InteractionEnvelope,
        *,
        resume_message_id: str | None = None,
        resume_window_id: str | None = None,
        # 私聊待看票据到期后的续跑（与语音转写续跑共用 resume_* 两个参数）。
        ticket: TicketResume | None = None,
    ) -> BridgeResult:
        self._ticket = ticket
        # Group input uses its own address, mention chain and visibility. A
        # private ticket's aggregation / recovery must never be applied here.
        group_ticket = ticket if ticket and ticket.group_address else None
        if group_ticket:
            await group_ticket.require_current(self._session)
            ticket = None
        received_at = envelope.received_at if resume_message_id is None else None
        if ticket is not None:
            received_at = ticket.single_received_at
            self._merged_message_ids = tuple(
                mid for mid in ticket.message_ids if mid != resume_message_id
            )
        # 1) 通过出入许可的发信人可以独立对话。只有证明匹配才能使用登录身份。
        # 群聊判定走**唯一实现**（`kernel/visibility.py`）。原来是
        # `":group:" in window_ref` 的**子串**匹配，会把
        # `onebot:private:group:123` 这类私聊标识误判成群聊——而这个值下面
        # 还要决定往 `Window.visibility` 写什么，所以错误会落进数据库，
        # 之后 turn.py / worker.py 全都跟着错。
        is_group = is_group_window_ref(envelope.window_ref)
        if group_ticket and not is_group:
            raise WindowOriginConflictError("群提醒不能在私聊中继续")
        identity = IdentityService(self._session)
        prepared_route: tuple[Window, bool] | None = None
        if (is_group and self._trusted_instance_key and self._trusted_instance_key[0] == "onebot"
                and pilot_dispatch.get() is None and envelope.receiver_account_ref
                and envelope.receiver_account_ref == getattr(self._connector, "configured_account_id", None)):
            if resume_message_id and resume_window_id:
                if not await group_routing.permitted(self._session, resume_window_id, source_id=resume_message_id):
                    return BridgeResult(
                        accepted=True, reason="原群接收入口已变化", window_id=resume_window_id,
                        processing_status="ignored", processing_reason="group_route_changed", decision="record_only",
                    )
            elif not resume_window_id and (owner := await identity.owner_subject_id()):
                # Determine the receiving route before provisioning a speaker.
                # A second account belonging to this actor must not become a new friend.
                prepared_route = await self._ensure_window(subject_id=owner, envelope=envelope, is_group=True)
                entry, _ = prepared_route
                self._group_arrival = await group_routing.arrive(
                    self._session, entry, envelope, native_id=self._platform_message_id(envelope),
                    known=self._managed_receivers, verified_event=self._verified_group_event,
                )
                arrival = self._group_arrival
                if arrival and not arrival.admitted:
                    return await self._record_group_copy(entry, envelope, arrival)
                if arrival and arrival.message_id and not await group_routing.permitted(
                    self._session, entry.id, arrival_id=arrival.id,
                ):
                    return BridgeResult(
                        accepted=True, reason="原收件仅供查阅，参与入口已变化", window_id=entry.id,
                        processing_status="ignored", processing_reason="group_route_changed", decision="record_only",
                    )
        private_path = None
        connector_id = getattr(self._connector, "connector_id", "")
        if not is_group and connector_id in {"onebot", "qqbot"}:
            private_path = (
                self._trusted_instance_key[1] if self._trusted_instance_key else "",
                getattr(self._connector, "configured_account_id", "") or "",
            )
        subject_id = await identity.resolve_account(
            envelope.connector_instance, envelope.account_ref or "", private_path=private_path,
            pin_route=connector_id == "onebot" and not (resume_message_id or ticket),
        )
        self._private_path = private_path
        self._independent_contact = not is_group and subject_id is None
        if subject_id is None and (is_group or self._auto_register_private):
            name = envelope.sender_nickname or getattr(envelope, "sender_name", None)
            subject_id = await identity.resolve_or_provision(
                envelope.connector_instance, envelope.account_ref or "",
                display_name=name, independent_only=not is_group,
            )
            if subject_id is None and private_path:
                subject_id = await identity.separate_private_contact(
                    envelope.connector_instance, envelope.account_ref or "", private_path, display_name=name,
                )
        if subject_id is None:
            return BridgeResult(
                accepted=False,
                reason="渠道账号尚未绑定到已证明的自然人，需走绑定流程",
                processing_status="ignored", processing_reason="identity_not_bound",
                processing_hard_rule=True,
            )

        # 1.5) 名字旁路：把这次看到的**昵称**同步进 `subjects.display_name`。
        #
        # 为什么需要：上面两处建号只在"没绑过"时跑（`resolve_or_provision`），
        # 已绑定的主人/管理员走的是 `resolve_account`，**永远进不去**——于是
        # 名字一写进库就固定不变。这正是"群名片不要固定不变"要修的那一半：
        # 会话标题、历史署名读的都是这一列，不更新它们就永远叫旧名字。
        #
        # 为什么只传昵称：`subjects.display_name` 是**人级**列，群名片是群级
        # 字段；用它写人级列会让同一个人在 A/B 群之间来回抖（跨群污染）。
        # 群里"此刻该叫这个名片"由当轮上下文负责（见下面 `sender_name` 的透传）。
        #
        # 为什么放在 subject_id 判空**之后**：没有 subject 就没有可写的行，
        # 而这条分支本来就整条不收，名字也就无从谈起。
        #
        # 它是**旁路**，不是前置条件：`observe_display_name` 内部吞异常并用
        # SAVEPOINT 包住写库（失败不会把调用方事务标成待回滚），所以
        # "改名失败"绝不会变成"这条消息拒收"。建号那一步
        # （`resolve_or_provision`）内部已经 flush 过，这里 SAVEPOINT 里只有
        # 名字这一步的读写。
        await identity.observe_display_name(
            envelope.connector_instance,
            envelope.account_ref or "",
            nickname=envelope.sender_nickname,
            sender_name=envelope.sender_name,
            subject_id=subject_id,
        )

        # 2) 窗口：群聊按**群**共享，不按发言人区分。
        #
        # 群窗口归属**主人**，不是"谁先说话谁拥有这个群"：
        # 原来用发言人的 subject 建群窗口，第一个说话的人（可能是陌生人）
        # 就成了这个窗口的主人，之后任何读 window.subject_id 的地方
        # （关系、主动推送、意识）都会用错人。
        window_subject = subject_id
        if is_group:
            window_subject = await identity.owner_subject_id() or subject_id
        from ling.settings.window_policy import runtime_window_snapshot_in_session

        async with self._session.begin_nested():
            if resume_window_id is None:
                window, window_created = prepared_route or await self._ensure_window(
                    subject_id=window_subject, envelope=envelope, is_group=is_group
                )
            else:
                window = await self._resume_window(
                    window_id=resume_window_id,
                    subject_id=window_subject,
                    envelope=envelope,
                    is_group=is_group,
                )
                window_created = False
            runtime_snapshot = await runtime_window_snapshot_in_session(
                self._session, self._config_service(), window.id
            )
            if window_created:
                window.persona_id = str(runtime_snapshot.resolved.persona_id.value or "")
                await self._session.flush()

        client_turn_id = envelope.external_event_id
        legacy_origin = None
        self._legacy_message_origin = None
        if window.origin_status == "unknown" and self._trusted_instance_key is not None:
            # 同一历史窗口内，两个实例的外部事件号可能完全相同。轮次和媒体
            # 证据使用同一个有来源的键，渠道协议仍使用原始事件号。
            legacy_origin = platform_message_origin_key(
                self._trusted_instance_key, envelope.window_ref,
                getattr(self._connector, "configured_account_id", None),
            )
            client_turn_id = media_event_key(client_turn_id, legacy_origin)
            if resume_message_id is None:
                # 续跑不能替来源不明的历史消息补认当前实例。
                self._legacy_message_origin = legacy_origin
        if not is_group and not self._independent_contact and window.platform_identity is not None:
            # Equivalent OneBot transports may provision a different namespace
            # binding for the same verified native peer. The existing private
            # window retains its established subject and access scope.
            subject_id = window.subject_id
        self._runtime_snapshot = runtime_snapshot
        self.direct_inbound_debug = self._ticket is None and runtime_snapshot.config.dialogue.direct_inbound_debug
        self._persona_id = runtime_snapshot.persona
        has_new_audio = resume_message_id is None and any(
            part.modality.value == "audio" for part in envelope.parts
        )

        # envelope.parts 是契约里的 InputPart，只有 text 段进正文
        text = "".join(
            part.text or "" for part in envelope.parts if part.modality.value == "text"
        ).strip()
        # The human label is not authored speech. Attention/merging uses the original
        # CQ machine text; UI and explicitly quoted metadata have a separate projection.
        display_text = (text if envelope.attachments else envelope.display_text or text).strip()
        from ling.kernel.continuity_commands import read_command

        command = read_command(text) if window.channel in {"onebot", "qqbot"} else None
        enter_ticket = ticket is None and self._should_ticket(
            is_group=is_group,
            command=command,
            resume_message_id=resume_message_id,
            has_new_audio=has_new_audio,
        )
        if not has_new_audio and not enter_ticket:
            await self._session.commit()
        decision_ids: set[str] | None = None
        if ticket is not None:
            # 决策与生成使用同一批仍可见的完整原文。
            # 落库那一行保留它自己的原文（`display_text`），不被合并文本覆盖。
            # 进票据的消息本来就不是控制命令（见 `_should_ticket`）。
            command = None
            text, display_text, decision_ids = await self._ticket_texts(
                window.id, ticket.message_ids, resume_message_id, fallback=text
            )
        # 连接器插入的媒体标记留在上下文里。判断用户写没写正文时只看可读文字。
        readable = _MEDIA_MARKERS.sub("", text).strip()

        # A group member sharing a file is an ordinary social event even without
        # words. Keep its real machine text/ID; only the chooser sees the label.
        share_hint = ""
        if is_group and not readable and envelope.attachments and all(a.kind == "file" for a in envelope.attachments):
            from ling.domains.conversation.service import file_share_observation

            share_hint = file_share_observation(envelope.display_text or "[文件]")
            readable = "群友分享了文件"
        # 媒体必须在文本判断**之前**登记，否则纯图片消息会被整条丢掉，
        # 连"收到过一张图"都留不下痕迹，描述任务也就无从捡起。
        media_ids, media_note = await self._ingest_media(
            envelope,
            subject_id=subject_id,
            window_id=window.id,
            source_event_id=client_turn_id,
            # 群窗口的 subject_id 是**主人**（见上面 window_subject 的取值）：
            # 主人授权一次 media.inbound，群里谁发的图都能被描述。
            # 私聊窗口下两者本来就是同一个人。
            owner_subject_id=window.subject_id,
        )

        self._attachment_evidence_ids = media_ids
        reply_reference = None
        if envelope.reply_to:
            quoted = await ConversationService(self._session).quoted_message(
                window.id, envelope.reply_to
            )
            from ling.domains.conversation.attachments import quoted_attachments

            items = await quoted_attachments(
                self._session, window_id=window.id, actor_id=self._actor_id,
                message_id=quoted.message_id, envelope=envelope,
            ) if quoted is not None and quoted.retracted_at is None else ()
            reply_reference = ReplyReference(envelope.reply_to, quoted if items is not None else None, attachments=items or ())
        # 已读后撤回的群消息仍可作为历史呈现，不能再作为本次点名的凭据。
        original = reply_reference.message if reply_reference else None
        if is_group and original and original.retracted_at is not None:
            original = None
        quoted_id = original.message_id if original and original.role == "user" else None
        replied_to_actor = bool(original and original.role == "actor")

        # 「是不是冲她说的」要在"有没有可读文本"**之前**算：
        # 只有 @ 没有正文是真实场景，先按"没文本"拒掉就永远等不到补充。
        # OneBot only sets display_text when a protocol @ names an individual.
        # Keep that evidence on resumed voice messages, where the raw event is gone.
        targets_other = (
            is_group and window.channel in {"onebot", "qqbot"}
            and (envelope.platform_mentions_people if envelope.platform_mentions_people is not None
                 else envelope.display_text is not None)
            and not envelope.mentions_actor
        )
        # 引用是原件关系。另有明确 @ 对象时，不能把被引作者当作被点名人。
        address = self._address_basis(
            envelope, text, targets_other=targets_other,
            replied_to_actor=replied_to_actor, quoted_other=quoted_id is not None,
        )
        addressed = address.addressed
        if is_group:
            self.diagnostic_addressed = addressed
        observe = self._observe_only and not (
            self._reply_when_addressed and envelope.mentions_actor
        )
        from ling.domains.media.routing import VISUAL_KINDS

        openable_kinds = VISUAL_KINDS | {"forward", "link"}
        incoming_visual = any(a.kind in VISUAL_KINDS for a in envelope.attachments)
        quoted_visual = bool(reply_reference and any(a.kind in VISUAL_KINDS for a in reply_reference.attachments))
        card_mentioned = bool(mentioned_card_kinds(text))
        incoming_openable = any(a.kind in openable_kinds for a in envelope.attachments)
        quoted_openable = bool(reply_reference and any(a.kind in openable_kinds for a in reply_reference.attachments))
        effective = runtime_snapshot.config.for_window(window, self._trusted_instance_key)
        browse = QQBrowse.create(
            window, envelope.receiver_account_ref, self._connector,
            cast("ModelRouter | None", self._router), effective,
            secret_box=cast("SecretBox | None", self._secret_box),
            timezone=self._settings.user_timezone if self._settings else None,
            group_media_turn=is_group and (incoming_openable or quoted_openable or card_mentioned),
        ) if command is None and not observe else None
        if (browse is not None and not is_group and not (incoming_openable or quoted_openable or card_mentioned)
                and not await browse.viewport.has_recent_openable(self._session)):
            browse = None
        if browse is not None:
            browse.question = text
            browse.current_mid = self._platform_message_id(envelope)
            browse.quoted_mid = envelope.reply_to
            browse.address = address
            browse.preselected = is_group and not browse.native_tools
        # A selected group may be readable even when sending is disabled.
        # In that case the reply turn (including native browsing) will never run.
        group_browse = (browse is not None and is_group and browse.native_tools
                        and (not group_ticket or effective.dialogue.group_reply_delivery_enabled))
        if browse is not None and (envelope.attachments if is_group else incoming_visual) and not readable:
            # Pure media is visible, not a mandate to generate or fetch.
            readable = "群友分享了一项内容" if is_group else "对方发来了图片或视频"

        from ling.domains.speech.transcription import (
            TranscriptionError,
            can_auto_transcribe,
            create_job,
            lock_scope,
        )
        from ling.kernel.voice_quotes import (
            choose_to_listen,
            inspect_quoted_voice,
            make_quote_source,
        )

        audio = self._audio_claim
        # 引用的录音可能在重投前撤回。即使不需要再问，也先确认当前消息仍属原发送者与窗口。
        if not has_new_audio and audio and audio.reference:
            await audio.begin(envelope, window, subject_id)
        audio_ids: list[dict[str, str]] = []
        quoted_source = None
        if (
            reply_reference is not None and not has_new_audio and not is_group
            and not self._observe_only and getattr(self._connector, "connector_id", None) == "onebot"
        ):
            from ling.kernel.inbound_intake import _connector_event_scope

            source = make_quote_source(
                envelope.external_event_id, reply_reference.platform_id, envelope.connector_instance,
                recall_scopes=sorted({
                    _connector_event_scope(envelope.connector_instance, key, recall=True)
                    for key in (self._trusted_instance_key, None)
                }),
            )
            if source is not None:
                if legacy_origin:
                    source["message_origin"] = legacy_origin
                voice = await inspect_quoted_voice(
                    self._session, source, actor_id=self._actor_id, window_id=window.id,
                    subject_id=subject_id, namespace=envelope.connector_instance,
                )
                if voice is not None and voice.items and resume_message_id is None:
                    if enter_ticket and audio and not audio.started:
                        await audio.begin(envelope, window, subject_id)
                    await self._session.commit()
                    router = cast("ModelRouter | None", self._router)
                    if await choose_to_listen(router, runtime_snapshot.config, readable):
                        await lock_scope(self._session, f"asr:quote:{window.id}:{source['event_id']}")
                        voice = await inspect_quoted_voice(
                            self._session, source, actor_id=self._actor_id, window_id=window.id,
                            subject_id=subject_id, namespace=envelope.connector_instance,
                        )
                        if voice is not None and voice.items:
                            audio_ids = voice.items
                            quoted_source = source
                if voice is not None and (
                    voice.text or voice.items or not reply_reference.attachments
                    or any(a.kind == "audio" for a in reply_reference.attachments)
                ):
                    note = "引用了一条尚未转写的语音" if voice.items and not audio_ids else voice.note
                    reply_reference = replace(
                        reply_reference,
                        message=reply_reference.message if voice.text or reply_reference.attachments else None,
                        voice_text=voice.text, voice_note=note,
                    )

        if has_new_audio:
            svc = MediaEvidenceService(self._session, actor_id=self._actor_id)
            for eid in media_ids:
                evidence = await svc.get(eid, window_id=window.id)
                if evidence is not None and evidence.kind == "audio":
                    audio_ids.append({"evidence_id": eid, "ref": evidence.media_ref})
        # 结束占位与登记转写作业或票据在同一事务中。丢失处理权的旧判断不能交付。
        if not has_new_audio and audio and audio.started:
            await audio.finish()
        if not (audio and audio.reference) and not group_browse and audio_ids and can_auto_transcribe(
            is_group=is_group,
            mentions_actor=envelope.mentions_actor,
            may_reply=not self._observe_only,
            reply_when_addressed=self._reply_when_addressed,
        ):
            payload = {
                "audio": audio_ids, "text": readable, "envelope": envelope.model_dump(mode="json"),
                "channel": getattr(self._connector, "connector_id", "onebot").split(".")[0],
                "trusted_instance": (
                    {"scope": self._trusted_instance_key[0], "instance_id": self._trusted_instance_key[1]}
                    if self._trusted_instance_key is not None else None
                ),
            }
            if legacy_origin:
                payload["message_origin"] = legacy_origin
            if quoted_source is not None:
                payload["quoted_voice"] = quoted_source
            try:
                job = await create_job(
                    self._session, window_id=window.id, subject_id=subject_id,
                    actor_id=self._actor_id,
                    request_key=f"{envelope.connector_instance}:{client_turn_id}",
                    mode="send", config=runtime_snapshot.config, payload=payload,
                )
                if job.source_message_id:
                    await self._remember_platform_message_id(job.source_message_id, envelope)
                await self._session.commit()
                return BridgeResult(accepted=True, reason="语音识别已排队", decision="deferred_attention",
                                    subject_id=subject_id, window_id=window.id, media_evidence_ids=media_ids,
                                    processing_status="waiting", processing_reason="asr_queued",
                                    processing_message_id=job.source_message_id, processing_asr_id=job.id)
            except TranscriptionError as exc:
                if not readable and not envelope.attachments:
                    return BridgeResult(accepted=False, reason=str(exc), subject_id=subject_id,
                                        window_id=window.id, media_evidence_ids=media_ids,
                                        processing_status="failed", processing_reason="asr_failed",
                                        processing_stage="processing")
                media_note = media_note or str(exc)

        if has_new_audio:
            if audio and command is None and _MEDIA_MARKERS.sub("", text).strip():
                resume_message_id = await audio.begin(envelope, window, subject_id)
            elif audio and audio.reference:
                from ling.kernel.inbound_intake import AudioClaimLost

                raise AudioClaimLost
            await self._session.commit()

        # 单条失败重试延用原件。即使后来切换到后台处理，也不能多写一条。
        user_sent_voice = has_new_audio or (resume_message_id is not None and self._ticket is None)
        retry_source = None
        if is_group and resume_message_id is None:
            retry_source = await pending_direct_source(
                self._session, window.id, subject_id, direct_selection_key(client_turn_id),
            )
        earlier: Message | None = None
        reverse_woke = False
        if (
            is_group and envelope.mentions_actor and not observe
            and not text.strip() and not media_ids and not has_new_audio
            and resume_message_id is None
        ):
            from ling.domains.attention.service import AWAITING_MENTION
            from ling.infra.models import utcnow
            from ling.kernel.inbound_aggregator import InboundTurnItem
            from ling.kernel.inbound_intake import (
                envelope_to_inbound_item,
                prepare_aggregated_inbound,
            )

            moment = envelope.received_at or utcnow()
            # A retry of the same @ must retain the original input even after it was seen.
            prior_turn = await self._session.scalar(select(Turn.id).where(
                Turn.window_id == window.id,
                Turn.client_turn_id == client_turn_id[:128],
            ))
            wake_candidate = select(Message).where(
                Message.window_id == window.id,
                Message.role == "user",
                Message.sender_subject_id == subject_id,
                Message.handled_reason.is_distinct_from("media_only_no_turn"),
            )
            if prior_turn is not None or retry_source:
                earlier = await self._session.scalar(wake_candidate.where(
                    Message.turn_id == prior_turn if prior_turn else Message.id == retry_source,
                ).with_for_update())
                if earlier is None or earlier.retracted_at is not None or earlier.memory_hidden_at is not None:
                    return BridgeResult(
                        accepted=True, reason="反向唤醒的原消息已撤回或不可用",
                        subject_id=subject_id, window_id=window.id, turn_id=prior_turn,
                        decision="silence", handled_as="ignored",
                        processing_status="ignored", processing_reason="wake_source_unavailable",
                        processing_hard_rule=True,
                    )
                text = earlier.text
                readable = _MEDIA_MARKERS.sub("", text).strip()
                reverse_woke = True
            elif await can_reverse_wake(self._session, window.id):
                earlier = await self._session.scalar(wake_candidate.where(
                    Message.attention_state == "unseen",
                    eligible_for_group_poll(),
                    Message.retracted_at.is_(None),
                    Message.memory_hidden_at.is_(None),
                ).order_by(Message.sequence.desc()).limit(1).with_for_update())
            if (not reverse_woke and earlier is not None and earlier.handled_reason != AWAITING_MENTION
                    and _MEDIA_MARKERS.sub("", earlier.text).strip()):
                item = envelope_to_inbound_item(envelope, is_bare_at=True)
                item = replace(item, timestamp_ms=int(moment.timestamp() * 1000))
                prior = InboundTurnItem(
                    text=earlier.text, sender_id=item.sender_id, message_id=earlier.id,
                    timestamp_ms=int(earlier.created_at.timestamp() * 1000),
                )
                prepared = prepare_aggregated_inbound([item], recent_unconsumed=[prior])
                if prepared.reverse_woke:
                    text = prepared.merged.text
                    readable = _MEDIA_MARKERS.sub("", text).strip()
                    reverse_woke = True
        if retry_source:
            resume_message_id = retry_source
        wake_source = earlier if reverse_woke else None
        if wake_source is not None:
            self.diagnostic_wake_source_id = wake_source.id
            resume_message_id = wake_source.id
            display_text = wake_source.text

        # 群里被 @ 但**没有正文**：等对方补一句。
        # QQ 里「先 @ 再发正文」很常见，立刻决策只能看到孤零零一个 @。
        bare_mention = is_group and addressed and not observe and not text.strip() and not media_ids
        if bare_mention and self.direct_inbound_debug:
            text = readable = "（对方点名叫你，尚未说明来意。）"
        elif bare_mention:
            from ling.domains.attention.service import AWAITING_MENTION, GroupAttentionScheduler
            from ling.infra.models import utcnow

            waiting_since = utcnow()
            conversation = ConversationService(
                self._session, actor_id=self._actor_id, persona_id=self._persona_id
            )
            pending_row = await conversation.adopt_input(
                resume_message_id, window.id,
                role="user",
                text=display_text,
                attention_state="unseen",
                handled_reason=AWAITING_MENTION if envelope.mentions_actor else None,
                # 群窗口是多个人的：不记谁说的，之后就没法回指"你刚问的"
                sender_subject_id=subject_id,
            )
            # 这条消息**落库了**，所以也要记平台 id：撤回时靠它才能找到本地那行。
            # 只在她回复的路径上记是不够的——群里被撤回的多半是她还没接话的那些。
            await self._remember_platform_message_id(pending_row.message_id, envelope)
            due_at = await GroupAttentionScheduler(
                self._session, actor_id=self._actor_id
            ).await_supplement(window.id, now=waiting_since)
            await self._session.commit()
            return BridgeResult(
                accepted=True,
                # 「被 @ 了，等补充一句正文」是**理由**；动作由 action 给，
                # 两者拼起来才是「先放着（被 @ 了，等补充一句正文）」。
                # reason 里保留"补充"字样：接口返回与排查日志都靠它说明
                # "还在等对方补一句"，不能让调用方只剩一个 decision 值。
                reason="被 @ 了，等补充一句正文",
                action="先放着",
                subject_id=subject_id,
                window_id=window.id,
                decision="deferred_attention",
                media_evidence_ids=media_ids,
                media_note=media_note,
                processing_status="waiting", processing_reason=AWAITING_MENTION,
                processing_next_check_at=due_at, processing_message_id=pending_row.message_id,
            )

        if not readable:
            if envelope.attachments:
                conversation = ConversationService(self._session, actor_id=self._actor_id, persona_id=self._persona_id)
                row = await conversation.adopt_input(
                    resume_message_id, window.id, role="user", text=display_text,
                    attention_state="unseen", handled_reason="media_only_no_turn", sender_subject_id=subject_id,
                )
                await self._remember_platform_message_id(row.message_id, envelope)
                await self._session.commit()
                return BridgeResult(accepted=True, decision="media_only",
                                    reason="已记录媒体证据，未单独发起对话" if media_ids else "附件已收到，未单独发起对话",
                                    subject_id=subject_id, window_id=window.id, processing_message_id=row.message_id,
                                    processing_status="ignored", processing_reason="media_only_no_turn",
                                    media_evidence_ids=media_ids, media_note=media_note)
            if media_ids:
                return BridgeResult(
                    accepted=False,
                    reason="已记录媒体证据，但还没有描述可读（纯媒体暂不建轮次）",
                    processing_status="ignored", processing_reason="media_without_description",
                    processing_hard_rule=True,
                    subject_id=subject_id,
                    window_id=window.id,
                    media_evidence_ids=media_ids,
                    media_note=media_note,
                )
            reason = media_note or "消息没有可读文本"
            return BridgeResult(
                accepted=False,
                reason=reason,
                subject_id=subject_id,
                window_id=window.id,
                media_note=media_note,
                processing_status="ignored", processing_reason="no_meaningful_text",
                processing_hard_rule=True,
            )

        # 先提交私聊原件与票据。共同群核验等外部查询只在实际处理消息时执行。
        if enter_ticket:
            return await self._enter_ticket(
                envelope,
                window=window,
                subject_id=subject_id,
                text=text,
                display_text=display_text,
                media_ids=media_ids,
                media_note=media_note,
            )

        from ling.domains.presence.availability import rest
        from ling.infra.models import utcnow
        from ling.kernel.inbound_intake import (
            group_jargon_audience,
            plan_group_interest,
            record_group_interest,
        )

        # 点名优先匹配发言人，不等于她听见了手机。睡着时保留原件给轮询，
        # 也不要提前把单独的 @ 认领到一个并不会运行的直入轮次上。
        at_entry = await rest(self._session, self._actor_id, utcnow())
        sleeping_group = (
            is_group and at_entry.mode == "sleep" and command is None
            and (
                not effective.dialogue.group_reply_delivery_enabled
                or (not self.direct_inbound_debug and (
                    not _looks_urgent(text) or targets_other or address is GroupAddress.quote_other
                ))
            )
        )
        if group_ticket:
            original_ids = group_ticket.message_ids
            current_ids = tuple(await self._session.scalars(select(Message.id).where(
                Message.window_id == window.id, Message.sender_subject_id == subject_id,
                Message.role == "user", Message.id.in_(original_ids),
                Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
            ).order_by(Message.sequence)))
            if (current_ids != original_ids or observe or not resume_message_id
                    or not (address.value == group_ticket.group_address or (
                        group_ticket.group_address == "at_self" and address is GroupAddress.ordinary
                        and len(original_ids) > 1
                    ))):
                return BridgeResult(
                    accepted=True, reason="群提醒的来源或对象已变化", subject_id=subject_id, window_id=window.id,
                    decision="record_only", processing_status="ignored", processing_reason="group_route_changed",
                )
            self._mention_ids = original_ids[:-1]
            if self._mention_ids:
                address = GroupAddress.at_self
                addressed = self.diagnostic_addressed = True
                if browse:
                    browse.address, browse.mention_ids = address, self._mention_ids
            if sleeping_group:
                group_ticket.sleep_deferred = True
                return BridgeResult(
                    accepted=True, reason="仍在睡眠中", subject_id=subject_id, window_id=window.id,
                    decision="deferred_attention", processing_status="waiting", processing_reason="ticket_sleeping",
                )
        if is_group and not observe:
            # 重投沿用当时已经决定的分段计划，不能重新判断一次或再写一条用户消息。
            previous_turn = await self._session.scalar(select(Turn).where(
                Turn.window_id == window.id, Turn.client_turn_id == client_turn_id[:128],
                Turn.state == "completed",
            ))
            if ((not sleeping_group or self._attention_tickets) and address is GroupAddress.ordinary
                    and command is None and text.strip()
                    and (resume_message_id is None or retry_source)):
                from ling.domains.attention.service import GroupAttentionScheduler

                self._mention_ids = await GroupAttentionScheduler(
                    self._session, actor_id=self._actor_id,
                ).claim_mention(
                    window.id, subject_id, selection_key=direct_selection_key(client_turn_id),
                    retry=bool(retry_source or previous_turn),
                )
                if self._mention_ids:
                    addressed = self.diagnostic_addressed = True
                    if browse is not None:
                        browse.address = GroupAddress.at_self
                        browse.mention_ids = self._mention_ids
            if previous_turn is not None:
                self.diagnostic_turn_id = previous_turn.id
                source = await self._session.scalar(select(Message.id).where(
                    Message.window_id == window.id, Message.turn_id == previous_turn.id,
                    Message.role == "user", Message.sender_subject_id == subject_id,
                    Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
                ).limit(1))
                enabled = effective.dialogue.group_reply_delivery_enabled
                if source and enabled:
                    self.diagnostic_message_id = source
                    body = await self._resumable_reply(previous_turn, sealed_only=True)
                    sticker_op = None if body else await self._sticker_operation(f"plan_{previous_turn.id}")
                    if body or sticker_op:
                        if audio:
                            await audio.before_effect()
                        return await self._resume_delivery(
                            envelope=envelope, turn=previous_turn, window=window, subject_id=subject_id,
                            resume=body, is_group=True, media_ids=media_ids, media_note=media_note,
                            sticker=sticker_op.payload["sticker_emotion"] if sticker_op else None,
                            addressed=addressed,
                        )
                return BridgeResult(
                    accepted=True, reason="原消息已处理或无法续发", subject_id=subject_id,
                    window_id=window.id, turn_id=previous_turn.id, decision="silence", handled_as="ignored",
                    processing_status="ignored", processing_hard_rule=True,
                    processing_reason="wake_source_unavailable" if enabled else "group_reply_delivery_disabled",
                )

        if (
            is_group and addressed and not observe and not self.direct_inbound_debug and not group_ticket
            and self._attention_tickets and command is None and not _looks_urgent(text)
            and not has_new_audio and (not resume_message_id or wake_source is not None)
            and window.channel in _TICKET_CHANNELS and pilot_dispatch.get() is None
            and await self._defer_group_attention()
        ):
            # Reserve the exact sender and source before returning to the connector.
            # Another member's mention must not overwrite this reply target.
            return await self._enter_ticket(
                envelope, window=window, subject_id=subject_id, text=text, display_text=display_text,
                media_ids=media_ids, media_note=media_note, selection_key=direct_selection_key(client_turn_id),
                group_address=GroupAddress.at_self.value if self._mention_ids else address.value,
                wake_source=wake_source,
            )

        group_id = group_id_from_window_ref(envelope.window_ref) if window.channel == "onebot" else None
        onebot = window.channel == "onebot"
        interest = None
        jargon_audience = None
        focused_group = False
        resting_group = sleeping_group or (
            is_group and not self.direct_inbound_debug and not addressed
            and not observe and command is None and not _looks_urgent(text)
            and at_entry.mode == "rest"
        )
        if onebot and group_id and not observe and command is None and not addressed and not _looks_urgent(text):
            from ling.kernel.group_focus import focused_mode

            if focused_mode(self._settings, window) != "off" and await self._defer_group_attention():
                focused_group = True
        from ling.domains.attention.exchange import FOLLOWING

        exchange = None
        if (is_group and window.channel in {"onebot", "qqbot"} and not (
            observe or focused_group or group_browse or command or addressed or envelope.reply_to
            or targets_other or _looks_urgent(text)
        )):
            from functools import partial

            from ling.domains.attention.service import previous_group_exchange
            from ling.infra.models import utcnow
            from ling.kernel.onebot_group_pilot import current_worker_source

            exchange = await previous_group_exchange(
                self._session, window, subject_id, envelope.received_at or utcnow(),
                authorized=partial(current_worker_source, self._session, window),
            )
        if onebot and not observe and command is None and not focused_group and not resting_group:
            # Bridge only from the actual speaker's latest message. Reversed-wake and
            # attention merges may include text from earlier messages.
            current_text = "".join(part.text or "" for part in envelope.parts if part.modality.value == "text")
            if not current_text.startswith("[戳一戳："):
                direct = not is_group or addressed
                jargon_audience = await group_jargon_audience(
                    self._session, self._connector, account_ref=envelope.account_ref, group_id=group_id,
                    text=current_text, direct=direct,
                )
            if group_id and current_text.startswith("[戳一戳：") and envelope.mentions_actor:
                from ling.infra.group_jargon import GroupCultureSettings
                from ling.kernel.cadence import GroupInterestPlan

                culture = await self._session.get(GroupCultureSettings, group_id)
                if culture is not None and culture.poke_preference == "ignore":
                    interest = GroupInterestPlan("ignore", 0, "poke_ignored")
            if group_id and interest is None:
                interest = await plan_group_interest(
                    self._session, window, group_id=group_id, text=current_text, addressed=addressed,
                    budget=runtime_snapshot.resolved.group_turn_budget.value,
                    policy=runtime_snapshot.config.dialogue,
                    env_timezone=self._settings.user_timezone if self._settings else None,
                    audience=jargon_audience, subject_id=subject_id,
                )
                # 老版本的短时观望仍按原到期时间复查，禁止来一条就重置到期时间。
                if not self.direct_inbound_debug and interest.reason not in {
                    "directly_addressed", "quiet_hours", "group_budget_exceeded",
                }:
                    from ling.domains.attention.service import GroupAttentionScheduler
                    from ling.kernel.cadence import GroupInterestPlan

                    if await GroupAttentionScheduler(self._session, actor_id=self._actor_id).has_interest_watch(window.id):
                        interest = GroupInterestPlan("defer_and_watch", interest.score, "join_watch", defer_seconds=5)
            if self.direct_inbound_debug and interest is not None and interest.action == "defer_and_watch":
                interest = None
            if interest is not None and interest.action in {"ignore", "defer_and_watch"}:
                return await self._handle_group_interest(
                    interest, window=window, envelope=envelope, subject_id=subject_id,
                    text=readable, display_text=display_text, resume_message_id=resume_message_id,
                    media_ids=media_ids, media_note=media_note, quoted_id=quoted_id,
                )

        # 3) 注意力：群里的**普通**消息先不即时决策。
        # 用户要求"人不是整天都看着群，有人 @ 就看一下，或者刷到刚好就看一下"。
        # 这条只推迟**决策**，消息仍然落库并标 unseen——"还没看"和
        # "看了不回"必须能分开。被 @ / 叫名字 / 紧急内容不受影响。
        # `observe_only`：她看得见，但**不主动开口**。强制走延迟路径，
        # 不看 `_defer_group_attention` 的配置——那个开关是"要不要把普通群消息
        # 先放着"，管的是策略；这里管的是资格（这个人/这个群有没有资格让她
        # 主动说话）。把两件事合并，配置一改就会让陌生人获得发言权。
        plain_group = is_group and not addressed and not _looks_urgent(text)
        if observe or focused_group or resting_group or (plain_group and await self._defer_group_attention()):
            from ling.domains.attention.focused import (
                FOCUSED_OBSERVE_ONLY,
                FOCUSED_PENDING,
            )
            conversation = ConversationService(
                self._session, actor_id=self._actor_id, persona_id=self._persona_id
            )
            if interest is not None:
                record_group_interest(interest, window_id=window.id)
            observed_row = await conversation.adopt_input(
                resume_message_id, window.id,
                role="user",
                text=display_text,
                attention_state="unseen",
                handled_reason=(
                    FOCUSED_PENDING if focused_group else
                    FOCUSED_OBSERVE_ONLY if observe else
                    FOLLOWING + exchange.reply_id if exchange else None
                ),
                sender_subject_id=subject_id,
                **({"reply_to_message_id": quoted_id} if focused_group and quoted_id else {}),
            )
            # 同上：这条也可能被撤回。映射不属于"回复"，属于"消息存在过"。
            if wake_source is None:
                await self._remember_platform_message_id(observed_row.message_id, envelope)
            if command is None:
                await self._note_continuity_input(window, observed_row, envelope, subject_id, readable)
            await self._enqueue_shared_arrangement(observed_row, envelope, subject_id, text, quoted_id)
            if audio:
                await audio.finish()
            await self._session.commit()
            # ``reason`` 只写**理由**，不写动作。
            #
            # 动作（"先放着，等她刷到"）由日志层按 ``decision`` 补——两处
            # 各写一份必然重复，这正是「先放着，等她刷到（群里的普通消息，
            # 先放着，等她刷到）」那条日志的成因。
            #
            # 两种走法的理由不同，**不能共用一句**：
            #   observe_only  是**资格**问题（这个人/群没权力让她主动开口），
            #                 换个配置也不该变；
            #   普通群消息     是**策略**问题（配置说群消息先攒着）。
            # 混着说会让"为什么没回"在日志里说谎。
            reason = "只能看，没资格让她主动开口" if observe else (
                "她正在睡觉，群消息仍未读" if sleeping_group else "群里的普通消息"
            )
            return BridgeResult(
                accepted=True,
                reason=reason,
                action="先放着，等她刷到",
                subject_id=subject_id,
                window_id=window.id,
                decision="deferred_attention",
                media_evidence_ids=media_ids,
                media_note=media_note,
                processing_status="ignored" if observe else "waiting",
                processing_reason=(
                    "group_observe_only" if observe else
                    "group_focus_wait" if focused_group else "group_attention_wait"
                ),
                processing_setting=(
                    self._resolved_processing_setting("group_attention_deferred")
                    if not observe and not resting_group else None
                ),
                processing_message_id=observed_row.message_id,
            )

        # When attention has admitted this window, looking is not a decision to speak.
        # Keep the legacy path for channels/models without the read-only QQ view.
        from ling.kernel.private_interaction import can_share_dialogue

        scene_note = ""
        if self._mention_ids:
            scene_note = "这位发言人刚才在本群 @ 了你，这句是紧接着补充的正文。"
        elif targets_other:
            scene_note = ("对方引用了你说的话，同时 @ 了其他群友。" if replied_to_actor
                          else "对方 @ 了其他群友，没 @ 你。")
        elif replied_to_actor:
            scene_note = "对方引用了你此前在本群说的话。"
        elif is_group and address is GroupAddress.quote_other:
            scene_note = "对方引用的是本群一条群友消息。"
        elif is_group and address is GroupAddress.unknown_quote:
            scene_note = "这条消息有引用，当前无法核实被引对象。"
        if interest is not None and interest.repeat_text:
            scene_note += "群里有不同的人接连说了相同的话。"

        conversation = ConversationService(
            self._session, actor_id=self._actor_id, persona_id=self._persona_id
        )
        registered = group_ticket is not None
        if is_group and not group_browse and not (audio and audio.restored):
            # 群内判断需要依赖真实来源。先登记未读和直入归属，再调用模型；
            # 不持数据库锁等待推理，也不让轮询把同一个输入作为新来源。
            key = direct_selection_key(client_turn_id)
            pending = await conversation.adopt_input(
                resume_message_id, window.id, role="user", text=display_text, sender_subject_id=subject_id,
                attention_state="unseen", handled_reason=key,
            )
            resume_message_id = self.diagnostic_message_id = pending.message_id
            if wake_source is None and not group_ticket:
                await self._remember_platform_message_id(resume_message_id, envelope)
                registered = True
            await self._session.commit()
            group_registered()

        # 直入群聊先登记本条原件，再固定请求前的未读边界。原生 QQ 视窗在成功打开时自行记录。
        opened_through = 0 if group_browse else await conversation.latest_sequence(window.id)
        previous_input = None
        if ticket:
            await ticket.require_current(self._session)
            previous_input = await ticket.previous_input(
                self._session, actor_id=self._actor_id, window_id=window.id, subject_id=subject_id,
                client_turn_id=client_turn_id,
            )
            if ticket.failed_turn_id and (
                ticket.retry_attempt is None or await conversation.has_nonrepeatable_action(ticket.failed_turn_id)
            ):
                return BridgeResult(
                    accepted=True, reason="原轮次已失败，未重复生成", subject_id=subject_id, window_id=window.id,
                    turn_id=ticket.failed_turn_id, decision="reply", handled_as="failed",
                    processing_status="failed", processing_reason="turn_failed", processing_stage="generation",
                )
        elif not is_group and at_entry.mode == "sleep":
            # 私聊平台可能在她睡着后重投部分送达的旧事件。沿用原选择，让下方只续发原稿。
            completed_turn = await conversation.find_turn(window.id, client_turn_id[:128])
            if completed_turn and completed_turn.state == "completed":
                from ling.domains.conversation.service import visible_to_model

                saved_input = await self._session.scalar(select(Message).where(
                    Message.turn_id == completed_turn.id, Message.window_id == window.id, Message.role == "user",
                    Message.sender_subject_id == subject_id, Message.retracted_at.is_(None),
                    Message.recalled_at.is_(None), visible_to_model(),
                ))
                if not saved_input:
                    return BridgeResult(
                        accepted=True, reason="原消息已撤回或不可用", subject_id=subject_id, window_id=window.id,
                        turn_id=completed_turn.id, decision="silence", processing_status="ignored",
                        processing_reason="wake_source_unavailable",
                    )
                previous_input = saved_input
        # 设置回执可以由程序完成。边界偏好生效后的回复仍需本人参与。
        automatic = command is not None and command.kind != "boundary"
        sleeping = at_entry.mode == "sleep"
        if is_group and not sleeping:
            sleeping = (await rest(self._session, self._actor_id, utcnow())).mode == "sleep"
        needs_generation = previous_input is None or bool(ticket and ticket.retry_attempt)
        woke = None
        if sleeping and not automatic and needs_generation and not (audio and audio.restored):
            admission = await self._before_waking(
                window=window, subject_id=subject_id, envelope=envelope, text=text,
                source_id=resume_message_id, ticket=ticket, is_group=is_group,
                addressed=addressed, targets_other=targets_other or address is GroupAddress.quote_other,
            )
            if isinstance(admission, BridgeResult):
                return admission
            woke = admission
        decision_endpoint = effective.speech_endpoint
        decision: TurnChoice | None
        with collect_calls("group_choice" if is_group else "decision", decision_endpoint) as decision_calls:
            if previous_input is not None:
                decision = TurnChoice(
                    respond=True, reason="沿用先前的回应决定" if previous_input.handled_as == "failed"
                    else previous_input.handled_reason or "",
                )
            elif audio and audio.restored:
                decision = TurnChoice(respond=True, reason=audio.restored.handled_reason or "") if not group_browse else None
            elif automatic and sleeping:
                decision = TurnChoice(respond=not is_group or addressed, reason="处理设置请求")
            else:
                decision = await self._decide(
                    window, text, subject_id, is_group,
                    combine_private=(
                        not is_group and window.channel in {"qqbot", "onebot"}
                        and ticket is None and resume_message_id is None and command is None
                        and not (has_new_audio or media_ids or media_note or share_hint)
                        and reply_reference is None and can_share_dialogue(runtime_snapshot, text, effective)
                    ),
                    observed_input=share_hint,
                    channel_mentioned=envelope.mentions_actor or bool(self._mention_ids),
                    replied_to_actor=replied_to_actor,
                    targets_other=targets_other,
                    source_id=resume_message_id,
                    group_envelope=envelope if is_group else None,
                    recent_exchange=exchange.note if exchange else "",
                    attention_note=ticket.note if ticket is not None else scene_note,
                ) if not group_browse else None
        if woke:
            await woke.finish_choice(self._session)
        if ticket is not None:
            await ticket.require_current(self._session)
        if is_group and decision is not None and decision.model_status in (ModelStatus.error, ModelStatus.unbound):
            # 与后台一致，职责未绑定和供应商暂时不可用都保留原件，不能代替角色作答。
            if resume_message_id:
                await decision_calls.save(resume_message_id, sources=self._merged_message_ids + self._mention_ids)
            return BridgeResult(
                accepted=False, reason="本次群聊判断失败", subject_id=subject_id,
                window_id=window.id, handled_as="failed", retry_choice=True,
                processing_status="failed", processing_reason="group_selection_failed",
                processing_stage="decision", processing_message_id=resume_message_id,
            )
        # 规则跳过、模型未绑定和请求失败也会返回决策。只有有效决策才证明角色看过。
        if previous_input is not None and ticket:
            decision_ids = set(await self._session.scalars(select(Message.id).where(
                Message.window_id == window.id, Message.id.in_(ticket.message_ids),
                Message.attention_state == "seen",
            )))
        elif not decision or not decision.model_participated:
            decision_ids = set()
        else:
            await conversation.record_platform_open(window.id, through_sequence=opened_through)
            if self._mention_ids:
                await conversation.mark_seen(window.id, message_ids=list(self._mention_ids))
        viewed = decision_ids is None or resume_message_id in decision_ids

        async def finish_without_turn(view: MessageView) -> None:
            # Only inputs covered by an actual model decision. A missed item or a
            # display label for media must not become a statement from its sender.
            effects: list[str | None] = []
            if command is None and readable and not (
                audio or media_ids or media_note or envelope.attachments or envelope.reply_to
                or share_hint or bare_mention or text.startswith("[戳一戳：") or "[合并转发记录" in text
            ):
                for mid in (*self._merged_message_ids, view.message_id):
                    if decision_ids is None or mid in decision_ids:
                        effects.append(await queue_incoming(
                            self._session, window_id=window.id, subject_id=subject_id, message_id=mid,
                        ))
            await self._session.commit()
            if self._settings is not None:
                for effect in effects:
                    await flush_effects(effect, data_dir=self._settings.data_dir)

        if decision is not None and not decision.respond and (command is None or is_group):
            msg = await conversation.adopt_input(
                resume_message_id, window.id,
                role="user",
                text=display_text,
                handled_as="ignored",
                handled_reason=decision.reason,
                sender_subject_id=subject_id,
                attention_state="seen" if viewed else "missed",
            )
            # 票据里的消息在收下时已经记过平台 id，信封是最后一条的，不能再写。
            if not registered and wake_source is None and ticket is None:
                await self._remember_platform_message_id(msg.message_id, envelope)
            await decision_calls.save(msg.message_id, sources=self._merged_message_ids + self._mention_ids)
            await self._settle_merged_inputs(
                handled_as="ignored", handled_reason=decision.reason, viewed_ids=decision_ids,
            )
            if interest is not None:
                record_group_interest(interest, window_id=window.id)
            if command is None:
                await self._note_continuity_input(window, msg, envelope, subject_id, readable)
            await self._enqueue_shared_arrangement(msg, envelope, subject_id, text, quoted_id)
            await self._record_followup(
                decision, subject_id=subject_id, window_id=window.id, message_id=msg.message_id
            )
            # 「她为什么没回」的唯一权威记录。skip_code 是受控枚举，
            # reason 是措辞——只看日志就能回答这个问题，不用读代码。
            emit_event(
                logger,
                logging.INFO,
                event_name="reply_decision_made",
                message="决定不回应",
                attributes={
                    "decision": "silence",
                    "skip_code": decision.skip_code,
                    "hard_rule": decision.hard,
                    "is_group": is_group,
                    "reason": decision.reason,
                },
            )
            if audio:
                await audio.finish()
            await finish_without_turn(msg)
            return BridgeResult(
                accepted=True,
                # 只给**理由**，动作（"没接话"）由日志层按 decision 补。
                # 这里原来写的是「决定不回应：{reason}」，日志于是成了
                # 「没接话（决定不回应：…）」——同一句话说了两遍。
                # 去掉前缀之后，返回给调用方的 reason 与**落库的
                # handled_reason** 更是同一个值（上面 add_message 存的就是
                # ``decision.reason``），不会出现"日志里的理由和库里的不一样"。
                reason=decision.reason,
                subject_id=subject_id,
                window_id=window.id,
                decision="silence",
                media_evidence_ids=media_ids,
                media_note=media_note,
                handled_as="ignored",
                processing_status="ignored", processing_reason=(
                    f"group_{decision.participation}" if is_group and decision.participation else decision.skip_code
                ),
                processing_hard_rule=decision.hard,
                processing_setting=(
                    self._resolved_processing_setting("rest_may_skip") if decision.skip_code == "resting"
                    else self._resolved_processing_setting("group_turn_budget")
                    if decision.skip_code == "group_budget_exceeded"
                    else self._resolved_processing_setting("private_may_stay_silent")
                    if decision.skip_code == "model_chose_silence" and not is_group
                    else None
                ),
                processing_message_id=msg.message_id,
            )

        pending_choice = bool(decision and decision.choose_in_reply)
        if previous_input is None:
            emit_event(
                logger,
                logging.INFO,
                event_name="reply_decision_pending" if pending_choice else "reply_decision_made",
                message="本轮选择是否参与" if pending_choice or group_browse else "决定回应",
                attributes={
                    "decision": "pending" if pending_choice else decision.decision.value if decision else "browse",
                    "skip_code": decision.skip_code if decision else "",
                    "hard_rule": decision.hard if decision else False,
                    "is_group": is_group,
                    "reason": decision.reason if decision else "已打开当前 QQ 窗口",
                },
            )

        # 4) 建轮次 + 落用户消息
        if is_group and not effective.dialogue.group_reply_delivery_enabled:
            # 有效决策算看过。若还未打开视窗或模型不可用，则只结束调度。
            reason = "群聊回复投递已关闭"
            msg = await conversation.adopt_input(
                resume_message_id, window.id, role="user", text=display_text,
                handled_as="ignored", handled_reason=reason,
                sender_subject_id=subject_id, attention_state="seen" if viewed else "missed",
            )
            await decision_calls.save(msg.message_id, sources=self._merged_message_ids + self._mention_ids)
            if not registered and wake_source is None:
                await self._remember_platform_message_id(msg.message_id, envelope)
            if interest is not None:
                record_group_interest(interest, window_id=window.id)
            if command is None:
                await self._note_continuity_input(window, msg, envelope, subject_id, readable)
            await self._enqueue_shared_arrangement(msg, envelope, subject_id, text, quoted_id)
            if audio:
                await audio.finish()
            await finish_without_turn(msg)
            return BridgeResult(
                accepted=True, reason=reason, decision="reply" if decision else "browse",
                subject_id=subject_id, window_id=window.id, handled_as="ignored",
                media_evidence_ids=media_ids, media_note=media_note,
                processing_status="ignored", processing_reason="group_reply_delivery_disabled",
                processing_hard_rule=True, processing_message_id=msg.message_id,
                processing_setting={
                    "key": "dialogue.group_reply_delivery_enabled", "source": "global", "value": False,
                },
            )
        turn = await self._ensure_turn(
            conversation,
            window_id=window.id,
            client_turn_id=client_turn_id,
            config_revision=effective.revision,
        )
        from ling.kernel.platform_turn import pending_check

        checking = await pending_check(self._session, ReplyReceiptTarget(window.id, turn.id, turn.attempt, None))
        if checking:
            return BridgeResult(
                accepted=True, reason="正在核对原轮次", subject_id=subject_id, window_id=window.id,
                turn_id=turn.id, decision="reply", handled_as="pending", processing_status="waiting",
                processing_reason="turn_checking", processing_pending_id=checking,
            )
        if ticket:
            await ticket.recover_generation(self._session, conversation, turn)
        if previous_input is None:
            await decision_calls.save(
                turn.id, attempt=int(turn.attempt or 1), sources=self._merged_message_ids + self._mention_ids,
            )
        if interest is not None:
            turn.group_interest = interest.telemetry()
            record_group_interest(interest, window_id=window.id, turn_id=turn.id)
        if previous_input is None or turn.state == "pending":
            emit_event(
                logger,
                logging.INFO,
                event_name="turn_started",
                message="轮次开始",
                attributes={
                    "turn_id": turn.id,
                    "window_id": window.id,
                    "is_group": is_group,
                    "source": "connector",
                    "config_revision": effective.revision,
                    "direct_inbound_debug": self.direct_inbound_debug,
                },
            )
        self.diagnostic_turn_id = turn.id
        # 重投（事件认领被释放后 OneBot 重发）时，这一轮可能**已经生成过正文、
        # 也已经发出去几段**。那种情况只续发剩下的段：**不再调一次模型**
        # （二次生成会让同一轮出现两版不同的话，而段级幂等键是按第一版记的），
        # 也不重复落一条用户消息。
        resumed = await self._resumable_reply(turn, subject_id=subject_id) if not is_group else None
        resume_sticker = None
        if not is_group and not resumed and turn.state == "completed":
            previous = await self._sticker_operation(f"plan_{turn.id}")
            if previous is not None:
                resume_sticker = previous.payload["sticker_emotion"]
        if resumed or resume_sticker:
            if audio:
                await audio.before_effect()
            return await self._resume_delivery(
                envelope=envelope,
                turn=turn,
                window=window,
                subject_id=subject_id,
                resume=resumed,
                is_group=is_group,
                media_ids=media_ids,
                media_note=media_note,
                sticker=resume_sticker,
            )

        if turn.state != "pending" or await conversation.has_nonrepeatable_action(turn.id):
            # A duplicate envelope may arrive after the request was dispatched
            # but before intake stored its result. Do not start a second tool run.
            return BridgeResult(
                accepted=True, reason="已处理原轮次，未重复生成", subject_id=subject_id,
                window_id=window.id, turn_id=turn.id, decision="reply",
                processing_status="waiting" if turn.state in {"pending", "streaming", "stopping"} else "ignored",
                processing_reason="turn_checking" if turn.state in {"pending", "streaming", "stopping"} else "turn_superseded",
            )

        # 规则要求回复时还没有查看证据。等主对话实际处理后再确认，避免
        # 服务不可用时提前清掉未读。群消息不能在生成途中被轮询重复拾取。
        awaiting_view = decision is not None and not viewed and command is None
        pending_state = "unseen" if ticket or decision is None else "missed"
        user_row = await conversation.adopt_input(
            resume_message_id, window.id,
            role="user",
            text=display_text,
            turn_id=turn.id,
            handled_as="replied" if decision and not pending_choice else None,
            handled_reason=decision.reason if decision else None,
            attention_state="seen" if viewed or (command is not None and not sleeping) else pending_state,
            sender_subject_id=subject_id,
        )
        self.diagnostic_message_id = user_row.message_id
        # 记下"这条入站消息的真实平台 id"：上下文要给模型看 `[msg_id:…]`，
        # 而 `messages` 表只有本地 id。映射写进 `idempotency_keys`
        # （scope=platform_msgid，key=本地消息 id）——不新增表、不改迁移。
        if wake_source is None and self._ticket is None:
            if not registered:
                await self._remember_platform_message_id(user_row.message_id, envelope)
            input_platform_id = self._platform_message_id(envelope)
        else:
            # 反向唤醒 / 票据续跑：当前这条早已落库并记过平台 id，按本地 id 查回。
            # 票据里最后一条可能已被撤回而改回到前一条，信封里的平台 id 不可信。
            source_id = wake_source.id if wake_source is not None else user_row.message_id
            input_platform_id = await self._session.scalar(select(IdempotencyKey.result_ref).where(
                IdempotencyKey.scope == PLATFORM_MESSAGE_ID_SCOPE,
                IdempotencyKey.key == source_id,
            ))
        if decision is not None:
            await self._settle_merged_inputs(
                handled_as="replied", handled_reason=decision.reason, viewed_ids=decision_ids,
            )
        pending_quote = None
        if previous_input is None and not (audio and audio.restored):
            if command is None:
                pending_quote = await self._note_continuity_input(window, user_row, envelope, subject_id, readable)
            await self._enqueue_shared_arrangement(user_row, envelope, subject_id, text, quoted_id)
        if decision is not None and previous_input is None:
            await self._record_followup(
                decision, subject_id=subject_id, window_id=window.id, message_id=user_row.message_id,
            )
        from ling.settings.window_policy import record_conversation_attempt_snapshot

        await record_conversation_attempt_snapshot(
            self._session,
            turn_id=turn.id,
            attempt=int(turn.attempt or 1),
            snapshot=runtime_snapshot,
        )
        control_reply = None
        control_message = None
        reply_attempt = turn.attempt
        if command is not None:
            from ling.contracts.v1 import Origin, TurnState
            from ling.kernel.continuity_commands import execute_command

            command_source = await self._session.get(Message, user_row.message_id)
            if command_source is not None:
                control_reply = await execute_command(
                    self._session, command=command, window=window, subject_id=subject_id,
                    source=command_source, quoted_id=reply_reference.message.message_id
                    if reply_reference and reply_reference.message else None,
                    config=effective,
                )
                if control_reply is not None:
                    control_message = await conversation.add_message(
                        window.id, role="actor", text=control_reply,
                        turn_id=turn.id, attempt=turn.attempt, origin=Origin.tool_receipt,
                    )
                    await conversation.set_turn_state(turn.id, TurnState.completed)
        # 轮次任务用自己的会话，必须先提交，否则后台看不到 turn 行
        if audio:
            await audio.checkpoint(user_row.message_id)
        await self._session.commit()
        if is_group:
            group_registered()
        if audio:
            await audio.before_effect()

        if (
            reply_reference and control_reply is None and not group_browse
            and not (browse is not None and quoted_visual and all(
                a.kind in VISUAL_KINDS for a in reply_reference.attachments
            ))
            and not observe and (not is_group or addressed)
        ):
            from functools import partial

            from ling.domains.conversation.attachments import quoted_attachments
            from ling.kernel.onebot_quote_recovery import recover_file_quote, refresh_attachment_row
            from ling.kernel.quote_media import prepare_media_quote
            from ling.kernel.quote_resolver import read_quote_files

            if not reply_reference.message and not (reply_reference.voice_text or reply_reference.voice_note):
                recovered = await recover_file_quote(
                    self._session, window=window, connector=self._connector, envelope=envelope,
                )
                if recovered is not None:
                    specs = await quoted_attachments(
                        self._session, actor_id=self._actor_id, window_id=window.id,
                        message_id=recovered.message_id, envelope=envelope,
                    )
                    if specs:
                        reply_reference = replace(reply_reference, message=recovered, attachments=specs)
            reply_reference = await read_quote_files(
                self._session, reply_reference, window=window, envelope=envelope, connector=self._connector,
                router=cast("ModelRouter | None", self._router), config=runtime_snapshot.config, question=text,
                refresh=partial(refresh_attachment_row, self._session, window=window,
                                connector=self._connector, envelope=envelope),
            )
            if not (not is_group and (reply_reference.voice_text or reply_reference.voice_note)
                    and all(a.kind == "audio" for a in reply_reference.attachments)):
                reply_reference = await prepare_media_quote(
                    self._session, reference=reply_reference, window=window, actor_id=self._actor_id,
                    envelope=envelope, addressed=True, connector=self._connector, router=self._router,
                    config_reader=self._config_service(),
                )
            await self._session.commit()

        # 4.5) 对方分享了 B 站视频：回复前先"看"一遍（限时、限量；看不成就如实
        # 告诉她没打开，不让她凭标题编内容）。控制命令不看。
        shared_watch = None if control_reply or group_browse else await self._watch_shared_video(text)

        # 5) 跑轮次，收集最终文本
        if browse is not None:
            browse.turn_id = turn.id
            if group_browse and input_platform_id:
                browse.current_source_id = user_row.message_id
        self.diagnostic_stage = "generation"
        if self.direct_inbound_debug and not control_reply:
            emit_event(
                logger, logging.INFO, event_name="direct_inbound_generation_started",
                message="调试模式开始生成", attributes={"turn_id": turn.id},
            )
        # 票据合并、重放、反向唤醒及自主浏览可能对应另一条来信，不能沿用当前信封时间。
        if group_browse or wake_source is not None or retry_source or (audio and audio.restored) or reply_attempt != 1:
            received_at = None
        receipts = _ReceiptTimes.start(received_at)
        if ticket and pilot_dispatch.get() is None and not (
            media_ids or envelope.attachments or envelope.reply_to or shared_watch or command
        ):
            if previous_input is not None or (decision and decision.model_participated):
                ticket.outage_step = "generation"
            elif decision and decision.choice_unavailable:
                ticket.outage_step = "choice"
        turn_result = TurnResult(text=control_reply, state="completed") if control_reply else await self._run_turn(
            window_id=window.id,
            subject_id=subject_id,
            turn_id=turn.id,
            attempt=reply_attempt,
            text=text,
            effective=effective,
            persona_id=runtime_snapshot.persona,
            choose_in_reply=pending_choice,
            pending_read_ids=(user_row.message_id, *self._merged_message_ids) if awaiting_view else (),
            pending_quote=pending_quote,
            opened_through=opened_through,
            # "instance:external_id" —— 记忆按它记录来源账号
            source_account=f"{envelope.connector_instance}:{envelope.account_ref or ''}",
            # **这一条消息**里的称呼（群名片优先）。必须透传到
            # `compile(user_sender_name=...)`：库里那一列是旁路，改名后
            # 当轮就该用新名片，而不是等落库再下一轮才生效。
            sender_name=envelope.sender_name,
            **({"sender_role": envelope.sender_role} if envelope.sender_role else {}),
            current_message_platform_id=input_platform_id,
            reply_reference=reply_reference,
            jargon_audience=jargon_audience,
            group_history=await self._group_history_access(window, envelope.window_ref),
            user_sent_voice=user_sent_voice,
            attention_note=(
                ticket.note if ticket is not None else
                scene_note
            ),
            shared_media_note=share_hint or (shared_watch.prompt if shared_watch is not None else ""),
            qq_browse=browse,
        )
        receipt = ReplyReceiptTarget(
            window.id, turn.id, reply_attempt,
            control_message.message_id if control_message else turn_result.reply_message_id,
        )
        reply_text = turn_result.text
        if ticket and ticket.followup_id:
            return self._interrupted_reply(turn, subject_id)
        if ticket is not None:
            await ticket.require_current(self._session)
        if turn_result.state in {"checking", "superseded", "receipts"}:
            from ling.kernel.platform_turn import remember_check

            complete = 0 < turn_result.parts_total == turn_result.parts_sent
            pending_id = None
            if not complete and turn_result.state != "superseded":
                pending_id = await remember_check(
                    self._session, target=receipt, actor_id=self._actor_id, subject_id=subject_id,
                    window=window, source_id=user_row.message_id, addressed=addressed,
                    resume_text=pilot_dispatch.get() is None and not ticket,
                    passive_reply=self._passive_reply(envelope, receipt),
                )
                await self._session.commit()
            if turn_result.state == "receipts":
                # 持久化读回只证明连续已确认的前缀，零段时仍需核对。
                await self._observe_delivery(
                    receipt, ReplyDelivery(
                        turn_result.parts_sent, turn_result.parts_total, uncertain=not turn_result.parts_sent,
                    ), channel=window.channel,
                )
            return BridgeResult(
                accepted=True, reason="原投递已确认" if complete else "原轮次已变化" if not pending_id else "正在核对回复",
                subject_id=subject_id, window_id=window.id, turn_id=turn.id, decision="reply",
                handled_as="replied" if complete else "pending" if pending_id else None,
                delivered=complete, parts_sent=turn_result.parts_sent, parts_total=turn_result.parts_total,
                processing_status="replied" if complete else "waiting" if pending_id else "ignored",
                processing_reason="delivery_confirmed" if complete else "turn_checking" if pending_id else "turn_superseded",
                processing_pending_id=pending_id,
            )
        if turn_result.recall_result and not turn_result.timed_out:
            recall = turn_result.recall_result
            return BridgeResult(
                accepted=True, reason=recall.get("note") or "本轮选择撤回",
                subject_id=subject_id, window_id=window.id, turn_id=turn.id, decision="recall",
                media_evidence_ids=media_ids, media_note=media_note, handled_as="recall",
                processing_status="ignored", processing_reason=f"self_recall_{recall['state']}",
                processing_hard_rule=False,
            )
        if turn_result.silent and not turn_result.timed_out:
            return BridgeResult(
                accepted=True, subject_id=subject_id,
                reason=reason_text("operation_unconfirmed") if turn_result.operation_unconfirmed else "她选择不回复",
                window_id=window.id, turn_id=turn.id, decision="silence",
                media_evidence_ids=media_ids, media_note=media_note, handled_as="ignored",
                processing_status="ignored", processing_reason=(
                    "operation_unconfirmed" if turn_result.operation_unconfirmed
                    else f"group_{browse.participation}" if is_group and browse and browse.participation
                    else "model_chose_silence"
                ),
                processing_hard_rule=turn_result.operation_unconfirmed,
            )
        if turn_result.deferred and not turn_result.timed_out:
            return BridgeResult(
                accepted=True, reason="她选择稍后回复", subject_id=subject_id,
                window_id=window.id, turn_id=turn.id, decision="deferred_attention",
                media_evidence_ids=media_ids, media_note=media_note, handled_as="deferred",
                processing_status="waiting", processing_reason="model_deferred",
                processing_setting=(
                    {"key": "onebot_defer_enabled", "source": "window", "value": True}
                    if window.channel == "onebot" else None
                ),
                processing_next_check_at=turn_result.deferred_due_at,
                processing_defer_id=turn_result.deferred_id,
            )
        if turn_result.timed_out:
            # **生成超时**：不许当作"没有可交付文本"草草收场。
            #
            # 两条事实必须同时成立：① 正文不能丢；② 不能记成"已回复"。
            # 做法是让这一轮**优雅停止**（收尾路径把已生成的部分写进
            # `messages`），再落一条 `delivery.pending`——周期对账任务看到
            # 它就把正文发出去。续发走段级幂等，所以即使 bridge 已经发过
            # 某几段也不会重复。
            reason = describe_timeout(turn_result)
            await self._request_turn_stop(turn.id)
            if pilot_dispatch.get() is not None:
                # An ambiguous or expired live inbound reply is not retried in background.
                await conversation.correct_handled_for_turn(turn.id, outcome="failed", reason=reason)
                return BridgeResult(
                    accepted=True, reason=reason, subject_id=subject_id, window_id=window.id,
                    turn_id=turn.id, decision="reply", handled_as="failed", delivered=False,
                    processing_status="failed", processing_reason="group_generation_timeout", processing_stage="generation",
                )
            pending_id = await self._record_pending_delivery(
                envelope=envelope,
                turn_id=turn.id,
                subject_id=subject_id,
                text_len_readable=len(reply_text), receipt=receipt, wait_seconds=turn_result.wait_seconds,
                addressed=addressed,
            )
            await conversation.correct_handled_for_turn(
                turn.id, outcome="failed", reason=reason
            )
            await self._session.commit()
            emit_event(
                logger,
                logging.WARNING,
                event_name="turn_completed",
                message="轮次超时：正文未丢，等待续发",
                attributes={
                    "turn_id": turn.id,
                    "outcome": "timeout",
                    "is_group": is_group,
                    "partial_chars": turn_result.partial_chars,
                    "raw_chars": turn_result.raw_chars,
                    "reason": reason,
                },
            )
            return BridgeResult(
                accepted=True,
                reason=reason,
                subject_id=subject_id,
                window_id=window.id,
                turn_id=turn.id,
                decision="reply",
                media_evidence_ids=media_ids,
                media_note=media_note,
                # **不许记 replied**：这一轮还没有一个字发出去。
                handled_as="failed",
                delivered=False,
                processing_status="waiting", processing_reason="generation_timeout_pending_delivery",
                processing_stage="generation", processing_pending_id=pending_id,
            )
        if turn_result.state == "stopped":
            await conversation.correct_handled_for_turn(turn.id, outcome="stopped", reason="轮次已停止")
            return BridgeResult(
                accepted=True, reason="轮次已停止", subject_id=subject_id, window_id=window.id,
                turn_id=turn.id, decision="reply", handled_as="stopped",
                processing_status="ignored", processing_reason="turn_stopped", processing_stage="generation",
            )
        # 失败时保存的片段仅供核对，不能作为完整的平台回复发送。
        if turn_result.state == "failed" or not (
            reply_text or turn_result.actions or (turn_result.expression or {}).get("sticker")
        ):
            # 轮次跑完了却没产出文本：这是"她说不出话"，与"决定不说"不同。
            #
            # ``error`` 是**为什么**（code + 原因）。它必须同时进结构化事件
            # 与 ``reason``：
            # - 事件里可检索（"今天有多少轮是 quota_exhausted"）；
            # - ``reason`` 会被行为日志拼成「没接话（…）」，而那是用户唯一
            #   会去读的那一行。原来这里只有 ``state=failed``，等于告诉他
            #   "出错了"，却不告诉他去改哪里。
            #
            # 但 **error 不是唯一的原因**：被发言仲裁压住、以及"说了但正文
            # 全被标记洗空"都不会带 error。以前这两条都和"模型什么都没说"
            # 共用同一句 `state=completed`，于是"她明明回了却没发出来"
            # 在日志里长得跟"她不想说"一模一样。`describe_no_text` 把它们
            # 分开说。
            code = _generation_code(turn_result)
            reason = describe_no_text(turn_result)
            emit_event(
                logger,
                logging.WARNING,
                event_name="turn_completed",
                message="轮次结束但没有可交付文本",
                attributes={
                    "turn_id": turn.id,
                    "outcome": "no_text",
                    "turn_state": str(turn_result.state),
                    "is_group": is_group,
                    "error_code": code or None,
                    "detail": (
                        describe_turn_failure({"error": turn_result.error})
                        if turn_result.error
                        else None
                    ),
                    # 三个可区分的数字/字符串：原始字数、是否被压、
                    # 以及那句人话原因（行为日志里用的是同一个值）。
                    "raw_chars": turn_result.raw_chars,
                    "suppressed": turn_result.suppressed,
                    "suppressed_reason": turn_result.suppressed_reason,
                    "reason": reason,
                },
            )
            # 生成出来了、却一个字都没发出去：那条用户消息不能记成"已回复"。
            # 库里原来会留着创建时的 `replied`（`_finalize` 只校正
            # "完成且有正文"这一种），于是"她说回了"与"对方没收到"
            # 同时成立，排查时只能靠猜。
            await conversation.correct_handled_for_turn(
                turn.id, outcome="failed", reason=reason
            )
            return BridgeResult(
                accepted=True,
                reason=reason,
                subject_id=subject_id,
                window_id=window.id,
                turn_id=turn.id,
                decision="reply",
                media_evidence_ids=media_ids,
                media_note=media_note,
                # 生成出来了、却一个字都没发出去：那条用户消息不能记成"已回复"。
                handled_as="failed",
                processing_status="ignored" if turn_result.suppressed else "failed",
                processing_reason=(
                    "output_suppressed" if turn_result.suppressed else
                    code if code in _SAFE_GENERATION_CODES or code in GENERATION_FAILURES else
                    "output_filtered" if turn_result.raw_chars else "no_deliverable_output"
                ),
                processing_stage="provider" if code in _PROVIDER_FAILURE_CODES else "generation",
                processing_hard_rule=True if turn_result.suppressed else None,
            )

        # 6) 投递（分段顺序发，每段独立 Operation 与回执，可对账）
        self.diagnostic_stage = "send"
        if is_group:
            blocked = await self._prepare_group_delivery(
                window, turn, subject_id, text=reply_text, exempt=addressed, receipt=receipt,
            )
            if blocked:
                return blocked
        stale_group_input = False

        async def first_group_check() -> bool:
            nonlocal stale_group_input
            stale_group_input = not await inputs_current(
                self._session, window.id, through=opened_through,
                admitted=(user_row.message_id,), browse=browse,
            )
            return not stale_group_input

        delivery_started = time.monotonic()
        delivery = await self._deliver(
            envelope=envelope,
            receipts=receipts,
            **cast(Any, {"first_group_check": first_group_check} if is_group and control_reply is None else {}),
            text=reply_text,
            subject_id=subject_id,
            expression=turn_result.expression or {},
            **cast(Any, {"actions": turn_result.actions} if turn_result.actions else {}),
            **cast(Any, {"reply_target": turn_result.reply_target} if turn_result.reply_target else {}),
            # 段级幂等键由本轮 turn 派生（重投复用同一个 turn）
            turn_id=turn.id, receipt=receipt,
            group_max_parts=window.group_reply_max_parts,
        )
        receipts.finish(delivery_started)
        if is_group and reply_text:
            await self._settle_group_delivery(window, turn, delivery, receipt=receipt, text=reply_text)
        elif not is_group and reply_text and not delivery.delivered:
            await self._retain_private_delivery(receipt, delivery, reply_text)
        await self._observe_delivery(
            receipt, delivery, channel=None if control_reply else window.channel, timing=receipts,
        )
        if stale_group_input:
            return await self._abandon_group_reply(turn, subject_id, receipt)
        if ticket and ticket.followup_id:
            return self._interrupted_reply(turn, subject_id, delivery)
        if delivery.group_muted:
            return await self._muted_reply(turn, subject_id, delivery, media_ids, media_note, receipt)
        if reply_text and delivery.parts_sent > 0:
            # 对方真的看见了，这一句才算进客套闭环的判据（看的是双方）。
            record_actor_utterance(
                window.id, delivery.confirmed_text if is_group and not delivery.delivered else reply_text,
                actor_id=self._actor_id,
            )
            if (shared_watch is not None and shared_watch.page_opened and not is_group
                    and self._settings is not None):
                # 资料页只证明打开。群内行为不能被公开自述带到其他群。
                self._record_watch_note(
                    shared_watch.title,
                    is_group=is_group,
                    subject_id=subject_id,
                )
        delivered = delivery.delivered
        if turn_result.quote_dropped:
            emit_event(
                logger,
                logging.INFO,
                event_name="quote_degraded",
                message="引用目标不是真消息 id，已降级为普通消息",
                attributes={
                    "turn_id": turn.id,
                    "quote_dropped": turn_result.quote_dropped,
                },
            )
        emit_event(
            logger,
            logging.INFO if delivered else logging.WARNING,
            event_name="turn_completed",
            message="轮次完成" if delivered else "轮次完成但投递不完整",
            attributes={
                "turn_id": turn.id,
                "outcome": "delivered" if delivered else "partial_delivery",
                "turn_state": str(turn_result.state),
                "is_group": is_group,
                "parts_total": delivery.parts_total,
                "parts_sent": delivery.parts_sent,
            },
        )
        # 「回了」只能在**真的发出去**之后说。
        #
        # 原来这里无论 `delivered` 是什么都写 ``reason="已回复"``，于是投递
        # 全失败时行为日志成了「想回但没发出去（已回复）」——同一行里自相
        # 矛盾，运维读到的是"她说回了"，而对方一个字都没收到。逐段发出的
        # 情况则必须说清楚发了几段，否则"她只说了半句"永远查不出来。
        reason = describe_delivery(delivery)
        handled_as = "replied" if delivered else "failed"
        if delivered:
            await conversation.confirm_reply_delivery(receipt)
            await queue_for_target(self._session, receipt)
            if reply_text and command is None and window.channel in {"onebot", "qqbot"}:
                from ling.domains.relationship.continuity import note_impression
                from ling.kernel.continuity_sharing import note_natural_continuation
                from ling.kernel.reflection import legacy_writes_allowed

                if await legacy_writes_allowed(
                    self._session, turn.id, effective, subject_id=subject_id,
                ):
                    await note_impression(
                        self._session, window=window, subject_id=subject_id, turn_id=turn.id, reply=reply_text,
                    )
                await note_natural_continuation(
                    self._session, window=window, subject_id=subject_id, turn_id=turn.id, reply=reply_text,
                )
        else:
            # 消息处置结果按**投递事实**改写：`turn._finalize` 记的是"生成了
            # 正文"，而"生成成功"不等于"对方收到了"。两处都记同一件事时，
            # 以更晚、更接近投递末端的那一处为准。
            await conversation.correct_handled_for_turn(
                turn.id, outcome="failed", reason=reason
            )
        return BridgeResult(
            accepted=True,
            reason=reason,
            subject_id=subject_id,
            window_id=window.id,
            turn_id=turn.id,
            decision="reply",
            reply_text=reply_text,
            delivered=delivered,
            media_evidence_ids=media_ids,
            media_note=media_note,
            handled_as=handled_as,
            parts_total=delivery.parts_total,
            parts_sent=delivery.parts_sent,
            delivery_uncertain=delivery.uncertain,
            retry_sticker=not reply_text and delivery.has_operation,
            **_delivery_diagnostic(delivery),
        )

    # ------------------------------------------------------------ 内部

    async def _muted_reply(
        self, turn: Turn, subject_id: str, delivery: ReplyDelivery,
        media_ids: list[str], media_note: str | None, receipt: ReplyReceiptTarget,
    ) -> BridgeResult:
        conversation = ConversationService(self._session, actor_id=self._actor_id, persona_id=self._persona_id)
        await conversation.retain_confirmed_reply(receipt, confirmed=delivery.confirmed_text)
        await queue_for_target(self._session, receipt)
        if delivery.confirmed_text:
            record_actor_utterance(turn.window_id, delivery.confirmed_text, actor_id=self._actor_id)
        reason = describe_delivery(delivery)
        handled = "replied" if delivery.parts_sent else "ignored"
        await conversation.correct_handled_for_turn(turn.id, outcome=handled, reason=reason)
        return BridgeResult(
            accepted=True, reason=reason, decision="reply", handled_as=handled,
            subject_id=subject_id, window_id=turn.window_id, turn_id=turn.id,
            parts_sent=delivery.parts_sent, parts_total=delivery.parts_total,
            media_evidence_ids=media_ids, media_note=media_note, processing_hard_rule=True,
            processing_setting={
                "key": "dialogue.group_reply_delivery_enabled", "source": "global", "value": False,
            },
            **_delivery_diagnostic(delivery),
        )

    def _interrupted_reply(
        self, turn: Turn, subject_id: str, delivery: ReplyDelivery | None = None,
    ) -> BridgeResult:
        ticket = self._ticket
        assert ticket is not None and ticket.followup_id
        sent = delivery.parts_sent if delivery else 0
        if ticket.confirmed:
            record_actor_utterance(turn.window_id, ticket.confirmed, actor_id=self._actor_id)
        emit_event(
            logger, logging.INFO, event_name="private_reply_interrupted",
            message="私聊收到补充，停止旧稿", attributes={"turn_id": turn.id, "parts_sent": sent},
        )
        return BridgeResult(
            accepted=True, subject_id=subject_id, window_id=turn.window_id, turn_id=turn.id,
            reason="已发部分保留，接着看新消息" if sent else "收到补充，和下一条一起看",
            decision="deferred_attention", handled_as="replied" if sent else "deferred",
            parts_sent=sent, parts_total=delivery.parts_total if delivery else 0,
            processing_status="replied" if sent else "waiting",
            processing_reason="delivery_interrupted" if sent else "ticket_followup",
            processing_stage="send" if sent else "generation",
            processing_ticket_id=ticket.followup_id, processing_next_check_at=ticket.followup_due_at,
        )

    async def _note_continuity_input(
        self, window: Window, view: MessageView, envelope: InteractionEnvelope, subject_id: str, text: str,
    ) -> _ContactQuote | None:
        if window.channel not in {"onebot", "qqbot"}:
            return None
        from ling.domains.relationship.preferences import note_expression
        from ling.infra.models import utcnow
        from ling.kernel.agenda_contact_feedback import record_native_contact_feedback
        from ling.kernel.continuity_sharing import acknowledge_share
        from ling.kernel.handoff import HandoffService

        message = await self._session.get(Message, view.message_id)
        if message is None or message.memory_hidden_at is not None or message.retracted_at is not None:
            return None
        pending_quote = None
        group_id = group_id_from_window_ref(envelope.window_ref) if window.channel == "onebot" else None
        if group_id and text and not text.startswith("[戳一戳：") and "[合并转发记录" not in text:
            from ling.domains.memory.group_jargon import enqueue_group_jargon

            await enqueue_group_jargon(
                self._session, window_id=window.id, group_id=group_id, now=message.created_at,
            )
        await note_expression(self._session, window=window, subject_id=subject_id, source=message, text=text)
        await acknowledge_share(
            self._session, window=window, subject_id=subject_id, source=message,
            quoted_platform_id=envelope.reply_to,
        )
        if await IdentityService(self._session).resolve_account(
            envelope.connector_instance, envelope.account_ref or "",
        ) == subject_id:
            if envelope.reply_to and window.visibility == "subject_private":
                # Replayed/split intake can reuse an envelope for a different
                # surviving local message. Never attach that envelope's quote.
                native_id = self._platform_message_id(envelope)
                if native_id:
                    quote = _ContactQuote(
                        message.id, native_id, envelope.reply_to, envelope.connector_instance, envelope.account_ref or "",
                    )
                    if await quote.matches(self._session):
                        if message.attention_state in UNREAD_ATTENTION_STATES and message.seen_at is None:
                            pending_quote = quote
                        else:
                            await record_native_contact_feedback(
                                self._session, window=window, subject_id=subject_id, source=message,
                                quoted_platform_id=quote.quoted_id, now=utcnow(),
                            )
            await HandoffService(self._session, actor_id=self._actor_id).capture(
                subject_id=subject_id, source_window=window, message=message,
            )
        return pending_quote

    # ------------------------------------------------------------ 消息 id

    def _platform_message_id(self, envelope: InteractionEnvelope) -> str | None:
        """这条入站消息的平台 message id。

        只有连接器知道这件事（OneBot 是 ``f"{self_id}:{message_id}"``）。
        连接器提供了 `platform_message_id_for_event` 就问它；没有就退回
        "取第一个冒号后面的部分"——OneBot / qqbot 都是这个拼法。
        """
        probe = getattr(self._connector, "platform_message_id_for_event", None)
        if callable(probe):
            with contextlib.suppress(Exception):
                found = probe(envelope.external_event_id)
                if found:
                    return str(found)
        return _event_message_id_hint(envelope.external_event_id)

    async def _group_history_access(self, window: Window, window_ref: str) -> GroupHistoryAccess | None:
        from ling.kernel.group_history import verified_history

        if self._runtime_snapshot is None:
            return None
        return await verified_history(
            self._session, window=window, window_ref=window_ref, connector=self._connector,
            policy=self._runtime_snapshot.config.memory,
        )

    async def _enqueue_shared_arrangement(
        self, message: MessageView, envelope: InteractionEnvelope, subject_id: str,
        text: str, quoted_id: str | None,
    ) -> None:
        if (
            self._runtime_snapshot is None
            or self._runtime_snapshot.config.memory.shared_events == "off"
            or not is_group_window_ref(envelope.window_ref)
            or not envelope.account_ref
            or (envelope.reply_to and not quoted_id)
        ):
            return

        from dataclasses import asdict

        from ling.domains.memory.purge import current_generation
        from ling.domains.memory.shared_events import read_contribution
        from ling.infra.models import OutboxEvent

        contribution = read_contribution(text, linked=quoted_id is not None)
        if contribution is None:
            return
        self._session.add(OutboxEvent(
            id=new_id("obx"), topic="memory.shared_arrangement", subject_id=subject_id,
            forget_generation=await current_generation(self._session, subject_id),
            payload={
                "subject_id": subject_id,
                "message_id": message.message_id,
                "turn_id": message.turn_id,
                "previous_id": quoted_id,
                "connector_instance": envelope.connector_instance,
                "account_ref": envelope.account_ref,
                "contribution": asdict(contribution),
            },
        ))


    async def _remember_platform_message_id(
        self, message_id: str, envelope: InteractionEnvelope
    ) -> None:
        """记下"本地消息 id → 平台 message id"，供上下文渲染 `[msg_id:…]`。

        写进现成的 `idempotency_keys` 表（不建新表、不动迁移）。写失败只影响
        "她能不能引用这条消息"，**绝不能**因此让这条消息处理失败。

        ## 为什么是「SAVEPOINT + 吞」

        这个函数在 `handle()` 主流程里、`commit()` **之前**被 await。原来没有
        任何保护，一次异常就穿透到 `inbound_intake.process_inbound_payload`
        的 `except Exception`（"事件处理失败，撤回认领以便重投"）——用户看到的
        正是**这条消息没收到回复**，而且每次重投都在同一处再炸一遍。

        两条具体的失败路径：

        1. **唯一键冲突**：同一个 `message_id` 被并发写（两个 worker 抢同一条
           重投事件），或在同一事务里写两次。所以这里用
           ``ON CONFLICT DO UPDATE`` 而不是"先查再插"：查与插之间没有锁，
           天生会撞；撞上就当成功，映射值以最后一次为准（重投拿到的平台 id
           才是最新的那个）。
        2. **任何 DB 错误**（连接抖动、NOT NULL 违约）。一次失败的 flush 会把
           整个 session 标成待回滚，调用方随后的 `commit()` 会拿到
           ``PendingRollbackError``——消息照样被拒收，只是换了个地方炸。
           包在 SAVEPOINT 里之后，失败只回滚这一段，主流程照常提交。
        """
        if self._group_arrival and self._group_arrival.message_id is None:
            self._group_arrival.message_id = message_id
        if envelope.attachments:
            from ling.domains.conversation.attachments import record_attachments

            try:
                async with self._session.begin_nested():
                    await record_attachments(self._session, message_id, envelope, actor_id=self._actor_id,
                                             evidence_ids=getattr(self, "_attachment_evidence_ids", []))
            except DBAPIError as exc:
                logger.warning("attachment_metadata_write_failed (%s)", type(exc).__name__)
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from ling.infra.models import IdempotencyKey
        from ling.infra.security import new_id

        if (is_group_window_ref(envelope.window_ref) and envelope.occurred_at is not None
                and envelope.occurred_at.tzinfo is not None):
            from sqlalchemy import update

            from ling.infra.models import Message as InboundMessage

            await self._session.execute(update(InboundMessage).where(
                InboundMessage.id == message_id, InboundMessage.role == "user",
                InboundMessage.platform_event_at.is_(None),
            ).values(platform_event_at=envelope.occurred_at, platform_received_at=envelope.received_at))
        if envelope.account_ref and is_group_window_ref(envelope.window_ref):
            from ling.domains.attention.focused import FOCUSED_ACCOUNT_KEY

            # 后续重新验证原件的发送账号，缺失时不得回退到窗口所属人。
            await self._session.execute(pg_insert(IdempotencyKey).values(
                id=new_id("idem"), scope=FOCUSED_ACCOUNT_KEY, key=message_id, result_ref=envelope.account_ref,
            ).on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key]))
        platform_id = self._platform_message_id(envelope)
        if not platform_id:
            return
        live = pilot_dispatch.get()
        if live is not None and live.receipt_id:
            from sqlalchemy import update

            from ling.infra.models import OneBotRecoveryInput

            # Link the admitted event to the ordinary message in its own write
            # transaction. The archive route never points at an ordinary window.
            await self._session.execute(update(OneBotRecoveryInput).where(
                OneBotRecoveryInput.id == live.receipt_id,
                OneBotRecoveryInput.status == "ordinary_claimed",
                OneBotRecoveryInput.message_id.is_(None),
            ).values(message_id=message_id))

        try:
            async with self._session.begin_nested():
                if getattr(self._connector, "connector_id", None) == "onebot":
                    from ling.kernel.qq_viewport import record_view_source

                    await record_view_source(self._session, message_id, envelope)
                if self._legacy_message_origin is not None:
                    await self._session.execute(pg_insert(IdempotencyKey).values(
                        id=new_id("idem"), scope=PLATFORM_MESSAGE_ORIGIN_SCOPE,
                        key=message_id, result_ref=self._legacy_message_origin,
                    ).on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key]))
                await self._session.execute(
                    pg_insert(IdempotencyKey)
                    .values(
                        id=new_id("idem"),
                        scope=PLATFORM_MESSAGE_ID_SCOPE,
                        key=message_id,
                        result_ref=platform_id,
                    )
                    .on_conflict_do_update(
                        index_elements=[IdempotencyKey.scope, IdempotencyKey.key],
                        set_={"result_ref": platform_id},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 旁路失败绝不能拒收消息
            # 为什么可以吞：这条映射只决定"上下文里能不能给模型看
            # `[msg_id:…]`"（同时是出站引用白名单的依据）。没有它，她仍然会
            # 回复、仍然落库、仍然投递，只是说不出"我引用的那条"；下一条消息
            # 会再试。而抛出去等于拿"引用元数据"换"整条消息"，代价完全不对等。
            emit_event(
                logger,
                logging.WARNING,
                event_name="platform_message_id_record_failed",
                message="没记下这条消息的平台 id（不影响回复，只是她没法引用它）",
                attributes={
                    "reason_code": "platform_message_id_record_failed",
                    "error_type": type(exc).__name__,
                },
            )
            # 行为日志：这是"她这一侧"的残缺能力（无法引用那条消息），
            # 与消息收没收到是两件事，用 outcome=degraded 标出来。
            behavior_event(
                "platform_message_id_record_failed",
                "这条消息的平台 id 没记下来（她没法用它引用这条消息，但回复照常）",
                outcome="degraded",
                attributes={"error_type": type(exc).__name__},
            )

    # ------------------------------------------------------------ 重投续发

    async def _actor_reply(self, receipt: ReplyReceiptTarget) -> Message | None:
        if not receipt.message_id:
            return None
        return await self._session.scalar(select(Message).where(
            Message.window_id == receipt.window_id, Message.turn_id == receipt.turn_id, Message.role == "actor",
            Message.id == receipt.message_id, Message.attempt == receipt.attempt,
            Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
        ).order_by(Message.sequence.desc()).limit(1).execution_options(populate_existing=True).with_for_update())

    def _open_group_reply(self, row: Message) -> str | None:
        if not row.pending_group_delivery or self._secret_box is None:
            return None
        from cryptography.exceptions import InvalidTag

        try:
            body = cast("SecretBox", self._secret_box).decrypt(row.pending_group_delivery)
        except (InvalidTag, ValueError):
            return None
        prefix = f"group:{row.window_id}:{row.turn_id}:{row.id}:"
        return body.removeprefix(prefix) if body.startswith(prefix) else None

    async def _group_part_unresolved(self, turn_id: str) -> bool:
        """有段被认领但结果仍未知时，保留原计划给回执对账，不走续发。"""
        from ling.capabilities.delivery import PART_SCOPE

        return bool(await self._session.scalar(
            select(IdempotencyKey.id)
            .outerjoin(Operation, Operation.id == IdempotencyKey.result_ref)
            .where(
                IdempotencyKey.scope == PART_SCOPE,
                IdempotencyKey.key.startswith(f"plan_{turn_id}:", autoescape=True),
                or_(Operation.id.is_(None), Operation.state.not_in(("succeeded", "failed", "cancelled"))),
            ).limit(1)
        ))

    async def _prepare_group_delivery(
        self, window: Window, turn: Turn, subject_id: str, *, text: str, exempt: bool,
        receipt: ReplyReceiptTarget, resuming: bool = False,
    ) -> BridgeResult | None:
        from ling.infra.models import ConversationAttemptSnapshot
        from ling.kernel.group_participation import same_group_persona
        from ling.settings.window_policy import runtime_window_snapshot

        # 推理期间可能换过人设、实例或发言预算。独立短事务先取最新策略，
        # 避免在持有消息行锁时再申请配置锁。
        current = await runtime_window_snapshot(self._config_service(), window.id)
        attempt = await self._session.get(ConversationAttemptSnapshot, (turn.id, turn.attempt))
        changed = attempt is not None and (
            attempt.persona_id != current.resolved.persona_id.value
            or not same_group_persona(self._runtime_snapshot, current, revision=attempt.persona_revision)
            or attempt.origin_status != current.origin_status
            or attempt.instance_scope != current.instance_scope
            or attempt.instance_id != current.instance_id
        )
        changed = changed or not await group_routing.permitted(
            self._session, window.id, turn_id=turn.id,
            arrival_id=self._group_arrival.id if self._group_arrival else None,
        )
        budget = current.resolved.group_turn_budget
        row = await self._actor_reply(receipt) if text else None
        if resuming and text:
            # 仅同一原件、同一轮的密封计划能沿用已提交的占位。对账与遗忘
            # 都可能在首次读取密文之后完成，在消息行锁下再核一次。
            if row is None or self._open_group_reply(row) != text or attempt is None:
                return BridgeResult(
                    accepted=True, subject_id=subject_id, window_id=window.id, turn_id=turn.id,
                    decision="silence", handled_as="ignored", reason="原投递计划已失效",
                    processing_status="ignored", processing_reason="wake_source_unavailable",
                    processing_hard_rule=True,
                )
            if await self._group_part_unresolved(turn.id):
                return BridgeResult(
                    accepted=True, subject_id=subject_id, window_id=window.id, turn_id=turn.id,
                    decision="reply", handled_as="failed", reason="原投递结果未确认，等待对账",
                    delivery_uncertain=True, processing_status="failed",
                    processing_reason="delivery_uncertain", processing_stage="send",
                )
        if not changed:
            if not text:
                return None
            # 可重投的完整计划单独加密保存，不让尚未发出的文字出现在可见消息里。
            # 部分成功已占一轮，续发同一计划只更新段数。
            if row is not None:
                if self._secret_box is not None and not row.pending_group_delivery:
                    row.pending_group_delivery = cast("SecretBox", self._secret_box).encrypt(
                        f"group:{window.id}:{turn.id}:{row.id}:" + text
                    )
                if row.delivery_confirmed_at is None:
                    row.text = ""
            if await reserve_turn(
                self._session, window.id, turn.id, limit=budget.value, exempt=exempt, resume_plan=resuming,
                arrival_id=self._group_arrival.id if self._group_arrival else None,
            ):
                return None
        # A withdrawal during generation invalidates the reply, but the model did
        # decide to answer. Keep this distinct from a changed receiving account.
        withdrawn = changed and bool(await self._session.scalar(select(Message.id).where(
            Message.window_id == window.id, Message.turn_id == turn.id, Message.role == "user",
            or_(Message.recalled_at.is_not(None), Message.retracted_at.is_not(None),
                Message.memory_hidden_at.is_not(None)),
        ).limit(1)))
        reason = ("原消息已撤回或不可用" if withdrawn else
                  "群聊人设或接收实例已变化" if changed else "群聊发言达到上限")
        row = await self._actor_reply(receipt)
        if row:
            row.pending_group_delivery = None
        if resuming and text and (row is None or row.delivery_confirmed_at is None):
            await settle_turn(self._session, window.id, turn.id, confirmed=0, uncertain=False)
        conversation = ConversationService(self._session, actor_id=self._actor_id, persona_id=self._persona_id)
        if row is None or row.delivery_confirmed_at is None:
            await conversation.retain_confirmed_reply(receipt, confirmed="")
        await conversation.correct_handled_for_turn(turn.id, outcome="ignored", reason=reason)
        return BridgeResult(
            accepted=True, reason=reason, subject_id=subject_id, window_id=window.id,
            turn_id=turn.id, decision="reply" if withdrawn and not resuming and text else "silence",
            handled_as="ignored", processing_status="ignored", processing_hard_rule=True,
            processing_reason=("wake_source_unavailable" if withdrawn else
                               "group_identity_changed" if changed else "group_budget_exceeded"),
            processing_setting=None if changed else {
                "key": "dialogue.group_turn_budget", "source": budget.source, "value": budget.value,
            },
        )

    async def _retain_private_delivery(
        self, receipt: ReplyReceiptTarget, delivery: ReplyDelivery, text: str,
    ) -> None:
        from ling.infra.reply_transcript import retain_text

        if not receipt.message_id or not delivery.confirmed_text:
            return
        turn = await self._session.get(Turn, receipt.turn_id, populate_existing=True, with_for_update=True)
        if not turn or turn.window_id != receipt.window_id or turn.attempt != receipt.attempt:
            return
        row = await self._actor_reply(receipt)
        if row and (not delivery.delivered or row.pending_group_delivery):
            retain_text(
                row, original=text, confirmed=delivery.confirmed_text, complete=delivery.delivered,
                box=cast("SecretBox | None", self._secret_box),
            )
            await self._session.flush()
        if not delivery.delivered:
            await queue_for_target(self._session, receipt)

    async def _settle_group_delivery(
        self, window: Window, turn: Turn, delivery: ReplyDelivery, *, receipt: ReplyReceiptTarget, text: str,
    ) -> None:
        await settle_turn(
            self._session, window.id, turn.id, confirmed=delivery.parts_sent, uncertain=delivery.uncertain,
        )
        row = await self._actor_reply(receipt)
        if row is None:
            return
        if delivery.delivered:
            row.text = text
        elif delivery.confirmed_text or row.delivery_confirmed_at is None:
            row.text = delivery.confirmed_text
        if not delivery.uncertain and (delivery.delivered or delivery.group_muted or pilot_dispatch.get() is not None):
            row.pending_group_delivery = None
        await self._session.flush()
        if not delivery.delivered and delivery.parts_sent:
            conversation = ConversationService(self._session, actor_id=self._actor_id, persona_id=self._persona_id)
            await conversation.confirm_reply_delivery(receipt)
            await queue_for_target(self._session, receipt)

    async def _resumable_reply(
        self, turn: Turn, *, sealed_only: bool = False, subject_id: str | None = None,
    ) -> tuple[str, ReplyReceiptTarget] | None:
        """继续已写入的语音回复，或已有分段投递记录的文字回复。"""
        from ling.capabilities.delivery import PART_SCOPE
        from ling.infra.models import IdempotencyKey, Message

        message = await self._session.scalar(
            select(Message)
            .where(Message.turn_id == turn.id, Message.window_id == turn.window_id,
                   Message.attempt == turn.attempt, Message.role == "actor")
            .order_by(Message.sequence.desc())
            .limit(1)
        )
        if message is None or message.retracted_at or message.recalled_at or message.memory_hidden_at:
            return None
        receipt = ReplyReceiptTarget(message.window_id, turn.id, message.attempt, message.id)
        if sealed_only or message.pending_group_delivery:
            text = self._open_group_reply(message)
            if not text and not sealed_only and message.pending_group_delivery:
                from ling.infra.reply_transcript import original_text

                text = original_text(message, cast("SecretBox | None", self._secret_box))
            return (text, receipt) if text else None
        if not message.text:
            return None
        # 合成可能已计费，即使还没有创建投递段，也要沿用同一条语音消息。
        if message.output_modality == "voice":
            return str(message.text), receipt
        claimed = (
            await self._session.execute(
                select(IdempotencyKey.key)
                .where(
                    IdempotencyKey.scope == PART_SCOPE,
                    IdempotencyKey.key.like(f"plan_{turn.id}:%"),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if claimed:
            return str(message.text), receipt
        if subject_id and self._ticket and self._ticket.previous_turn_id == turn.id and turn.state == "completed":
            # 接手时首段可能还没有认领。只有同一人、同一尝试确实准许发出的稿件才可续发。
            from ling.kernel.platform_turn import recheck

            saved = await recheck(receipt, self._actor_id, subject_id=subject_id)
            draft = saved.data.get("message")
            if saved.event == "turn.completed" and isinstance(draft, dict) and draft.get("message_id") == message.id:
                return str(message.text), receipt
        return None

    async def _sticker_operation(self, plan_id: str) -> Operation | None:
        from ling.capabilities.delivery import PART_SCOPE

        operation = await self._session.scalar(
            select(Operation)
            .join(IdempotencyKey, IdempotencyKey.result_ref == Operation.id)
            .where(IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == f"{plan_id}:1")
        )
        if operation is not None and operation.payload.get("sticker_only"):
            return operation
        return None

    async def _observe_delivery(
        self, receipt: ReplyReceiptTarget, delivery: ReplyDelivery, *,
        channel: str | None, timing: _ReceiptTimes | None = None,
    ) -> None:
        """首发和恢复均使用原尝试的累计确认段数。恢复没有原轮次的单调时钟。"""
        delivery_status = (
            "confirmed" if delivery.delivered else
            "uncertain" if delivery.uncertain else
            "partial" if delivery.parts_sent else
            "cancelled" if delivery.group_muted else "failed"
        )
        await record_delivery(receipt.turn_id, delivery_status, attempt=receipt.attempt)
        if channel is None or self._settings is None:
            return
        try:
            store = TurnTelemetryStore(self._settings.data_dir / TURN_TELEMETRY_FILENAME)
            await asyncio.to_thread(
                store.record_delivery,
                turn_id=receipt.turn_id, attempt=receipt.attempt, channel=channel,
                delivery_status=delivery_status,
                delivery_ms=timing.delivery_ms if timing else None,
                first_delivery_ms=timing.first_ms if timing else None,
                reply_wait_ms=timing.reply_wait_ms if timing else None,
                last_delivery_ms=timing.last_ms if timing else None,
                total_ms=timing.total_ms if timing else None,
                parts_sent=delivery.parts_sent, parts_total=delivery.parts_total,
            )
        except Exception as exc:  # noqa: BLE001 - 遥测失败不能改变投递结果
            logger.debug("投递遥测写入失败 turn=%s type=%s", receipt.turn_id, type(exc).__name__)

    async def _abandon_group_reply(
        self, turn: Turn, subject_id: str, receipt: ReplyReceiptTarget,
    ) -> BridgeResult:
        conversation = ConversationService(self._session, actor_id=self._actor_id, persona_id=self._persona_id)
        stale_reply = await self._actor_reply(receipt)
        if stale_reply and not stale_reply.delivery_confirmed_at:
            stale_reply.pending_group_delivery = None
        reason = "首发前群聊内容已变化，已放下旧稿"
        await conversation.correct_handled_for_turn(turn.id, outcome="ignored", reason=reason)
        return BridgeResult(
            accepted=True, subject_id=subject_id, window_id=receipt.window_id, turn_id=turn.id,
            decision="silence", handled_as="ignored", reason=reason,
            processing_status="ignored", processing_reason="group_input_changed", processing_hard_rule=True,
        )

    async def _resume_delivery(
        self,
        *,
        envelope: InteractionEnvelope,
        turn: Turn,
        window: Window,
        subject_id: str,
        resume: tuple[str, ReplyReceiptTarget] | None,
        is_group: bool,
        media_ids: list[str],
        media_note: str | None,
        sticker: str | None = None,
        addressed: bool = False,
    ) -> BridgeResult:
        """重投时只**续发剩下的段**（已发段由段级幂等跳过）。"""
        from ling.domains.conversation.service import ConversationService

        self.diagnostic_stage = "send"
        text, receipt = resume or ("", ReplyReceiptTarget(window.id, turn.id, turn.attempt, None))
        if is_group:
            blocked = await self._prepare_group_delivery(
                window, turn, subject_id, text=text, exempt=addressed, resuming=True, receipt=receipt,
            )
            if blocked:
                return blocked
        stale_group_input = False

        async def check_first_emission() -> bool:
            nonlocal stale_group_input
            from ling.capabilities.delivery import PART_SCOPE

            # A confirmed part fixes the original plan even if the process died
            # before updating the transcript. Unknown results wait for settlement.
            acknowledged = await self._session.scalar(
                select(Operation.id).join(IdempotencyKey, IdempotencyKey.result_ref == Operation.id).where(
                    IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == f"plan_{turn.id}:1",
                    Operation.state == "succeeded", Operation.actor_id == self._actor_id,
                )
            )
            if acknowledged:
                return True
            originals = tuple(await self._session.scalars(select(Message.id).where(
                Message.window_id == window.id, Message.turn_id == turn.id, Message.role == "user",
                Message.retracted_at.is_(None), Message.recalled_at.is_(None), Message.memory_hidden_at.is_(None),
            )))
            stale_group_input = not originals or not await inputs_current(
                self._session, window.id, through=0, admitted=originals, browse=None,
            )
            return not stale_group_input

        delivery = await self._deliver(
            envelope=envelope,
            text=text,
            subject_id=subject_id,
            **cast(Any, {"first_group_check": check_first_emission} if is_group else {}),
            expression={"sticker": sticker} if sticker else {},
            turn_id=turn.id, receipt=receipt,
            group_max_parts=window.group_reply_max_parts,
        )
        if is_group and text:
            await self._settle_group_delivery(window, turn, delivery, receipt=receipt, text=text)
        elif not is_group and text:
            await self._retain_private_delivery(receipt, delivery, text)
        if stale_group_input:
            return await self._abandon_group_reply(turn, subject_id, receipt)
        if self._ticket and self._ticket.followup_id:
            return self._interrupted_reply(turn, subject_id, delivery)
        if delivery.group_muted:
            return await self._muted_reply(turn, subject_id, delivery, media_ids, media_note, receipt)
        delivered = delivery.delivered
        reason = describe_delivery(delivery)
        emit_event(
            logger,
            logging.INFO if delivered else logging.WARNING,
            event_name="turn_completed",
            message="续发剩余段",
            attributes={
                "turn_id": turn.id,
                "outcome": "resumed" if delivered else "partial_delivery",
                "resumed": True,
                "parts_total": delivery.parts_total,
                "parts_sent": delivery.parts_sent,
                "is_group": is_group,
            },
        )
        conversation = ConversationService(
            self._session, actor_id=self._actor_id, persona_id=self._persona_id,
        )
        if delivered:
            await conversation.confirm_reply_delivery(receipt)
            await queue_for_target(self._session, receipt)
            await conversation.correct_handled_for_turn(turn.id, outcome="replied")
        else:
            await conversation.correct_handled_for_turn(
                turn.id, outcome="failed", reason=reason
            )
        await self._session.commit()
        await self._observe_delivery(receipt, delivery, channel=window.channel)
        return BridgeResult(
            accepted=True,
            reason=reason,
            subject_id=subject_id,
            window_id=window.id,
            turn_id=turn.id,
            decision="reply",
            reply_text=text,
            delivered=delivered,
            media_evidence_ids=media_ids,
            media_note=media_note,
            handled_as="replied" if delivered else "failed",
            parts_total=delivery.parts_total,
            parts_sent=delivery.parts_sent,
            delivery_uncertain=delivery.uncertain,
            retry_sticker=bool(sticker and delivery.has_operation),
            **_delivery_diagnostic(delivery),
        )

    # ------------------------------------------------------------ 超时收尾

    def _coordinator_call(self, name: str, *args: object) -> object | None:
        """调用协调器上的可选方法（测试会塞一个假协调器进来）。"""
        fn = getattr(self._coordinator, name, None)
        if not callable(fn):
            return None
        with contextlib.suppress(Exception):
            return fn(*args)
        return None

    async def _request_turn_stop(self, turn_id: str) -> None:
        """让超时的这一轮优雅停下（把已生成的部分落库）。"""
        self._coordinator_call("request_stop", turn_id)

    def _passive_reply(self, envelope: InteractionEnvelope, target: ReplyReceiptTarget) -> str | None:
        """Bind the platform reference to this specific turn before handing it to the worker."""
        import json

        snapshot = getattr(self._connector, "pending_reply", None)
        box = cast("SecretBox | None", self._secret_box)
        if not callable(snapshot) or not box or not (saved := snapshot(envelope)):
            return None
        return box.encrypt(json.dumps({
            "window": target.window_id, "turn": target.turn_id, "attempt": target.attempt, "passive": saved,
        }))

    async def _record_pending_delivery(
        self,
        *,
        envelope: InteractionEnvelope,
        turn_id: str,
        subject_id: str,
        text_len_readable: int,
        wait_seconds: float | None = None,
        receipt: ReplyReceiptTarget,
        addressed: bool,
    ) -> str:
        """落一条"该发但还没发"的投递记录，并返回用于核对的内部操作 id。

        为什么必须落库：进程一重启，"还有话没发"这件事在内存里就没了。
        `delivery.pending` 行由周期对账任务捡起来续发（段级幂等保证不重复）。
        """
        from ling.capabilities.delivery import DeliveryService

        operation = await DeliveryService(self._session).record_pending(
            connector_id=getattr(self._connector, "connector_id", None),
            actor_id=self._actor_id,
            subject_id=subject_id,
            window_ref=envelope.window_ref,
            is_group=is_group_window_ref(envelope.window_ref),
            plan_id=f"plan_{turn_id}",
            turn_id=turn_id,
            reason="generation_timeout",
            detail=(
                f"等待生成超过 {int(wait_seconds or TURN_WAIT_TIMEOUT_SECONDS)} 秒"
                f"返回时可见正文 {text_len_readable} 字"
            ),
        )
        operation.payload = {
            **operation.payload, "reply_attempt": receipt.attempt, "reply_window_id": receipt.window_id,
            **({"reply_message_id": receipt.message_id} if receipt.message_id else {}),
        }
        if passive := self._passive_reply(envelope, receipt):
            operation.payload = {**operation.payload, "passive_reply": passive}
        if is_group_window_ref(envelope.window_ref):
            operation.payload = {**operation.payload, "group_addressed": addressed}
        return operation.id

    async def _record_followup(
        self,
        decision: object,
        *,
        subject_id: str,
        window_id: str,
        message_id: str,
    ) -> None:
        """她说"稍后再提"时落一条意图。

        来源固定为这条消息——说不出为什么会有这个念头的，不允许产生。

        **写不进去也不能拒收消息**：这条意图只是"过一会儿主动提一句"的备忘，
        而调用点就在 `handle()` 的主流程里（落完消息、`commit()` 之前）。
        `record_followup` 内部会 `flush()`，并发/重投撞同一个 dedupe_key 时
        抛 `IntegrityError`；不包 SAVEPOINT 的话，这个异常会穿透成
        "事件处理失败，撤回认领以便重投"——为了丢一句提醒，把整条消息的处置
        也丢了（见 `_remember_platform_message_id` 的同类说明）。
        """
        if getattr(decision, "followup", None) is None:
            return
        from ling.kernel.intent_handoff import record_chat_followup

        try:
            async with self._session.begin_nested():
                await record_chat_followup(
                    self._session,
                    actor_id=self._actor_id,
                    decision=decision,
                    subject_id=subject_id,
                    window_id=window_id,
                    source_ref=f"msg:{message_id}",
                )
        except Exception as exc:  # noqa: BLE001 - 旁路失败绝不能拒收消息
            # 可以吞：她"晚点再提"的念头丢了，这条消息本身仍然会照常回/照常沉默，
            # 而且下一条消息里她还能重新产生同样的念头。
            emit_event(
                logger,
                logging.WARNING,
                event_name="followup_record_failed",
                message="没记下「稍后再提」的意图（不影响这条消息的处理）",
                attributes={
                    "reason_code": "followup_record_failed",
                    "error_type": type(exc).__name__,
                },
            )

    async def _ingest_media(
        self,
        envelope: InteractionEnvelope,
        *,
        subject_id: str,
        window_id: str,
        source_event_id: str | None = None,
        owner_subject_id: str | None = None,
    ) -> tuple[list[str], str | None]:
        """登记这条消息里的媒体证据，返回 (证据 id 列表, 失败原因)。

        设计取舍：**媒体登记失败不阻断文本轮次**。一张图描述不了不应该
        让整句"这图什么意思"也聊不下去。但失败原因必须带出去，
        不能静默——否则用户不知道为什么发了图角色毫无反应。

        ``owner_subject_id``：会话主人。授权判据是「发言人本人**或**主人」
        之一——主人授权一次，群里别人发的图也能被描述。不传就退化成
        "只认发言人"，与加这个参数之前的行为一致。

        注意这里只登记、不描述：描述要调视觉模型，属于另一条链路。
        """
        kinds: dict[str, str] = {}
        for part in envelope.parts:
            if part.modality.value == "text" or not part.media_ref:
                continue
            kind = _kind_of(part.modality.value, part.mime_type)
            if kind:
                kinds[part.media_ref] = kind
        for attachment in envelope.attachments:
            if attachment.kind in {"image", "audio", "video", "emoji"} and attachment.media_ref:
                kinds[attachment.media_ref] = attachment.kind

        if not kinds:
            return [], None

        service = MediaEvidenceService(self._session, actor_id=self._actor_id)
        recorded: list[str] = []
        failures: list[str] = []
        for ref, kind in kinds.items():
            try:
                # 每个媒体一个 SAVEPOINT：登记是**旁路**（本函数的文档就在说
                # "媒体登记失败不阻断文本轮次"），而 `record()` 内部会
                # `flush()`——并发/重投撞 `uq_media_evidence_dedupe`（或任何
                # DB 错误）时抛的是 `IntegrityError`，不在下面那个
                # `MediaEvidenceError` 分支里。不包 SAVEPOINT 的话，一次撞键
                # 就会穿透到 `handle()` 外面变成"事件处理失败、撤回认领"
                # （用户看到的是"发了图，她完全没反应"），而且失败的 flush
                # 会把 session 标成待回滚，后面 `commit()` 还会再炸一次。
                async with self._session.begin_nested():
                    view = await service.record(
                        subject_id=subject_id,
                        window_id=window_id,
                        media_ref=ref,
                        kind=kind,
                        source_event_id=source_event_id or envelope.external_event_id,
                        dedupe_by_ref=True,
                        consent_subjects=(owner_subject_id,) if owner_subject_id else (),
                    )
            except MediaEvidenceError as exc:
                failures.append(str(exc))
                continue
            except Exception as exc:  # noqa: BLE001 - 旁路失败不能拒收消息
                # 为什么可以吞：这条证据没登记上，最坏结果只是这一张图没被描述；
                # 同一张图往往已被并发的另一次处理登记过（撞键就是这么来的），
                # 正文轮次更不该因此中断。原因带回去给调用方，不静默。
                # 但它不属于"预期内的拒绝"（那是 MediaEvidenceError），
                # 所以单独记一条 WARNING，别和授权拒绝混在同一行 INFO 里。
                emit_event(
                    logger,
                    logging.WARNING,
                    event_name="media_evidence_record_failed",
                    message="媒体证据没登记上（不影响这条消息的正文轮次）",
                    attributes={
                        "reason_code": "media_evidence_record_failed",
                        "error_type": type(exc).__name__,
                        "sqlstate": getattr(exc.orig, "sqlstate", None)
                        if isinstance(exc, DBAPIError) else None,
                    },
                )
                failures.append(f"媒体登记失败（{type(exc).__name__}）")
                continue
            recorded.append(view.evidence_id)
        if failures:
            # 一条消息里 N 个媒体只记**一行**汇总。
            #
            # 原来每个 ref 单独一行 INFO：群里有人一次发 9 张图，就是 9 行
            # 一模一样的「未授权描述入站媒体」——真问题被自己的重复淹掉。
            # 拒绝本身没变：仍然逐条失败、仍然把原因带回给调用方，
            # 只是日志从"每个 ref 一行"压成"这条消息一行"。
            reasons = "；".join(dict.fromkeys(failures))
            logger.info(
                "收到 %d 个媒体，跳过 %d 个：%s", len(kinds), len(failures), reasons
            )
        return recorded, (failures[0] if failures else None)

    async def _ensure_turn(
        self,
        conversation: ConversationService,
        *,
        window_id: str,
        client_turn_id: str,
        config_revision: int,
    ) -> Turn:
        """取或建轮次，允许**失败后重投**复用同一轮。

        渠道事件的 ``client_turn_id`` 用事件 id（天然的幂等键）。但一次
        处理失败后（模型报错/发送失败），第一次的 turn 行还在，
        直接 create 会撞 ``(window_id, client_turn_id)`` 唯一约束 ——
        重投就永远失败，用户收不到回复。

        所以：已存在且处于失败/挂起态就重置复用（保留审计），
        已是终态（完成/停止）则说明这轮真的办过了，直接返回让它别再跑。
        """
        from ling.contracts.v1 import TurnState
        from ling.infra.models import Turn

        existing = (
            await self._session.execute(
                select(Turn).where(
                    Turn.window_id == window_id,
                    Turn.client_turn_id == client_turn_id[:128],
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            return await conversation.create_turn(
                window_id, client_turn_id=client_turn_id, config_revision=config_revision
            )
        from ling.kernel.platform_turn import pending_check

        if await pending_check(self._session, ReplyReceiptTarget(window_id, existing.id, existing.attempt, None)):
            return existing
        if existing.state in {"pending", "stopping", "failed"} and await conversation.has_nonrepeatable_action(existing.id):
            return existing
        if self._ticket and existing.state == TurnState.failed:
            if self._ticket.failed_turn_id != existing.id or self._ticket.retry_attempt is None:
                return existing
            await self._ticket.require_current(self._session)
            await conversation.bump_attempt(existing.id, expected_attempt=self._ticket.retry_attempt)
        if existing.state in {
            TurnState.failed.value,
            TurnState.pending.value,
        }:
            existing.state = TurnState.pending.value
            existing.error_code = None
            existing.error_detail = None
            existing.config_revision = config_revision
            await self._session.flush()
        return existing

    def _config_service(self):  # noqa: ANN202
        from ling.settings.service import ConfigService

        return ConfigService(
            self._session,
            self._secret_box,
            test_mode_default=self._test_mode_default,
            persona_id=self._default_persona_id,
        )

    async def _record_group_copy(
        self, window: Window, envelope: InteractionEnvelope, arrival: GroupArrival,
    ) -> BridgeResult:
        if not arrival.message_id and not arrival.recalled_at:
            text = envelope.display_text or "".join(
                part.text or "" for part in envelope.parts if part.modality.value == "text"
            )
            reason = "群内关联账号发言" if arrival.reason == "associated_sender" else "仅保留这份收件"
            record = await ConversationService(self._session, actor_id=self._actor_id).add_message(
                window.id, role="user", text=text, handled_as="ignored", handled_reason=reason,
            )
            row = await self._session.get_one(Message, record.message_id)
            row.recovery_record_only = True
            if arrival.reason == "forgotten":
                row.memory_hidden_at = arrival.received_at
            await self._remember_platform_message_id(row.id, envelope)
            await self._session.flush()
        return BridgeResult(
            accepted=True, window_id=window.id, reason=group_routing.explanation(arrival.reason),
            decision="record_only", handled_as="ignored", processing_status="ignored",
            processing_message_id=arrival.message_id, processing_reason="group_" + arrival.reason,
            processing_hard_rule=True,
        )

    async def _ensure_window(
        self,
        *,
        subject_id: str,
        envelope: InteractionEnvelope,
        is_group: bool,
    ) -> tuple[Window, bool]:
        """按受信实例和平台目标复用窗口，旧来源只做唯一候选回退。"""
        channel = str(getattr(self._connector, "connector_id", "unknown"))
        reference = str(envelope.window_ref or "")
        instance_key = self._trusted_instance_key
        if instance_key is not None:
            scope, instance_id = instance_key
            if scope != channel or not instance_id:
                raise ValueError("平台入站实例身份与连接器协议不匹配")
            await self._ensure_connector_instance(scope, instance_id)
            from ling.infra.platform_window import (
                platform_window_identity,
                resolve_platform_window,
            )

            account = str(envelope.receiver_account_ref or "")
            configured = getattr(self._connector, "configured_account_id", None)
            if (pilot_dispatch.get() is None and channel in {"onebot", "qqbot"}
                    and configured and configured == account
                    and platform_window_identity(self._actor_id, channel, account, reference)):
                return await resolve_platform_window(
                    self._session, actor_id=self._actor_id, persona_id=str(self._persona_id or ""),
                    subject_id=subject_id, channel=channel, reference=reference, account=account,
                    instance_key=instance_key, independent_contact=self._independent_contact and not is_group,
                )

        lock_key = "ling-window-origin:" + ":".join(
            (self._actor_id, channel, "group" if is_group else subject_id, reference)
        )
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": lock_key},
        )
        return await self._find_or_create_window(
            subject_id=subject_id,
            envelope=envelope,
            is_group=is_group,
            channel=channel,
            instance_key=instance_key,
        )

    async def _resume_window(
        self,
        *,
        window_id: str,
        subject_id: str,
        envelope: InteractionEnvelope,
        is_group: bool,
    ) -> Window:
        """转写恢复只能回到原任务所属的会话。"""
        window = await self._session.get(Window, window_id, populate_existing=True)
        channel = str(getattr(self._connector, "connector_id", "unknown"))
        reference = str(envelope.window_ref or "")
        if (
            window is None
            or window.archived
            or window.actor_id != self._actor_id
            or window.channel != channel
            or (window.connector_window_ref or window.title) != reference
            or window.visibility != ("group_scope" if is_group else "subject_private")
            or (not is_group and window.subject_id != subject_id)
        ):
            raise WindowOriginConflictError("语音来源会话已变化，无法恢复处理")
        if (
            self._trusted_instance_key is not None
            and window.origin_status == "known"
            and (window.origin_scope, window.origin_instance_id) != self._trusted_instance_key
        ):
            raise WindowOriginConflictError("语音来源实例与会话归属不一致")
        return window

    async def _ensure_connector_instance(self, scope: str, instance_id: str) -> None:
        from ling.infra.models import DEFAULT_INSTANCE_ID
        from ling.settings.connector_instances import (
            ConnectorInstanceError,
            ConnectorInstanceService,
        )

        service = ConnectorInstanceService(self._session)
        try:
            if instance_id == DEFAULT_INSTANCE_ID:
                await service.ensure_default(scope=scope)
            await service.require_live(scope=scope, instance_id=instance_id)
        except ConnectorInstanceError as exc:
            raise ValueError("平台入站连接器实例已不存在或已停用") from exc

    async def _find_or_create_window(
        self,
        *,
        subject_id: str,
        envelope: InteractionEnvelope,
        is_group: bool,
        channel: str,
        instance_key: tuple[str, str] | None,
    ) -> tuple[Window, bool]:
        pilot = pilot_dispatch.get()
        reference = pilot.target if pilot is not None else str(envelope.window_ref or "")
        reference_match = or_(
            Window.connector_window_ref == reference,
            and_(Window.connector_window_ref.is_(None), Window.title == reference),
        )
        base = select(Window).where(
            Window.actor_id == self._actor_id,
            Window.channel == channel,
            Window.platform_identity.is_(None), Window.historical_parent_id.is_(None),
            reference_match,
        )
        if not is_group:
            base = base.where(Window.subject_id == subject_id)

        if instance_key is not None:
            exact_rows = list(
                (
                    await self._session.execute(
                        base.where(
                            Window.origin_status == "known",
                            Window.origin_scope == instance_key[0],
                            Window.origin_instance_id == instance_key[1],
                        ).limit(2)
                    )
                ).scalars()
            )
            if len(exact_rows) > 1:
                raise WindowOriginConflictError("同一平台实例存在多个匹配会话")
            if exact_rows:
                return exact_rows[0], False

            bound_to_another = await self._session.scalar(
                base.where(
                    Window.origin_status == "known",
                    Window.origin_manually_bound.is_(True),
                    or_(
                        Window.origin_scope != instance_key[0],
                        Window.origin_instance_id != instance_key[1],
                    ),
                ).limit(1)
            )
            if bound_to_another is not None:
                raise WindowOriginConflictError("平台会话已绑定其他实例，请先检查会话归属")

        unknown_rows = [] if pilot is not None else list(
            (
                await self._session.execute(
                    base.where(Window.origin_status == "unknown").limit(2)
                )
            ).scalars()
        )
        if len(unknown_rows) > 1:
            raise WindowOriginConflictError("历史平台会话来源不唯一，无法安全归属")
        if unknown_rows:
            return unknown_rows[0], False

        window = Window(
            id=f"win_{__import__('uuid').uuid4().hex[:24]}",
            actor_id=self._actor_id,
            persona_id=str(self._persona_id or ""),
            subject_id=subject_id,
            title=f"QQ 群 {pilot.group}" if pilot is not None else envelope.window_ref,
            channel=channel,
            visibility="group_scope" if is_group else "subject_private",
            connector_window_ref=reference,
            origin_scope=None if instance_key is None else instance_key[0],
            origin_instance_id=None if instance_key is None else instance_key[1],
            origin_status="unknown" if instance_key is None else "known",
        )
        self._session.add(window)
        await self._session.flush()
        return window, True


    async def _watch_shared_video(self, text: str):  # noqa: ANN202
        """正文里有 B 站视频链接就看一遍；功能关闭、没有链接或没有设置返回 None。"""
        settings = self._settings
        if settings is None or not getattr(settings, "bili_watch_enabled", False):
            return None
        from ling.domains.world.bili_watch import watch_shared_video

        try:
            watch = await watch_shared_video(text, data_dir=settings.data_dir)
        except Exception as exc:  # noqa: BLE001 - 看视频失败绝不能拖垮回复
            logger.info("B站视频观看异常: %s", type(exc).__name__)
            return None
        if watch is not None:
            emit_event(
                logger,
                logging.INFO,
                event_name="shared_video_observation",
                message=("使用已有视频资料" if watch.cached else
                         "打开了视频资料页" if watch.page_opened else "没有读到视频资料"),
                attributes={"page_opened": watch.page_opened, "watched": watch.watched, "cached": watch.cached,
                            "subtitle_starts": list(watch.subtitle_starts)},
            )
        return watch

    def _record_watch_note(
        self,
        title: str,
        *,
        is_group: bool = False,
        subject_id: str | None = None,
    ) -> bool:
        """仅私聊内记下打开资料页，不记作观看视频。"""
        from ling.domains.persona.self_canon import SELF_CANON_FILENAME, SelfCanonStore
        from ling.domains.world.bili_watch import CANON_TTL_HOURS
        from ling.domains.world.danmaku_digest import build_bili_watch_canon_entry

        if self._settings is None or is_group or not subject_id or not (title or "").strip():
            return False
        try:
            entry = build_bili_watch_canon_entry(
                actor_id=self._actor_id,
                video_title=title,
                page_only=True,
                impression="",
                ttl_hours=CANON_TTL_HOURS,
                visibility="subject_private",
                subject_id=subject_id,
            )
            SelfCanonStore(self._settings.data_dir / SELF_CANON_FILENAME).add_entry(entry)
        except (OSError, ValueError) as exc:
            logger.info("观影笔记写入失败: %s", type(exc).__name__)
            return False
        return True

    # ------------------------------------------------------------ 私聊待看票据

    def _should_ticket(
        self,
        *,
        is_group: bool,
        command: object,
        resume_message_id: str | None,
        has_new_audio: bool,
    ) -> bool:
        """这条私聊消息要不要先进待看票据（连发合并 / 有空才回）。

        只收**新到的、普通的**私聊文字消息：群聊有自己的注意力轮询；控制命令
        要立即生效；语音走转写作业（转写完成后的续跑会自行判断有没有更晚的
        消息）；续跑本身绝不再进票据。没有票据循环的进程一律不进。
        """
        if (
            not self._attention_tickets
            or self.direct_inbound_debug
            or is_group
            or self._observe_only
            or command is not None
            or resume_message_id is not None
            or has_new_audio
        ):
            return False
        channel = str(getattr(self._connector, "connector_id", "") or "").split(".", 1)[0]
        if channel not in _TICKET_CHANNELS:
            return False
        snapshot = self._runtime_snapshot
        if snapshot is None:
            return False
        return bool(getattr(snapshot.config.dialogue, "inbound_merge_enabled", False))

    async def _enter_ticket(
        self,
        envelope: InteractionEnvelope,
        *,
        window: Window,
        subject_id: str,
        text: str,
        display_text: str,
        media_ids: list[str],
        media_note: str | None,
        selection_key: str | None = None,
        group_address: str | None = None,
        wake_source: Message | None = None,
    ) -> BridgeResult:
        """收下这条直接提醒、标未读、登记进窗口的待看票据，然后立即返回。

        立即返回很关键：OneBot 的 WebSocket 是**逐帧串行**处理的
        （`ws_client.run` 里 `await self.handle_raw(raw)`），在这里等待会让
        下一条消息根本读不进来，合并也就无从谈起。
        """
        from ling.domains.attention.tickets import note_inbound
        from ling.infra.models import utcnow
        from ling.kernel.ticket_availability import current_ticket_availability

        conversation = ConversationService(
            self._session, actor_id=self._actor_id, persona_id=self._persona_id
        )
        row = await conversation.adopt_input(
            wake_source.id if wake_source else None, window.id,
            role="user",
            text=display_text,
            attention_state="unseen", handled_reason=selection_key,
            sender_subject_id=subject_id,
        )
        # 撤回要靠平台 id 找到本地那行；续跑时也按本地 id 查回平台 id。
        if not wake_source:
            await self._remember_platform_message_id(row.message_id, envelope)
        availability = await current_ticket_availability(self._session, self._actor_id)
        snapshot = self._runtime_snapshot
        reply_when_available = bool(
            snapshot is not None
            and getattr(snapshot.config.dialogue, "reply_when_available", False)
        )
        # 媒体在上面已经登记过证据；续跑只需要文字段（不重复登记媒体）。
        stored = envelope.model_copy(update={
            "parts": [part for part in envelope.parts if part.modality.value == "text"],
        })
        if wake_source:
            from ling.contracts.v1 import InputPart, Modality

            stored = stored.model_copy(update={"parts": [InputPart(modality=Modality.text, text=text)]})
        trusted = (
            {"scope": self._trusted_instance_key[0], "instance_id": self._trusted_instance_key[1]}
            if self._trusted_instance_key is not None else None
        )
        moment = utcnow()
        noted = await note_inbound(
            self._session,
            actor_id=self._actor_id,
            window_id=window.id,
            subject_id=subject_id,
            message_id=row.message_id,
            envelope=stored.model_dump(mode="json"),
            channel=str(getattr(self._connector, "connector_id", "") or "").split(".", 1)[0],
            trusted_instance=trusted,
            availability=availability,
            reply_when_available=reply_when_available,
            urgent=_looks_urgent(text), group_address=group_address, mention_ids=self._mention_ids,
            now=moment,
        )
        # 由统一入站事务连同事件认领一起提交。
        emit_event(
            logger,
            logging.INFO,
            event_name="inbound_ticketed",
            message="直接提醒进入待看票据",
            attributes={
                "window_id": window.id,
                "ticket_id": noted.ticket_id,
                "wait_reason": noted.wait_reason,
                "pending_count": noted.count,
                "busy_kind": noted.busy_kind or "",
                "due_in_ms": max(0, int((noted.due_at - moment).total_seconds() * 1000)),
            },
        )
        if group_address:
            reason = "群里有人找她，等她决定是否打开"
        elif noted.wait_reason == "busy" and availability.ordinary.busy:
            reason = f"她{availability.ordinary.label}，等她瞄到消息或忙完再看"
        elif noted.wait_reason == "urgent":
            reason = "看起来很急，马上看"
        else:
            reason = "对方可能还在接着说，等说完一起看"
        return BridgeResult(
            accepted=True,
            reason=reason,
            action="先放着",
            subject_id=subject_id,
            window_id=window.id,
            decision="deferred_attention",
            media_evidence_ids=media_ids,
            media_note=media_note,
            processing_status="waiting", processing_reason="ticket_mention" if group_address else f"ticket_{noted.wait_reason}",
            processing_setting=None if group_address else (
                {"key": "dialogue.reply_when_available", "source": "global", "value": True}
                if noted.wait_reason == "busy"
                else {"key": "dialogue.inbound_merge_enabled", "source": "global", "value": True}
                if noted.wait_reason == "burst" else None
            ),
            processing_next_check_at=None if group_address else noted.due_at, processing_busy_kind=noted.busy_kind,
            processing_ticket_id=noted.ticket_id, processing_message_id=row.message_id,
            processing_message_ids=noted.message_ids, processing_observed_at=moment,
        )

    async def _ticket_texts(
        self,
        window_id: str,
        message_ids: tuple[str, ...],
        resume_message_id: str | None,
        *,
        fallback: str,
    ) -> tuple[str, str, set[str]]:
        """返回合并正文、当前原文和决策实际覆盖的消息。只取仍可见的用户消息。"""
        from ling.domains.conversation.service import visible_to_model

        rows = (
            await self._session.execute(
                select(Message.id, Message.text)
                .where(
                    Message.id.in_(list(message_ids)),
                    Message.window_id == window_id,
                    Message.role == "user",
                    visible_to_model(),
                )
                .order_by(Message.sequence)
            )
        ).all()
        parts = []
        decision_ids: set[str] = set()
        for row in rows:
            part = str(row.text or "").strip()
            if not part:
                continue
            decision_ids.add(row.id)
            parts.append(part)
        merged = "\n".join(parts) or fallback
        own = next((str(row.text or "") for row in rows if row.id == resume_message_id), "")
        return merged.strip(), (own or fallback).strip(), decision_ids

    async def _settle_merged_inputs(
        self, *, handled_as: str, handled_reason: str, viewed_ids: set[str] | None,
    ) -> None:
        """同批消息共享处置结果。决策未覆盖的部分在等待生成时仍可随票据恢复。"""
        if not self._merged_message_ids:
            return
        from sqlalchemy import case, func, update

        from ling.infra.models import utcnow

        viewed = Message.id.in_(viewed_ids or ())
        pending_state = "unseen" if handled_as == "replied" else "missed"
        await self._session.execute(
            update(Message)
            .where(
                Message.id.in_(list(self._merged_message_ids)),
                Message.role == "user",
                or_(Message.attention_state == "unseen", Message.handled_as.in_(("deferred", "failed"))),
            )
            .values(
                attention_state=case((or_(viewed, Message.seen_at.is_not(None)), "seen"), else_=pending_state),
                seen_at=case((viewed, func.coalesce(Message.seen_at, utcnow())), else_=Message.seen_at),
                handled_as=handled_as,
                handled_reason=f"连发合并，与后一条一起处理：{handled_reason}"[:200],
            )
            .execution_options(synchronize_session=False)
        )

    async def _defer_group_attention(self) -> bool:
        """当前配置下，普通群消息是否延后决策。读不到配置按**延后**处理——

        宁可少说一句，也不要在"她本来没在看"的时候突然插话。
        """
        if self.direct_inbound_debug:
            return False
        if not self._group_attention_deferred:
            return True
        if self._runtime_snapshot is not None:
            return bool(self._runtime_snapshot.config.dialogue.group_attention_deferred)
        with contextlib.suppress(Exception):
            effective = await self._config_service().effective()
            return bool(effective.dialogue.group_attention_deferred)
        return True

    def _classify_text(self, text: str) -> tuple[bool, bool, bool]:
        persona = self._runtime_snapshot.persona.view if self._runtime_snapshot else None
        return classify_text(text, display_name=persona.display_name if persona else None)

    def _address_basis(
        self,
        envelope: InteractionEnvelope,
        text: str,
        *,
        targets_other: bool,
        replied_to_actor: bool,
        quoted_other: bool,
    ) -> GroupAddress:
        """只判断当前原件。渠道已从正文剥离 @，显式对象优先于被引作者。"""
        if targets_other:
            return GroupAddress.at_other
        if envelope.mentions_actor:
            return GroupAddress.at_self
        if replied_to_actor:
            return GroupAddress.quote_self
        if self._classify_text(text)[1]:
            return GroupAddress.name
        if quoted_other:
            return GroupAddress.quote_other
        return GroupAddress.unknown_quote if envelope.reply_to else GroupAddress.ordinary

    async def _handle_group_interest(
        self, interest: GroupInterestPlan, *, window: Window, envelope: InteractionEnvelope,
        subject_id: str, text: str, display_text: str, resume_message_id: str | None,
        media_ids: list[str], media_note: str | None, quoted_id: str | None,
    ) -> BridgeResult:
        from ling.domains.attention.service import INTEREST_WATCH_REASON, GroupAttentionScheduler
        from ling.kernel.inbound_intake import GROUP_INTEREST_SPEAKER_SCOPE, record_group_interest

        conversation = ConversationService(self._session, actor_id=self._actor_id, persona_id=self._persona_id)
        defer_seconds = interest.defer_seconds
        deferred = defer_seconds is not None
        next_check_at = None
        msg = await conversation.adopt_input(
            resume_message_id, window.id, role="user", text=display_text,
            handled_as=None if deferred else "ignored",
            handled_reason=INTEREST_WATCH_REASON if deferred else interest.reason,
            sender_subject_id=subject_id,
            attention_state="unseen" if deferred else "missed",
        )
        self.diagnostic_message_id = msg.message_id
        await self._remember_platform_message_id(msg.message_id, envelope)
        await self._note_continuity_input(window, msg, envelope, subject_id, text)
        await self._enqueue_shared_arrangement(msg, envelope, subject_id, text, quoted_id)
        if defer_seconds is not None:
            if envelope.account_ref:
                await self._session.execute(insert(IdempotencyKey).values(
                    id=new_id("idem"), scope=GROUP_INTEREST_SPEAKER_SCOPE,
                    key=msg.message_id, result_ref=envelope.account_ref,
                ).on_conflict_do_nothing(index_elements=[IdempotencyKey.scope, IdempotencyKey.key]))
            next_check_at = await GroupAttentionScheduler(self._session, actor_id=self._actor_id).watch_interest(
                window.id, message_id=msg.message_id, delay=defer_seconds,
            )
        if self._audio_claim:
            await self._audio_claim.finish()
        await self._session.commit()
        record_group_interest(interest, window_id=window.id)
        return BridgeResult(
            accepted=True, reason=interest.reason, decision=interest.action,
            subject_id=subject_id, window_id=window.id, delivered=False,
            media_evidence_ids=media_ids, media_note=media_note,
            handled_as=None if deferred else "ignored",
            processing_status="waiting" if deferred else "ignored",
            processing_reason=interest.reason,
            processing_next_check_at=next_check_at,
            processing_hard_rule=True if interest.reason in {
                "quiet_hours", "group_budget_exceeded", "repeat_already_claimed", "poke_ignored",
            } else None,
            processing_setting=(
                self._resolved_processing_setting("group_turn_budget")
                if interest.reason == "group_budget_exceeded" else None
            ),
        )

    def _resolved_processing_setting(self, key: str) -> dict[str, str | bool | GroupLimit] | None:
        if self._runtime_snapshot is None:
            return None
        field = getattr(self._runtime_snapshot.resolved, key)
        return {"key": f"dialogue.{key}", "source": field.source, "value": field.value}

    async def _before_waking(
        self, *, window: Window, subject_id: str, envelope: InteractionEnvelope, text: str,
        source_id: str | None, ticket: TicketResume | None, is_group: bool, addressed: bool, targets_other: bool,
    ) -> BridgeResult | Wake | None:
        """临近唤醒时重验原件和当前权限，不把票据上的旧优先级当作授权。"""
        from ling.domains.conversation.service import visible_to_model
        from ling.domains.presence.availability import rest
        from ling.domains.work.service import serialize
        from ling.infra.models import utcnow
        from ling.kernel.sleep_interrupt import interrupt_sleep
        from ling.settings.window_policy import runtime_window_snapshot_in_session

        db = self._session
        await serialize(db, self._actor_id)
        now = utcnow()
        state = await rest(db, self._actor_id, now)
        if state.mode != "sleep":
            await db.commit()
            return None
        if ticket:
            await ticket.require_current(db)
        source_ids = ticket.message_ids if ticket else ((source_id,) if source_id else ())
        current = await db.scalar(select(Window.id).where(
            Window.id == window.id, Window.actor_id == self._actor_id, Window.subject_id == window.subject_id,
            Window.channel == window.channel, Window.visibility == window.visibility, Window.archived.is_(False),
            Window.recovery_owner_subject_id.is_(None), Window.contact_unavailable_reason.is_(None),
        ).with_for_update())
        allowed = current and await self._group_sender_allowed(envelope)
        urgent = _looks_urgent(text)
        if allowed and source_ids:
            originals = (await db.execute(select(Message.id, Message.text).where(
                Message.id.in_(source_ids), Message.window_id == window.id, Message.role == "user",
                Message.sender_subject_id == subject_id, Message.retracted_at.is_(None),
                Message.recalled_at.is_(None), visible_to_model(),
            ).with_for_update())).all()
            allowed = len(originals) == len(source_ids)
            if ticket:
                urgent = any(_looks_urgent(row.text) for row in originals)
        if not allowed:
            if ticket and current:
                ticket.sleep_deferred = True
            return BridgeResult(
                accepted=True, reason="来信已撤回或接收资格改变", subject_id=subject_id, window_id=window.id,
                decision="silence", processing_status="ignored", processing_reason="wake_source_unavailable",
            )
        cfg = self._config_service()
        snapshot = await runtime_window_snapshot_in_session(db, cfg, window.id)
        policy = snapshot.config.dialogue
        if ticket and policy.reply_when_available and not urgent:
            ticket.sleep_deferred = True
            return BridgeResult(
                accepted=True, reason="仍在睡眠中", subject_id=subject_id, window_id=window.id,
                decision="deferred_attention", processing_status="waiting", processing_reason="ticket_sleeping",
            )
        if is_group:
            budget = snapshot.resolved.group_turn_budget.value
            if (not policy.group_reply_delivery_enabled
                    or not (policy.direct_inbound_debug or (urgent and not targets_other))
                    or (not addressed and exhausted(budget, await self._recent_actor_turns(window.id, budget)))):
                if source_id:
                    original = await db.get(Message, source_id)
                    if original and original.attention_state == "unseen" and not original.turn_id:
                        original.handled_reason = None
                return BridgeResult(
                    accepted=True, reason="群消息保持未读", subject_id=subject_id, window_id=window.id,
                    decision="deferred_attention", processing_status="waiting", processing_reason="group_attention_wait",
                )
        woke = await interrupt_sleep(
            db, actor=self._actor_id, cfg=await cfg.effective(), now=utcnow(),
            generation=state.generation, reason="immediate", is_group=is_group,
        )
        if not woke and (await rest(db, self._actor_id, utcnow())).mode == "sleep":
            raise WindowOriginConflictError("当前睡眠归属已变化")
        await db.commit()
        return woke

    async def _group_sender_allowed(self, envelope: InteractionEnvelope) -> bool:
        # 直接点名按原接收规则复查。后台主动参与的账号授权范围更窄。
        if getattr(self._connector, "connector_id", None) not in {"onebot", "qqbot"}:
            return True
        from ling.kernel.access import check_access
        from ling.settings.connector_overrides import current_access_snapshot

        access = await current_access_snapshot(self._session, settings=self._settings)
        permission = check_access(
            envelope.account_ref, mode=access.mode, allow_list=access.allow_list,
            group_id=group_id_from_window_ref(envelope.window_ref), allow_groups=access.allow_groups,
        )
        return permission.allowed or (permission.reply_when_addressed and envelope.mentions_actor)

    async def _decide(
        self,
        window: Window,
        text: str,
        subject_id: str,
        is_group: bool,
        *,
        channel_mentioned: bool = False,
        replied_to_actor: bool = False,
        targets_other: bool = False,
        source_id: str | None = None,
        group_envelope: InteractionEnvelope | None = None,
        recent_exchange: str = "",
        observed_input: str = "",
        combine_private: bool = False,
        # 票据续跑时她看到这些消息的处境（见 `TicketResume.note`）。
        attention_note: str = "",
    ):  # noqa: ANN202
        is_question, text_mentioned, explicitly_asked = self._classify_text(text)
        if targets_other:
            text_mentioned = explicitly_asked = replied_to_actor = False
        mentioned = channel_mentioned or text_mentioned or replied_to_actor
        budget = DecisionContext.group_turn_budget
        config_reader = self._config_service()
        persona_id = self._persona_id
        if self._runtime_snapshot is not None:
            from ling.settings.window_policy import FixedConfigReader

            config_reader = FixedConfigReader(self._runtime_snapshot.config)
            persona_id = self._runtime_snapshot.persona
            budget = self._runtime_snapshot.resolved.group_turn_budget.value
        else:
            # 配置读失败退回默认，不阻断对话。
            with contextlib.suppress(Exception):
                budget = (await config_reader.effective()).dialogue.group_turn_budget
        recent = await self._recent_actor_turns(window.id, budget) if is_group else 0
        ctx = DecisionContext(
            is_group=is_group,
            mentioned=mentioned,
            # 私聊恒为"对我说"；群聊看是否点名/引用机器人
            addressed_to_actor=(not is_group) or mentioned,
            recent_exchange=recent_exchange,
            is_question=is_question,
            recent_actor_turns=recent,
            explicitly_asked=explicitly_asked,
            has_meaningful_text=bool(text.strip()),
            group_turn_budget=budget,
        )
        if is_group:
            self.diagnostic_addressed = ctx.addressed_to_actor or ctx.explicitly_asked
        speaker = subject_id if not is_group else None
        group_source = source_id if is_group else None
        memory = None
        if is_group and group_source and self._runtime_snapshot:
            speaker = await self._session.scalar(select(Message.sender_subject_id).where(
                Message.id == group_source, Message.window_id == window.id, Message.role == "user",
                Message.sender_subject_id == subject_id, Message.retracted_at.is_(None),
                Message.memory_hidden_at.is_(None),
            ))
            if speaker:
                memory = self._runtime_snapshot.config.for_window(window, self._trusted_instance_key).memory
        situation_reader = make_situation_reader(
            self._session,
            actor_id=self._actor_id,
            window_id=window.id,
            subject_id=speaker,
            group_memory_policy=memory,
            persona_id=persona_id,
            include_activity=True,
            life_policy=self._runtime_snapshot.config.life if self._runtime_snapshot else None,
        )
        if attention_note or not is_group:
            base_reader = situation_reader

            async def situation_reader():  # noqa: ANN202 - 与 make_situation_reader 同形
                situation = await base_reader()
                previous = None
                if not is_group and situation.show_current_state:
                    current = (*self._merged_message_ids, source_id) if source_id else ()
                    previous = await previous_private_reply(self._session, window, subject_id, current)
                return replace(situation, attention_text=attention_note, previous_reply=previous)

        async def authorized() -> bool:
            pilot = pilot_dispatch.get()
            if pilot is not None and not await pilot.valid():
                return False
            if not group_envelope or not await self._group_sender_allowed(group_envelope):
                return False
            source = await self._session.scalar(select(Message.id).join(Window, Window.id == Message.window_id).where(
                Message.id == group_source, Message.window_id == window.id, Message.role == "user",
                Message.sender_subject_id == subject_id, Message.retracted_at.is_(None),
                Message.memory_hidden_at.is_(None), Window.archived.is_(False),
                func.coalesce(Window.connector_window_ref, Window.title)
                == (pilot.target if pilot else group_envelope.window_ref),
            ))
            return source is not None

        return await AutonomyTurnService(
            router=self._router,
            before_model_call=self._audio_claim.before_effect if self._audio_claim else None,
            config_reader=config_reader,
            situation_reader=situation_reader,
            persona_reader=make_persona_reader(
                self._session, persona_id=persona_id, scenario=scenario_key_for(ctx)
            ),
        ).choose(
            ctx,
            text=observed_input or text,
            combine_private=combine_private,
            # 零 LLM 客套闭环熔断：同一窗口的连续几句由进程级守卫记着，
            # 她自己发出去的话在投递确认后由 `record_actor_utterance` 补进来。
            air_guard=shared_air_guard(),
            window_id=window.id,
            speaker_id=subject_id,
            is_bot_speaker=False,
            group_target_signals=GroupTargetSignals(mentions_other_name=True) if targets_other else None,
            direct_inbound_debug=self.direct_inbound_debug,
            group_session=self._session if is_group else None,
            group_sources=(group_source,) if is_group and group_source else (),
            group_candidates=1 if is_group and group_source else 0,
            group_persona_id=persona_id if is_group else None,
            authorized=authorized if is_group and group_source else None,
        )

    async def _recent_actor_turns(self, window_id: str, limit: GroupLimit) -> int:
        from ling.domains.attention.service import recent_actor_turns

        return await recent_actor_turns(self._session, window_id, minutes=period(limit))

    def _current_capabilities(self):
        """这条入站消息**所属渠道**的能力声明，喂给提示词决定能列哪些动作。

        返回 `CapabilityDescriptor`，取不到时返回 ``None``（按"没有外部渠道"
        处理，提示词不列渠道动作）。

        ## 为什么可以放心用 `self._connector`

        `InboundBridge` 是**每条入站事件构造一次**的（见
        `inbound_intake`：`InboundBridge(session, connector=connector, ...)`），
        而那个 `connector` 就是**这条消息来的那个实例**。所以这里取到的必然是
        对的号，不是"随便哪个连接器"。

        ## 但这个前提将来会变

        多实例运行时改造（`b323ed6` 那轮只做了数据层，运行时还没做）之后，
        如果 `InboundBridge` 被改成复用、或改成持有"渠道 → 连接器"的表，
        那么 `self._connector` 就不再天然等于"这条消息的来源实例"了。
        **到那时这里必须改成按 `envelope.instance_id` 取对应的那个**，
        否则能力会从一个实例串到另一个实例上——而这不会报错，只会让她
        在 A 号上看到 B 号才能做的动作。

        写下这段是因为"取错号"的失败是**静默**的：提示词里多一个 `[poke:…]`
        没有任何日志。
        """
        caps = getattr(self._connector, "capabilities", None)
        if not callable(caps):
            return None
        try:
            return caps()
        except Exception:  # noqa: BLE001 - 取不到能力不该让整轮失败
            # 能力只影响提示词**列什么**，不影响这一轮能不能跑。
            # 取不到就按无渠道处理（fail-closed：不列做不到的动作）。
            return None

    async def _run_turn(
        self,
        *,
        window_id: str,
        subject_id: str,
        turn_id: str,
        text: str,
        effective: object,
        attempt: int = 1,
        persona_id: str | None = None,
        source_account: str | None = None,
        # 当前这条入站消息的平台 message id（连接器给的）。上下文靠它渲染
        # `[msg_id:…]`——她最常引用的就是"正在回的这条"。
        current_message_platform_id: str | None = None,
        # 这条消息里的称呼（群里 = 群名片优先）。与 `source_account` 一样，
        # 它属于"这一条消息"，不是"这个人"，所以只能沿调用链透传，
        # 不能从库里读——库里那一列是旁路同步的结果，可能还没写进去。
        sender_name: str | None = None,
        sender_role: str | None = None,
        reply_reference: ReplyReference | None = None,
        group_history: GroupHistoryAccess | None = None,
        jargon_audience: GroupJargonAudience | None = None,
        user_sent_voice: bool = False,
        # 票据续跑时她看到这些消息的处境，进上下文的 self_state 车道。
        attention_note: str = "",
        # 对方分享的 B 站视频她看到了什么（带来源标注的外部观察），进 media 车道。
        shared_media_note: str = "",
        qq_browse: QQBrowse | None = None,
        choose_in_reply: bool = False,
        pending_read_ids: tuple[str, ...] = (),
        pending_quote: _ContactQuote | None = None,
        opened_through: int = 0,
    ) -> TurnResult:
        """跑一轮，返回 ``TurnResult``（正文/状态/表达方式/失败原因/为什么没交付）。

        失败原因（``error``）是 ``turn.failed`` 事件里的原样字典
        （``code / message / retriable``，未捕获异常那条路多一个 ``detail``）。
        它必须往上传：调用方要拿 ``code`` 写进"没有可交付文本"的原因里，
        否则运维只知道轮次失败、不知道去改哪里。正常结束时为 ``None``。

        ``suppressed_reason`` 是 ``turn.completed`` 自带的"生成了但没对外
        交付"的原因（发言权被另一个窗口占着）。它以前被这里**整条丢掉**：
        事件里写着"另一个窗口正在说话，内容未对外交付"，而 bridge 只能说
        "没有可交付文本（state=completed）"——两种完全不同的故障在日志里
        长得一模一样。
        """
        from ling.kernel.marker_stream import read_light_interactions, strip_all_markers
        from ling.kernel.platform_turn import platform_events

        queue = await self._coordinator.run_turn(  # type: ignore[attr-defined]
            window_id=window_id,
            subject_id=subject_id,
            turn_id=turn_id,
            attempt=attempt,
            user_text=text,
            config=effective,
            persona_id=persona_id,
            # 这一轮所在渠道的能力声明，决定提示词能列哪些动作
            # （`[poke:…]` 只有真的能拍的渠道才该出现）。
            channel_capabilities=self._current_capabilities(),
            **({"recall_connector": self._connector} if (
                pilot_dispatch.get() is None and callable(getattr(self._connector, "recall", None))
            ) else {}),
            # 记忆要记下"是哪个号说的"，合并后才能无损拆分
            source_account=source_account,
            # 「当前这句是谁说的」——群里用它给最后一行署名（群名片优先）
            sender_name=sender_name,
            **({"sender_role": sender_role} if sender_role else {}),
            current_message_platform_id=current_message_platform_id,
            reply_reference=reply_reference,
            **({"group_history": group_history} if group_history is not None else {}),
            **({"jargon_audience": jargon_audience} if jargon_audience is not None else {}),
            **({"user_sent_voice": True} if user_sent_voice else {}),
            **({"attention_note": attention_note} if attention_note else {}),
            **({"shared_media_note": shared_media_note} if shared_media_note else {}),
            **({"direct_inbound_debug": True} if self.direct_inbound_debug else {}),
            **({"choose_in_reply": True} if choose_in_reply else {}),
            **({"qq_browse": qq_browse} if qq_browse is not None else {}),
        )
        reply_text = ""
        reply_message_id: str | None = None
        partial_text = ""
        state = "unknown"
        expression: dict | None = None
        verbatim = False
        actions: list[LightInteractionAction] = []
        reply_target: ReplyTarget | None = None
        error: dict | None = None
        suppressed_reason: str | None = None
        raw_chars = 0
        quote_dropped: str | None = None
        timed_out = False
        deferred = False
        deferred_due_at: datetime | None = None
        deferred_id: str | None = None
        silent = False
        operation_unconfirmed = False
        recall_result = None
        target = ReplyReceiptTarget(window_id, turn_id, attempt, None)
        wait_seconds = turn_wait_seconds(effective)
        async for event in platform_events(
            queue, target=target, actor_id=self._actor_id, subject_id=subject_id, timeout=wait_seconds,
        ):
            if event.event == "turn.timeout":
                # **超时不等于没内容**：已经流出来的部分还在（`CancelRegistry`
                # 逐 delta 记着），而且生成任务仍在跑、最终会把正文写进
                # `messages`。所以这里**不能**当作"没有可交付文本"收场。
                timed_out = True
                logger.warning(
                    "轮次 %s 超过 %.0f 秒未结束（已生成 %d 字），转交收尾/续发",
                    turn_id,
                    wait_seconds,
                    len(partial_text),
                )
                break
            name = event.event
            data: dict = event.data
            if name in {"turn.checking", "turn.superseded", "turn.receipts"}:
                return TurnResult(state=name[5:], parts_sent=data.get("parts_sent", 0),
                                  parts_total=data.get("parts_total", 0))
            # 首次生成内容或确认本轮决策时就记下已读。对方可能在生成后、发送前撤回。
            if pending_read_ids and (
                name in {"turn.completed", "turn.deferred"} or (name == "delta" and data.get("text"))
            ):
                conversation = ConversationService(self._session, actor_id=self._actor_id)
                await conversation.record_platform_open(window_id, through_sequence=opened_through)
                await conversation.mark_seen(window_id, message_ids=list(pending_read_ids))
                if pending_quote and pending_quote.message_id == pending_read_ids[0]:
                    await pending_quote.after_read(self._session, window_id, subject_id)
                await self._session.commit()
                pending_read_ids = ()
            if name == "turn.deferred":
                deferred = True
                due_at = data.get("due_at")
                if isinstance(due_at, str):
                    with contextlib.suppress(ValueError):
                        deferred_due_at = datetime.fromisoformat(due_at)
                delay_id = data.get("delay_id")
                if isinstance(delay_id, str):
                    deferred_id = delay_id
                continue
            if name == "delta":
                # 记下已流出的部分：超时收场时要用它判断"是不是真的什么都没说"。
                partial_text += str(data.get("text") or "")
                continue
            if name in {"turn.completed", "turn.stopped", "turn.failed"}:
                silent = data.get("decision") == "silence"
                operation_unconfirmed = data.get("operation_unconfirmed") is True
                if name == "turn.completed" and data.get("decision") == "recall":
                    recall_result = data.get("recall_result")
                state = name.removeprefix("turn.")
                message = data.get("message") or {}
                reply_message_id = message.get("message_id")
                reply_text = str(message.get("text") or "")
                if message.get("output_modality") == "voice":
                    from ling.infra.models import Message

                    voice_message = await self._session.get(
                        Message,
                        message.get("message_id"),
                        populate_existing=True,
                    )
                    if (voice_message and voice_message.turn_id == turn_id
                            and voice_message.window_id == window_id and voice_message.attempt == attempt
                            and voice_message.role == "actor"):
                        reply_text = voice_message.text
                    else:
                        return TurnResult(state="checking")
                verbatim = name == "turn.completed" and data.get("verbatim") is True
                expression = data.get("expression") or expression
                actions, reply_target = read_light_interactions(data)
                # 事件里已经有这两个事实，就必须接住（见 docstring）。
                suppressed_reason = str(data.get("suppressed_reason") or "") or None
                quote_dropped = str(data.get("quote_dropped") or "") or quote_dropped
                with contextlib.suppress(TypeError, ValueError):
                    raw_chars = int(data.get("raw_chars") or 0)
                if name == "turn.failed":
                    # 失败原因原来只塞在 SSE 事件里，**日志里一个字都没有**。
                    # 于是"她没回"在运维侧不可解释：既可能是模型挂了，
                    # 也可能是权限/窗口/上下文的问题。这里必须留痕。
                    #
                    # 而且不能只读 ``detail``：``ModelError`` 那条路填的是
                    # ``code/message``，``detail`` 是空的——只读 detail 正是
                    # "失败：turn.failed |" 后面什么都没有的原因。
                    error = dict(data.get("error") or {})
                    logger.warning(
                        "轮次 %s 失败（%s）：%s",
                        turn_id,
                        state,
                        describe_turn_failure(data),
                    )
        # 出站前再洗一次：`turn.completed` 的正文已经干净，但"她的话"最终
        # 是从这里发出去的——半截标记（模型被打断时的残片）必须在这一步也挡住。
        from ling.domains.media.watch import clean_reply_text

        cleaned = reply_text if verbatim else strip_all_markers(clean_reply_text(reply_text)).strip()
        if not cleaned and reply_text:
            # 事件里带来的正文非空，在**这一层**被洗空了：这不是"模型没说话"。
            # 原始字数取两者之间较大的那个，`describe_no_text` 才说得清。
            raw_chars = max(raw_chars, len(reply_text))
        return TurnResult(
            text=cleaned,
            reply_message_id=reply_message_id,
            silent=silent,
            operation_unconfirmed=operation_unconfirmed,
            recall_result=recall_result,
            state="timeout" if timed_out else state,
            expression=expression,
            error=error,
            suppressed_reason=suppressed_reason,
            raw_chars=raw_chars,
            timed_out=timed_out,
            wait_seconds=wait_seconds,
            deferred=deferred,
            deferred_due_at=deferred_due_at,
            deferred_id=deferred_id,
            # 只报字数、不报正文：日志/返回值里不需要把她的话再抄一份。
            partial_chars=len(partial_text),
            quote_dropped=quote_dropped,
            actions=[] if timed_out else actions,
            reply_target=None if timed_out else reply_target,
        )

    async def _deliver(
        self,
        *,
        envelope: InteractionEnvelope,
        text: str,
        subject_id: str,
        expression: dict | None = None,
        actions: list[LightInteractionAction] | None = None,
        reply_target: ReplyTarget | None = None,
        # 段级幂等键的来源：()`plan_{turn_id}`, 序号)`。**必须由 turn 派生**——
        # 原实现用的是 `plan_{uuid4()}`，重投必然拿到新 plan_id，幂等直接失效，
        # 那正是"重投必然重发第 1 段"的根因（调研 §5 P0-1）。
        turn_id: str | None = None,
        group_max_parts: int | None = None,
        legacy_group_plan: bool = False,
        first_group_check: Callable[[], Awaitable[bool]] | None = None,
        receipt: ReplyReceiptTarget | None = None,
        receipts: _ReceiptTimes | None = None,
    ) -> ReplyDelivery:
        """按顺序投递回复，返回确认的段数及是否仍有待确认的投递。

        **每段只在上一段拿到真实回执之后才发**——这就是"不是一次全倒出去"。

        六条硬约束：
        1. 群聊按语义和显式换行分段，已有投递计划的轮次继续沿用原分段规则。
        2. **分段必须按渠道硬上限切**：`plan_parts` 收
           `max_part_chars=capabilities().max_text_length`。这是物理约束，
           与 `MAX_SEGMENT_CHARS`（220，只管"切不切"）不是一回事。
           拿不到能力时 `plan_parts` 用保守兜底值，也绝不产出"肯定发不出去"的段
        3. **段级幂等**：`(plan_id, ordinal)` 已送达 → **跳过**；
           结果未知（uncertain / 运行中）→ **不重发**，交给对账。
           这一条让"事件认领被释放后的重投"变成"续发剩下的段"。
        4. 回执缺失/不明/失败 → **停止后续段**，不盲目重发
        5. 段间节奏与限速：最小间隔 + 抖动 + 每窗口令牌桶（见文件顶部常量），
           并把**同一窗口**的发送串行起来（两个轮次不能交错说话）
        6. 段间停顿是**模拟节奏**，绝不写进 delivery 回执

        为什么超限不再导致"部分送达 + 尾段丢失"：切分在这里就按渠道上限做完
        （见约束 2），所以 `DeliveryService.deliver` 里的超限拦截只是防御性的，
        正常情况下不可达。原先的 `break` 也因此只对**真发不出去**的失败生效
        （渠道不可达/平台拒收），而不是"这一段太长"。
        """
        from ling.capabilities.delivery import DeliveryService
        from ling.domains.persona.service import DEFAULT_TYPING_CHARS_PER_SECOND
        from ling.infra.delivery_ledger import PreSendAuthSnapshot
        from ling.kernel.outbox import prepare_reliable_outbound_plan

        is_group = is_group_window_ref(envelope.window_ref)
        projection: tuple[str, tuple[str, ...]] | None = None

        async def projection_allowed() -> bool:
            if self._ticket and not await self._ticket.claim.current(self._session):
                return False
            identity = IdentityService(self._session)
            if self._independent_contact and not await identity.independent_contact(subject_id):
                return False
            route = getattr(self, "_private_path", None)
            if not is_group and route and (
                getattr(self._connector, "_ling_runtime_active", True) is False
                or getattr(self._connector, "login_account_mismatch", False)
                or (getattr(self._connector, "configured_account_id", "") or "") != route[1]
                or await identity.resolve_account(
                    envelope.connector_instance, envelope.account_ref or "", private_path=route,
                ) != (None if self._independent_contact else subject_id)
            ):
                return False
            # A permission can change while the delivery ledger claims the
            # first part. Recheck exactly what this response was built from.
            if projection is None:
                return True
            from ling.kernel.pending_reply import projections_current

            window_id, sources = projection
            current = await self._session.get(Window, window_id, populate_existing=True)
            if current is None or current.archived or current.contact_unavailable:
                return False
            access = await self._group_history_access(current, envelope.window_ref) if is_group else None
            return await projections_current(
                self._session, sources=sources, subject_id=subject_id, window_id=current.id,
                group_sources=(access.source_ids if access else frozenset()) if is_group else None,
            )

        sent = 0

        async def before_send() -> bool:
            if self._group_arrival and not await group_routing.permitted(
                self._session, self._group_arrival.window_id, arrival_id=self._group_arrival.id,
            ):
                return False
            if not await projection_allowed():
                return False
            return sent > 0 or first_group_check is None or await first_group_check()

        async def delivery_allowed(confirmed: str = "") -> bool:
            nonlocal projection, sent
            sent = int(bool(confirmed))
            pilot = pilot_dispatch.get()
            if pilot is not None and not await pilot.valid():
                return False
            if self._group_arrival and not await group_routing.permitted(
                self._session, self._group_arrival.window_id, arrival_id=self._group_arrival.id,
            ):
                return False
            if is_group and not await self._group_sender_allowed(envelope):
                return False
            withdrawn = False
            window_matches = True
            if turn_id:
                delivery_turn = await self._session.get(Turn, turn_id, populate_existing=True)
                if receipt and (
                    not delivery_turn or receipt.turn_id != turn_id or delivery_turn.attempt != receipt.attempt
                    or delivery_turn.window_id != receipt.window_id
                ):
                    return False
                if delivery_turn is not None:
                    current = await self._session.get(Window, delivery_turn.window_id, populate_existing=True)
                    window_matches = (
                        current is not None and not current.archived
                        and current.platform_reference == (pilot.target if pilot else envelope.window_ref)
                    )
                    if window_matches and current:
                        from ling.kernel.pending_reply import needs_recheck

                        refs = await self._session.scalar(select(Message.context_sources).where(
                            Message.turn_id == turn_id, Message.window_id == current.id,
                            Message.attempt == delivery_turn.attempt, Message.role == "actor",
                            *([Message.id == receipt.message_id] if receipt else []),
                        ).order_by(Message.sequence.desc()).limit(1))
                        if projection is not None and projection != (current.id, tuple(refs or ())):
                            return False
                        if refs and needs_recheck(refs):
                            projection = current.id, tuple(refs)
                            if not await projection_allowed():
                                return False
                    # 票据续跑：一起看的其余几条也算这一轮的输入，撤回任何一条都中止。
                    if self._ticket and not is_group and receipt and await self._ticket.interrupted(
                        self._session, subject_id=subject_id, target=receipt, confirmed=confirmed,
                    ):
                        return False
                    source_match = Message.turn_id == turn_id
                    if self._merged_message_ids or self._mention_ids:
                        source_match = or_(
                            source_match, Message.id.in_(self._merged_message_ids + self._mention_ids)
                        )
                    withdrawn = bool(await self._session.scalar(
                        select(Message.id).where(
                            source_match, Message.role == "user",
                            or_(Message.retracted_at.is_not(None), Message.memory_hidden_at.is_not(None)),
                        ).limit(1)
                    ))
            plan = prepare_reliable_outbound_plan(
                delivery_key=turn_id or envelope.window_ref, text=text,
                channel=str(getattr(self._connector, "connector_id", "")),
                supports_multi_bubble=False,
                auth_snapshot=PreSendAuthSnapshot(
                    message_withdrawn=withdrawn,
                    connection_alive=getattr(self._connector, "_ling_runtime_active", True) is not False,
                    expected_window_id=envelope.window_ref,
                    current_window_id=envelope.window_ref if window_matches else "",
                ),
            )
            return plan.allowed

        if turn_id:
            from ling.capabilities.voice_reply import VoiceReplyService
            from ling.config import get_settings
            from ling.infra.models import Message

            voice_message = await self._session.scalar(
                select(Message)
                .where(
                    Message.turn_id == turn_id,
                    Message.role == "actor",
                    Message.output_modality == "voice",
                    *([Message.id == receipt.message_id, Message.attempt == receipt.attempt] if receipt else []),
                )
                .order_by(Message.sequence.desc())
                .limit(1)
            )
            if voice_message is not None:
                if not await delivery_allowed() or not await _voice_delivery_still_allowed(self._session, voice_message):
                    voice_message.speech_delivery_state = "cancelled"
                    from ling.capabilities.voice_reply import record_voice_reply

                    await record_voice_reply(self._session, voice_message)
                    await self._session.commit()
                    return ReplyDelivery(parts_sent=0, parts_total=1)
                from ling.domains.media.assets import AssetError
                from ling.domains.media.exports import ExportDenied

                already_delivered = voice_message.speech_delivery_state == "delivered"
                try:
                    # 外发语音只使用已合成的音频资产。明文要到确认后才可恢复。
                    delivered = await VoiceReplyService(
                        self._session,
                        settings=self._settings or get_settings(),
                    ).deliver(
                        voice_message,
                        connector=self._connector,
                        window_ref=envelope.window_ref,
                        subject_id=subject_id,
                        is_group=is_group,
                        **cast(Any, {"before_send": before_send} if projection or first_group_check or self._ticket else {}),
                        **cast(Any, {"actions": actions} if actions else {}),
                        **cast(Any, {"reply_target": reply_target} if reply_target else {}),
                    )
                except (AssetError, ExportDenied):
                    if not is_group:
                        raise
                    voice_message.speech_delivery_state = "failed"
                    await self._session.flush()
                    return ReplyDelivery(parts_sent=0, parts_total=1)
                if delivered and not already_delivered and receipts is not None:
                    receipts.confirm()
                await self._session.commit()
                if delivered and self.direct_inbound_debug:
                    self._log_first_debug_delivery(turn_id)
                return ReplyDelivery(
                    parts_sent=int(delivered),
                    parts_total=1,
                    uncertain=voice_message.speech_delivery_state == "uncertain",
                )
        result = await deliver_text(
            self._session, connector=self._connector, window_ref=envelope.window_ref,
            actor_id=self._actor_id, subject_id=subject_id, text=text, turn_id=turn_id,
            typing_speed=(self._runtime_snapshot.persona.typing_chars_per_second
                          if self._runtime_snapshot is not None else DEFAULT_TYPING_CHARS_PER_SECOND),
            before_send=before_send, delivery_allowed=delivery_allowed, expression=expression,
            is_group=is_group, debug=self.direct_inbound_debug, instance_key=self._trusted_instance_key,
            actions=actions, reply_target=reply_target, receipt=receipt, receipts=receipts,
            group_max_parts=group_max_parts, legacy_group_plan=legacy_group_plan,
        )
        sticker = (expression or {}).get("sticker")
        if sticker and turn_id and result.parts_sent == result.parts_total and not result.uncertain:
            sticker_delivery = await self._deliver_sticker(
                envelope=envelope, emotion=str(sticker), turn_id=turn_id, subject_id=subject_id,
                is_group=is_group, service=DeliveryService(self._session, before_send=before_send),
                gate=_gate_for(envelope.window_ref), plan_id=f"plan_{turn_id}",
                part_ordinal=result.parts_sent + 1,
                delivery_allowed=lambda: delivery_allowed(text if result.parts_sent else ""),
                first=not result.parts_total, context=text, receipts=receipts if not result.parts_total else None,
            )
            if not result.parts_total:
                return sticker_delivery
        return result

    @staticmethod
    def _log_first_debug_delivery(turn_id: str | None) -> None:
        emit_event(
            logger, logging.INFO, event_name="direct_inbound_first_part_confirmed",
            message="调试模式首段获渠道确认", attributes={"turn_id": turn_id},
        )

    async def _deliver_sticker(
        self,
        *,
        envelope: InteractionEnvelope,
        emotion: str,
        turn_id: str,
        subject_id: str,
        is_group: bool,
        service: object,
        gate: object,
        plan_id: str | None,
        part_ordinal: int | None,
        delivery_allowed: object,
        first: bool = False,
        context: str = "",
        receipts: _ReceiptTimes | None = None,
    ) -> ReplyDelivery:
        """发送纯图或给已送达的正文补图。投递前核对库存和窗口冷却。"""
        from ling.capabilities.sticker_choice import pick_sticker_ref, record_sticker_sent
        from ling.capabilities.sticker_timeline import record_confirmed_sticker
        from ling.config import get_settings
        from ling.contracts.v1 import OperationState
        from ling.ports.channel import OutboundMessage

        channel = str(getattr(self._connector, "connector_id", ""))
        unavailable = ReplyDelivery(parts_sent=0, parts_total=1)
        try:
            turn = await self._session.get(Turn, turn_id)
            window_id = str(turn.window_id) if turn is not None else ""
            data_dir = (self._settings or get_settings()).data_dir
        except Exception as exc:  # noqa: BLE001 - 选图失败不影响正文
            logger.debug("表情包选择失败 turn=%s type=%s", turn_id, type(exc).__name__)
            return unavailable
        async def show_receipt(outcome: object, sticker_id: str) -> None:
            receipt = getattr(outcome, "receipt", None)
            if not window_id or receipt is None:
                return
            try:
                async with self._session.begin_nested():
                    await record_confirmed_sticker(
                        self._session, receipt=receipt, data_dir=data_dir, actor_id=self._actor_id,
                        window_id=window_id, turn_id=turn_id, sticker_id=sticker_id,
                    )
                await self._session.commit()
            except Exception as exc:  # noqa: BLE001 - the platform receipt is already committed
                with contextlib.suppress(Exception):
                    await self._session.rollback()
                logger.warning("sticker_timeline_write_failed (%s)", type(exc).__name__)

        try:
            # 冷却判定、发送、冷却记账必须在**同一把窗口发送锁**里完成：锁外判定的话，
            # 同一窗口并发的两轮会都看到"不在冷却"，再先后拿锁各发一张。
            async with gate.lock:  # type: ignore[attr-defined]
                await gate.pace(first=self.direct_inbound_debug or first)  # type: ignore[attr-defined]
                if not await delivery_allowed():  # type: ignore[operator]
                    return unavailable
                previous = await self._sticker_operation(plan_id) if first and plan_id else None
                if previous is not None and previous.state != OperationState.failed.value:
                    state = previous.state
                    if state == OperationState.uncertain.value:
                        settled = await service.reconcile(self._connector, previous.id)  # type: ignore[attr-defined]
                        await self._session.commit()
                        state = settled.state
                        if state == OperationState.succeeded:
                            sticker_id = previous.payload["sticker_id"]
                            record_sticker_sent(data_dir, window_id, sticker_id=sticker_id)
                            await show_receipt(settled, sticker_id)
                    return ReplyDelivery(
                        parts_sent=int(state == OperationState.succeeded), parts_total=1,
                        uncertain=state not in (OperationState.succeeded, OperationState.failed),
                        has_operation=True,
                    )
                try:
                    picked = pick_sticker_ref(
                        data_dir,
                        channel=channel,
                        window_id=window_id,
                        emotion=emotion,
                        seed=zlib.crc32(turn_id.encode("utf-8")),
                        sticker_id=previous.payload["sticker_id"] if previous is not None else None,
                        context=" ".join(
                            [context, *(part.text or "" for part in getattr(envelope, "parts", ()))]
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - 选图失败不影响正文
                    logger.debug("表情包选择失败 turn=%s type=%s", turn_id, type(exc).__name__)
                    return unavailable
                if picked is None:
                    emit_event(
                        logger,
                        logging.INFO,
                        event_name="sticker_skipped",
                        message="她选了表情包，但此刻渠道/库存/冷却不允许，未发送",
                        attributes={"channel": channel, "emotion": emotion, "turn_id": turn_id},
                    )
                    return unavailable
                sticker_id, ref = picked
                outcome = await service.deliver(  # type: ignore[attr-defined]
                    connector=self._connector,
                    message=OutboundMessage(
                        operation_id=f"op_{uuid.uuid4().hex[:16]}",
                        window_ref=envelope.window_ref,
                        text="",
                        is_group=is_group,
                        media_refs=[ref],
                    ),
                    actor_id=self._actor_id,
                    subject_id=subject_id,
                    payload_extra={
                        "reply_plan": plan_id,
                        "part_ordinal": part_ordinal,
                        "sticker_id": sticker_id,
                        "sticker_emotion": emotion,
                        "sticker_only": first,
                    },
                    plan_id=plan_id,
                    part_ordinal=part_ordinal,
                )
                if receipts is not None and not outcome.skipped and outcome.delivered:
                    receipts.confirm()
                await self._session.commit()
                delivered = bool(
                    outcome.delivered
                    or (outcome.skipped and outcome.state is OperationState.succeeded)
                )
                if delivered:
                    record_sticker_sent(data_dir, window_id, sticker_id=sticker_id)
                    await show_receipt(outcome, sticker_id)
        except Exception as exc:  # noqa: BLE001 - 表情包发送失败不影响正文
            logger.debug("表情包发送失败 turn=%s type=%s", turn_id, type(exc).__name__)
            return unavailable
        if delivered:
            return ReplyDelivery(parts_sent=1, parts_total=1)
        emit_event(
            logger,
            logging.INFO,
            event_name="sticker_not_delivered",
            message="表情包没有确认送达",
            attributes={
                "channel": channel,
                "emotion": emotion,
                "detail": (getattr(outcome, "detail", "") or "")[:200],
            },
        )
        return ReplyDelivery(
            parts_sent=0, parts_total=1, uncertain=outcome.state is OperationState.uncertain,
            has_operation=bool(first and outcome.operation_id and outcome.state is not OperationState.cancelled),
            group_muted=outcome.state is OperationState.cancelled,
        )


__all__ = ["BridgeResult", "InboundBridge"]


_MEDIA_MARKERS = re.compile(r"\[(?:image|voice|video|file)\]")

# 私聊待看票据适用的渠道：异步 IM。Web 是实时聊天，保持即时。
# 与 `inbound_aggregator.DEFAULT_DEBOUNCE_MS` 里防抖大于 0 的渠道一致。
_TICKET_CHANNELS = frozenset({"onebot", "qqbot", "wechat"})

_MIME_KIND = {
    "image": "image",
    "audio": "audio",
    "video": "video",
}


def _kind_of(modality: str, mime_type: str | None) -> str | None:
    """No type evidence means unknown, never an implicit image."""
    if modality in _MIME_KIND:
        return _MIME_KIND[modality]
    if mime_type:
        head = mime_type.split("/", 1)[0].lower()
        if head in _MIME_KIND:
            return _MIME_KIND[head]
    return None
