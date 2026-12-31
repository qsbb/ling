"""Delivery：按渠道能力渲染、发送、记录本地 operation/回执并与平台回执对账。

不变式（设计文档 §1 第 6 条）：
- 计划不是结果。只有拿到平台真实回执才能标 ``succeeded``。
- 结果不确定标 ``uncertain`` 并进入对账，**不重发**不可逆动作。
- 渠道没有能力时返回 ``unsupported``，不假装已联系。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.channel_status import Blocker, delivery_problem
from ling.contracts.v1 import (
    DEFAULT_GROUP_REPLY_MAX_PARTS,
    DeliveryReceipt,
    DeliveryState,
    EmojiLikeAction,
    ErrorCode,
    OperationState,
    PokeAction,
)
from ling.infra.models import DeliveryReceiptRow, IdempotencyKey, Operation, utcnow
from ling.infra.security import new_id
from ling.ops import diagnostics as diag
from ling.ports.channel import (
    ChannelConnector,
    ChannelError,
    ChannelErrorKind,
    OutboundMessage,
    ReceiptQuery,
    delivery_text_digest,
    iter_outbound_attachments,
)
from ling.ports.delivery import DeliveryOutcome, ReceiptClaim

# ---------------------------------------------------------------- 段级幂等
#
# 幂等键作用域：一条逻辑回复的**第几段**。
#   IdempotencyKey(scope=PART_SCOPE, key=f"{plan_id}:{ordinal}")
#   result_ref = 这一段的 operation_id
#
# `plan_id` **必须由本轮 turn 派生**（`bridge._deliver` 用 `plan_{turn_id}`），
# 否则重投会拿到一个新的 plan_id，幂等直接失效——那正是"重投必然重发第 1 段"
# 的根因（原实现的 plan_id 是 `plan_{uuid4()}`）。
PART_SCOPE = "delivery_part"


def group_reply_budget(connector: ChannelConnector, window_ref: str, maximum: int | None) -> int:
    budget = maximum if maximum is not None else DEFAULT_GROUP_REPLY_MAX_PARTS
    remaining = getattr(connector, "remaining_group_replies", None)
    if callable(remaining) and (available := remaining(window_ref)) is not None:
        return max(1, min(budget, available))
    return budget

# 对账状态机的工程初值（依据 docs/OUTBOUND-DELIVERY-RESEARCH.md §5 P0-2）。
# **都没有经过真实 NapCat 长跑验证**，需要按线上观察调整。
RECONCILE_MAX_ATTEMPTS = 6
RECONCILE_BACKOFF_SECONDS = (60, 120, 300, 600, 1200, 1800)
RECONCILE_MAX_AGE_SECONDS = 24 * 3600


# 定时查询最多等首轮退避的时长，另留一轮给取消和结算。进程退出也不会永久占用。
_QUERY_SECONDS = RECONCILE_BACKOFF_SECONDS[0]


@dataclass(frozen=True)
class ReceiptLookup(ReceiptClaim):
    """按认领时的查询条件取回回执，平台等待和超时留在投递能力层。"""

    async def fetch(self, connector: ChannelConnector) -> DeliveryReceipt:
        if self.saved is not None:
            return self.saved
        if self.claim_until is None:
            return await connector.query_receipt(self.request)
        remaining = (self.claim_until - utcnow()).total_seconds() - _QUERY_SECONDS
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining):
            return await connector.query_receipt(self.request)


def _same_reply(operation: Operation, requested: dict, actor_id: str, subject_id: str | None) -> bool:
    """A part key prevents duplicates. Its receipt only proves the original delivery."""
    recorded = operation.payload or {}
    prior_id = recorded.get("message_id") if "speech" in recorded else recorded.get("reply_message_id")
    current_id = requested.get("message_id") if "speech" in requested else requested.get("reply_message_id")
    if not (current_id or prior_id):
        return True
    # Older text parts have no message id. They can match an unambiguous
    # first attempt by recipient, plan, ordinal and nonempty content digest.
    if (not prior_id and not requested.get("text_digest")) or (prior_id and prior_id != current_id):
        return False
    if (operation.actor_id, operation.subject_id) != (actor_id, subject_id):
        return False
    for key in (
        "channel", "instance", "window_ref", "is_group", "target_instance_id", "onebot_account",
        "reply_plan", "part_ordinal", "text_digest", "media_count", "chars",
    ):
        if recorded.get(key) != requested.get(key):
            return False
    if recorded.get("reply_attempt", 1) != requested.get("reply_attempt", 1):
        return False
    if "speech" in requested or "speech" in recorded:
        digest = (requested.get("speech") or {}).get("digest")
        return bool(digest and digest == (recorded.get("speech") or {}).get("digest"))
    return True


def _record_actions(operation: Operation, receipt: DeliveryReceipt) -> None:
    """文字对账不能清掉先前的动作回执，也不能替附带的动作确认成功。"""
    if not operation.payload.get("actions"):
        return
    payload = dict(operation.payload)
    if receipt.actions or "delivered_actions" not in payload:
        payload["delivered_actions"] = [action.model_dump(mode="json") for action in receipt.actions]
    if receipt.emoji_likes:
        payload["emoji_likes"] = [like.model_dump(exclude_none=True) for like in receipt.emoji_likes]
    operation.payload = payload


class DeliveryService:
    """唯一写入 operations / delivery_receipts 的地方。"""

    def __init__(
        self, session: AsyncSession, *, before_send: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._session = session
        self._before_send = before_send

    async def _first_part(self, plan_id: str) -> dict | None:
        first = (await self._session.execute(
            select(Operation.payload)
            .select_from(IdempotencyKey)
            .outerjoin(Operation, Operation.id == IdempotencyKey.result_ref)
            .where(IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == f"{plan_id}:1")
        )).one_or_none()
        return None if first is None else (first[0] or {})

    async def private_reply_budget(
        self, connector: ChannelConnector, window_ref: str, plan_id: str | None,
    ) -> int | None:
        remaining = getattr(connector, "remaining_private_replies", None)
        if not callable(remaining):
            return None
        if plan_id and (payload := await self._first_part(plan_id)) is not None:
            return payload.get("private_max_parts")
        return remaining(window_ref)

    async def original_group_plan(self, plan_id: str) -> tuple[bool, int | None]:
        """Already claimed group replies keep the text previously assigned to each ordinal."""
        payload = await self._first_part(plan_id)
        if payload is None:
            return False, None
        if not payload.get("group_paragraphs"):
            return True, None
        return False, payload.get("group_max_parts")

    async def create_operation(
        self,
        *,
        kind: str,
        actor_id: str,
        subject_id: str | None,
        payload: dict,
    ) -> Operation:
        row = Operation(
            id=new_id("op"),
            kind=kind,
            actor_id=actor_id,
            subject_id=subject_id,
            state=OperationState.proposed.value,
            payload=payload,
        )
        self._session.add(row)
        await self._session.flush()
        return row

    async def instance_available(self, connector: ChannelConnector) -> bool:
        return await self._instance_blocker(connector) is None

    async def _instance_blocker(self, connector: ChannelConnector) -> Blocker | None:
        """把实例停用提交与在途投递按同一个事务锁排序。"""
        stopped = Blocker("connection_changed", "当前连接已停止服务，请刷新连接设置")
        if getattr(connector, "_ling_runtime_active", True) is False:
            return stopped
        key = getattr(connector, "_ling_instance_key", None)
        if key is None:
            return None
        from ling.infra.models import DEFAULT_INSTANCE_ID, ConnectorConfigHead, ConnectorInstance

        scope, instance_id = key
        if self._session.bind.dialect.name == "postgresql":
            acquired = await self._session.scalar(
                text("SELECT pg_try_advisory_xact_lock_shared(hashtext(:k))"),
                {"k": f"connector:{scope}:{instance_id}"},
            )
            if not acquired:
                return Blocker("connection_changed", "连接配置正在切换，请稍后核对实例状态")
        row = await self._session.get(
            ConnectorInstance, (scope, instance_id), populate_existing=True,
        )
        if row is None and instance_id != DEFAULT_INSTANCE_ID:
            return Blocker("instance_missing", "未找到原连接实例")
        if row and row.deleted_at is not None:
            return Blocker("instance_missing", "原连接实例已删除")
        if row and not row.enabled:
            return Blocker("instance_disabled", "原连接实例已停用")
        head = await self._session.get(
            ConnectorConfigHead, (scope, instance_id), populate_existing=True,
        )
        if head is not None and head.candidate_revision_id:
            return Blocker("connection_changed", "新连接配置尚未完成切换")
        expected = getattr(connector, "_ling_config_generation", None)
        if expected is not None and expected != (head.generation if head is not None else 0):
            return Blocker("connection_changed", "原连接配置已变更，请核对当前实例")
        return stopped if getattr(connector, "_ling_runtime_active", True) is False else None

    async def deliver(
        self,
        *,
        connector: ChannelConnector,
        message: OutboundMessage,
        actor_id: str,
        subject_id: str | None,
        require_proactive: bool = False,
        manual_send: bool = False,
        payload_extra: dict | None = None,
        # 段级幂等：`(plan_id, part_ordinal)` 唯一确定"这一条逻辑回复的第几段"。
        # 两个都给了才启用；只给一个（或都不给）等于"这一次没有计划身份"，
        # 退化成老行为（每次都发）——调用方必须自己保证这是有意的。
        plan_id: str | None = None,
        part_ordinal: int | None = None,
    ) -> DeliveryOutcome[DeliveryReceiptRow]:
        blocked = await self._instance_blocker(connector)
        if blocked is None:
            caps = connector.capabilities()
            blocked = delivery_problem(
                connector, caps=caps, is_group=message.is_group, proactive=require_proactive,
            )
        if blocked:
            return await self._unsupported(
                message, actor_id, subject_id, blocked.message, error_code=blocked.code,
                channel=connector.connector_id, owner_only=manual_send,
            )
        # 拍一拍是**渠道动作**，不是"正文的一个属性"。渠道做不到时必须整条拒绝，
        # 不能"把正文发出去、拍一拍静默丢掉"——那会留下最糟的一种记录：
        # 回执说已送达，用户却没被拍到，而本地没有任何一行说它没发生。
        #
        # 判据用连接器**显式声明**的 `supports_poke`（默认 False，"未知即不可用"）。
        # 详见 `contracts/v1.py` 该字段的注释：它的默认值刻意不是 True。
        #
        # ## @ 与引用的能力位**尚不存在**——这里是"不知道"，不是"不需要"
        #
        # `CapabilityDescriptor` 目前只有 `supports_poke` / `supports_recall`，
        # **没有** `supports_mention` / `supports_quote`。所以 `mentions` 与
        # `reply_to` 这两项**无法在此闸校验**：写了闸也是 `getattr` 一个不存在的
        # 属性、拿一个自己编的默认值去判——那正是本文件上方记录的
        # `_supports_poke` 恒为 True 那类假防线。
        #
        # 因此这里**故意不加** @/引用的闸，并把缺口写在这里，而不是假装它们被
        # 覆盖了。要补需要先做独立的契约变更任务：在 `contracts/v1.py` 加
        # `supports_mention` / `supports_quote`，由四个连接器显式声明，
        # 并重导 `scripts/export_contracts.py` 的 schema（有守卫测试
        # `test_exported_schemas_match_source` 会卡住）。
        #
        # 在此之前，@/引用的"渠道不支持"只会表现为平台侧静默无效或丢段。
        if (message.poke_targets or any(isinstance(action, PokeAction) for action in message.actions)) and not caps.supports_poke:
            return await self._unsupported(
                message, actor_id, subject_id, "该渠道不支持拍一拍"
            )
        if any(isinstance(action, EmojiLikeAction) for action in message.actions) and not caps.supports_emoji_like_in(
            is_group=message.is_group,
        ):
            return await self._unsupported(
                message, actor_id, subject_id, "当前会话不支持贴表情回应",
                channel=connector.connector_id, owner_only=manual_send,
            )
        # 媒体能力必须单独挡。不挡的话会出现最糟的一种"成功"：
        # 文字发出去、图被静默丢弃、回执照样拿到——本地记成已送达，
        # 用户却什么都没看到。宁可在发送前就拒绝。
        #
        # **按类型逐个判断**，不再只看一个 `supports_media` 位。一个渠道能发
        # 图片不代表能发语音：过去用一个 bit 时，发语音的请求在只支持图片的
        # 渠道上会被放行，然后静默变成"只发了文字"或"发了一张图"。
        #
        # 兼容性：`media_refs`（legacy）经 `iter_outbound_attachments()` 一律
        # 被当作 image，而 `media_supported(image)` 在旧声明
        # `supports_media=True` 下返回 True——所以旧行为**完全等价**
        # （旧渠道 + 旧 refs → 一律放行，与改动前一致）。
        unsupported = [
            attachment.kind.value
            for attachment in iter_outbound_attachments(message)
            if not caps.media_supported(attachment.modality)
        ]
        if unsupported:
            return await self._unsupported(
                message,
                actor_id,
                subject_id,
                "渠道不支持发送媒体"
                f"（{len(unsupported)} 个未发送：{'、'.join(sorted(set(unsupported)))}）",
            )
        # 文本超限：**这里只做防御性拦截，不做切分**。
        #
        # 切分属于规划层（`chunking.plan_parts`），因为它必须知道"这一段属于
        # 同一条回复的第几段"，并且要在**同一个 reply_plan 下**逐段确认回执。
        # 在 `deliver` 里偷偷切成多条，会绕过 `plan_parts` 的防刷屏上限
        # （`MAX_PARTS_PRIVATE`），还会让一条 operation 变成多条却没有计划记录。
        #
        # 所以走到这里说明**上游规划有 bug**（没按渠道上限切，或新增的调用路径
        # 直接投递未切分的文本）。错误码用 `internal` 而不是
        # `unsupported_capability`：后者会被读成"这个渠道不支持长文本"，
        # 而事实是"我们本该切好再发"。
        #
        # 反过来说，**不能**在这里静默截断：截断会让用户只看到半句话，
        # 本地却记成已送达。
        if len(message.text) > caps.max_text_length:
            detail = (
                f"文本超出渠道上限（{len(message.text)} > {caps.max_text_length}）："
                "上游规划未按渠道上限切分（应先用 chunking.plan_parts 切段再投递）"
            )
            return await self._unsupported(
                message, actor_id, subject_id, detail, error_code=ErrorCode.internal
            )

        # 对账用：**内容摘要而不是正文**。没有平台 id 的投递只能靠"平台历史
        # 里有没有同文消息"作证据，但把正文抄进 operations 等于给内容开第二份
        # 副本；摘要能比对、不能还原。
        #
        # ## 正文为空时**不写这个键**（§17.5「禁止空 text_digest 匹配所有语音」）
        #
        # `delivery_text_digest` 对空串/纯空白恒定返回同一个常量
        # （`sha256:e3b0c442…`，空输入的 sha256）。语音消息的 `text=""` 会让每条
        # 语音 operation 都带上它，于是"摘要"不再是区分两个正文的证据，而是一张
        # 万能通行证：`connectors/onebot/connector.py::_scan_history` 用
        # `delivery_text_digest(parsed.text) != digest` 逐条比对，任何一条正文为空
        # （或归一化后为空）的历史消息都会命中，`hits` 里就装进了别人的 message_id
        # ——对账把"某条别人的空消息"认成"我这条语音送到了"。
        #
        # 这是**唯一**会静默错的方向：失败有声音，认错没有。所以正文为空时宁可不写。
        # 缺键后 `reconcile()` 里 `payload.get("text_digest")` 是 `None`，
        # `_scan_history` 走 `if not window_ref or not digest: return
        # _HistoryScan(ok=False)`——"没有证据"，不是"否证"，那条 operation 保持
        # `uncertain` 等更好的证据（平台 message_id / 回显 / 真实媒体证据）。
        #
        # ## 为什么是"缺键"而不是写 `None`
        #
        # 两种写法在**消费者**眼里等价（`.get()` 都得到 `None`，都走 `ok=False`），
        # 但对**存量数据**不等价：修复前写下的语音 operation 里躺着那个常量，
        # 写成 `None` 会让"空摘要"这个缺陷在库里有两种表示（常量 / `None`），
        # 以后任何按 `"text_digest" in payload` 分流的代码都要同时认两种。缺键
        # 则是存量旧行（本就没有这个键）与新语音行**同一种表示**，读侧不用分叉。
        # 它也保住了"键存在 ⇒ 摘要确实是某一非空正文的摘要"这条不变式。
        #
        # 纯文本（正文非空）**逐字节不变**：仍是 `delivery_text_digest(text)`。
        payload: dict = {
            "channel": connector.connector_id,
            "instance": connector.instance_id,
            "window_ref": message.window_ref,
            "chars": len(message.text),
            "is_group": message.is_group,
            # 记录**意图**：这条 operation 本应带几个媒体。
            # 事后对账时才能区分"压根没想发媒体"和"想发但失败了"。
            #
            # `media_count` 必须按**类型化附件也算进去**来数：语音走的是
            # `attachments`（`speech_delivery.build_message`），不进 legacy
            # `media_refs`。只数 `media_refs` 的话，一条语音 operation 会记成
            # `media_count=0`——"压根没想发媒体"——正好把语音那段丢掉的意图
            # 反过来写在记录里。
            "media_count": len(iter_outbound_attachments(message)),
            "media_refs": [
                "inline:<omitted>" if ref.startswith(("base64://", "data:")) else ref
                for ref in message.media_refs
            ],
            # 分段信息：一条逻辑回复可能拆成多段，每段一个 operation。
            # 事后能回答"这条回复发全了吗"。
            "reply_plan": plan_id,
            "part_ordinal": part_ordinal,
        }
        digest = delivery_text_digest(message.text)
        if digest != delivery_text_digest(""):
            payload["text_digest"] = digest
        payload.update(dict(payload_extra or {}))
        onebot = connector.connector_id == "onebot" and getattr(connector, "_ling_instance_key", None)
        if onebot:
            from ling.capabilities.onebot_ipc_effects import bind_attempt
            from ling.infra.onebot_identity import account_digest as _account_digest

            voice_source = getattr(connector, "group_voice_source", None)
            if message.is_group and message.attachments and voice_source:
                payload.update(source="attention.tick", attention_source_id=voice_source)
            payload["target_instance_id"] = onebot[1]
            if account := getattr(connector, "configured_account_id", None):
                payload["onebot_account"] = _account_digest(account)
                bind_attempt(connector, message, actor_id, subject_id, payload)
        if message.actions:
            payload["actions"] = [action.model_dump(mode="json") for action in message.actions]
        # **段级幂等的闸门放在能力校验之后、建 operation 之前。**
        #
        # 为什么必须在建 operation 之前：重投（OneBot 超时重发 / 事件认领被
        # 释放）会重新规划一遍分段。`plan_id` 由 turn 派生、段序号稳定，所以
        # 同一个 `(plan_id, ordinal)` 就是同一个位置。能否复用回执还要看目标与内容。查这个键可知：
        #   - succeeded → 已经真的发出去过 → **跳过**（重投不许重发第 1 段）
        #   - uncertain → 可能发出去了 → **不重发**，交给对账（`reconcile`）
        #   - failed    → 明确没发出去 → 可以再发
        #   - 其它（running/proposed）= 正在发/上次发到一半 → 当 uncertain
        #
        # 为什么必须在能力校验**之后**：渠道不支持 / 文本超限这类"根本没打算
        # 发"的情况，不该在幂等表里留下一个"这一段可能发过了"的记录——
        # 那会让以后每一次重投都跳过它（而且是静默的）。
        claim: IdempotencyKey | None = None
        if plan_id is not None and part_ordinal is not None:
            claim, claimed = await self._claim_part(plan_id, part_ordinal)
            if not claimed:
                existing = await self._replay_outcome(claim, payload, actor_id, subject_id)
                if existing is not None:
                    if existing.delivered and self._before_send is not None and not await self._before_send():
                        return DeliveryOutcome(
                            operation_id=existing.operation_id, state=OperationState.cancelled, receipt=None,
                            detail="回复依据已失效，不沿用上次投递结果", skipped=True,
                        )
                    return existing

        operation = await self.create_operation(
            kind="delivery",
            actor_id=actor_id,
            subject_id=subject_id,
            payload=payload,
        )
        operation.state = OperationState.running.value
        await self._session.flush()
        if claim is not None:
            # 抢占行要**立刻**记下它对应哪条 operation：重投/对账都要靠
            # `result_ref` 找回上一段的状态。行本身在 `_claim_part` 里已 flush。
            claim.result_ref = operation.id
            await self._session.flush()

        # 把本地 operation ID 替进 message，保证 connector 拿到的
        # ``operation_id`` 与刚建的 operation 行是同一个 ID——回执里的
        # ``operation_id`` 和日志都靠它回到本地记录。
        #
        # 它**不是平台侧幂等键**：onebot / qqbot / qq 的 ``send`` 都不把这个值
        # 放进出站 payload（qq 只拿它拼本地 ``receipt_id``），平台看不到它，
        # 也就不能按它去重或对账。真正的平台凭据是回执里的
        # ``platform_message_id``；这里的 replace 只解决本地关联。
        # 手动发送和主动提醒分别有自己的授权。自动回复（含轻互动、语音、
        # 表情和对账续发）统一在完成排队、生成和段认领后核对当前授权。
        if message.is_group and not manual_send and not require_proactive:
            from ling.settings.service import published_group_reply_delivery_enabled

            if not await published_group_reply_delivery_enabled(self._session):
                operation.state = OperationState.cancelled.value
                operation.error_code = ErrorCode.forbidden.value
                operation.detail = "群聊回复投递已关闭"
                await self._session.flush()
                return DeliveryOutcome(
                    operation_id=operation.id, state=OperationState.cancelled,
                    receipt=None, detail=operation.detail,
                )

        # Reauthorize each actual emission, including audio prepared after the
        # reply was chosen. A denied part has no platform receipt.
        if self._before_send is not None and not await self._before_send():
            operation.state = OperationState.cancelled.value
            operation.error_code = ErrorCode.forbidden.value
            operation.detail = "本次投递依据已失效"
            await self._session.flush()
            return DeliveryOutcome(
                operation_id=operation.id, state=OperationState.cancelled, receipt=None, detail=operation.detail,
            )

        def record_delivery(code: str = "", retryable: bool | None = None) -> None:
            result = {OperationState.succeeded.value: "succeeded",
                      OperationState.uncertain.value: "unknown"}.get(operation.state, "failed")
            diag.record(
                "platform", "manual_send" if manual_send else "delivery", result,
                stage="receipt", code=code, call_id=operation.id, is_group=message.is_group,
                retryable=retryable,
                instance_id=getattr(connector, "instance_id", None), owner_only=manual_send,
            )

        outbound = replace(message, operation_id=operation.id)

        try:
            if onebot:
                from ling.capabilities.onebot_ipc_effects import deliver

                with diag.scope(owner_only=manual_send):
                    receipt = await deliver(connector, outbound, actor_id, subject_id, payload)
            else:
                send_reserved = getattr(connector, "send_with_reservation", None)
                if connector.connector_id == "qqbot" and callable(send_reserved):
                    async def reserve_slot(key: str) -> bool:
                        reserved = await self._session.scalar(
                            insert(IdempotencyKey).values(
                                id=new_id("idem"), scope="qqbot.passive", key=key, result_ref=operation.id,
                            ).on_conflict_do_nothing(index_elements=["scope", "key"]).returning(IdempotencyKey.id)
                        )
                        return reserved is not None

                    with diag.scope(owner_only=manual_send):
                        receipt = await send_reserved(outbound, reserve_slot)
                else:
                    with diag.scope(owner_only=manual_send):
                        receipt = await connector.send(outbound)
        except ChannelError as exc:
            state = (
                OperationState.uncertain
                if exc.kind is ChannelErrorKind.uncertain
                else OperationState.failed
            )
            operation.state = state.value
            operation.detail = exc.message
            reason = exc.reason if diag.reason_text(exc.reason) else exc.kind.value
            retryable = state is OperationState.failed and exc.retriable
            operation.error_code = reason
            operation.payload = {**operation.payload, "retryable": retryable}
            await self._session.flush()
            row = DeliveryReceiptRow(
                id=new_id("rcpt"),
                operation_id=operation.id,
                channel=connector.connector_id,
                state=DeliveryState.uncertain.value
                if state is OperationState.uncertain
                else DeliveryState.failed.value,
                detail=exc.message,
                observed_at=utcnow(),
            )
            self._session.add(row)
            await self._session.flush()
            record_delivery(reason, retryable)
            return DeliveryOutcome(
                operation_id=operation.id, state=state, receipt=row, detail=exc.message,
                reason_code=reason,
            )

        # 只有确认送达/已发送才算成功
        if receipt.state in {DeliveryState.sent, DeliveryState.delivered}:
            operation.state = OperationState.succeeded.value
        elif receipt.state is DeliveryState.uncertain:
            operation.state = OperationState.uncertain.value
        else:
            operation.state = OperationState.failed.value
        operation.detail = receipt.detail
        if operation.state == OperationState.uncertain.value:
            operation.error_code = ChannelErrorKind.uncertain.value
        elif operation.state == OperationState.failed.value:
            operation.error_code = receipt.state.value
        _record_actions(operation, receipt)
        row = DeliveryReceiptRow(
            id=new_id("rcpt"),
            operation_id=operation.id,
            channel=connector.connector_id,
            state=receipt.state.value,
            platform_message_id=receipt.platform_message_id,
            detail=receipt.detail,
            observed_at=utcnow(),
        )
        self._session.add(row)
        await self._session.flush()
        record_delivery(receipt.state.value)
        return DeliveryOutcome(
            operation_id=operation.id,
            state=OperationState(operation.state),
            receipt=row,
            detail=receipt.detail or "",
            reason_code=operation.error_code,
        )

    # ------------------------------------------------------------ 段级幂等

    async def _claim_part(
        self, plan_id: str, ordinal: int
    ) -> tuple[IdempotencyKey | None, bool]:
        """抢占"这一条回复的第 N 段"。返回 `(抢占行, 是否本次抢到)`。

        用现成的 `idempotency_keys` 表（`(scope, key)` 唯一），**不建新表**；
        它是 MaiBot `OutboundTracker.begin_tracking` 的持久化版本
        （那是内存态、TTL 30 分钟、重启即失，见调研 §3.3）。
        """
        key = f"{plan_id}:{ordinal}"
        existing = (
            await self._session.execute(
                select(IdempotencyKey).where(
                    IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == key
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing, False
        row = IdempotencyKey(id=new_id("idem"), scope=PART_SCOPE, key=key)
        try:
            # SAVEPOINT：并发下另一个 worker 可能刚好抢先插入了同一个键。
            # 唯一约束一炸就把这一次插入单独回滚，不能把外层事务整体标脏。
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError:
            existing = (
                await self._session.execute(
                    select(IdempotencyKey).where(
                        IdempotencyKey.scope == PART_SCOPE, IdempotencyKey.key == key
                    )
                )
            ).scalar_one_or_none()
            return existing, False
        return row, True

    async def _replay_outcome(
        self, claim: IdempotencyKey | None, requested: dict, actor_id: str, subject_id: str | None,
    ) -> DeliveryOutcome[DeliveryReceiptRow] | None:
        """重投时看**上一段**发生了什么。返回 None 表示"可以再发"。"""
        operation: Operation | None = None
        retry = False
        if claim is not None and claim.result_ref:
            previous = claim.result_ref
            operation = await self._session.get(Operation, previous, populate_existing=True)
            if operation is not None and operation.state == OperationState.failed.value:
                # The owner of this failed attempt can change while we wait.
                # Keep the lock through the replacement attempt and its receipt.
                locked = await self._session.get(
                    IdempotencyKey, claim.id, with_for_update=True, populate_existing=True,
                )
                retry = locked is not None and locked.result_ref == previous
                if not retry:
                    operation = (
                        await self._session.get(Operation, locked.result_ref, populate_existing=True)
                        if locked and locked.result_ref else None
                    )
        if operation is None:
            # 抢占行存在、但找不到它对应的 operation：上一次在
            # "抢占成功、建 operation 之前"中断了。发没发出去无法确认，
            # 只能按 uncertain 处理——**绝不重发**（重发就是重复消息）。
            return DeliveryOutcome(
                operation_id=(claim.result_ref or "") if claim else "",
                state=OperationState.uncertain,
                receipt=None,
                detail="上一次投递在记录 operation 之前中断，结果未知（不重发，等对账）",
                skipped=True,
            )
        try:
            state = OperationState(operation.state)
        except ValueError:  # pragma: no cover - 库里出现了未知状态
            state = OperationState.uncertain
        if state is OperationState.failed and retry and not operation.payload.get("delivered_actions"):
            # 纯动作组合可以部分执行。只有整段都没发出去，才能重用这个段号。
            return None
        last = await self._latest_receipt(operation.id)
        if state in (OperationState.cancelled, OperationState.failed):
            return DeliveryOutcome(
                operation_id=operation.id, state=state, receipt=last,
                detail=operation.detail or "本段已有投递结果", skipped=True, reason_code=operation.error_code,
            )
        if state is OperationState.succeeded:
            if not last or last.state not in (DeliveryState.sent.value, DeliveryState.delivered.value):
                return DeliveryOutcome(
                    operation_id=operation.id, state=OperationState.uncertain, receipt=None,
                    detail="找不到能证明本段已送达的回执，等待核对", skipped=True,
                )
            if not _same_reply(operation, requested, actor_id, subject_id):
                # The ordinal is occupied. Neither resend nor transfer the old receipt.
                return DeliveryOutcome(
                    operation_id=operation.id, state=OperationState.cancelled, receipt=None,
                    detail="已确认的投递属于另一条回复，本次不续发", skipped=True,
                )
            return DeliveryOutcome(
                operation_id=operation.id,
                state=state,
                receipt=last,
                detail="这一段上一次已送达，跳过（重投不重发已发段）",
                skipped=True,
            )
        # proposed / running / uncertain：都不能重发。running 尤其危险——
        # 那可能是另一个 worker 正在发，重发就是两条。
        return DeliveryOutcome(
            operation_id=operation.id,
            state=OperationState.uncertain,
            receipt=last,
            detail="这一段上一次结果未知（运行中/不确定），不重发，交给对账",
            skipped=True,
            reason_code=operation.error_code,
        )

    async def final_refusal(self, outcome: DeliveryOutcome[DeliveryReceiptRow]) -> bool:
        """The IPC claim distinguishes a refusal from a block before any write."""
        if outcome.state != OperationState.failed:
            return False
        operation = await self._session.get(Operation, outcome.operation_id)
        if not operation or not operation.payload.get("onebot_binding"):
            return False
        from ling.capabilities.onebot_ipc_effects import matching_attempt

        attempt = await matching_attempt(self._session, operation)
        return bool(attempt and attempt.state == "refused")

    async def _latest_receipt(self, operation_id: str) -> DeliveryReceiptRow | None:
        return (
            await self._session.execute(
                select(DeliveryReceiptRow)
                .where(DeliveryReceiptRow.operation_id == operation_id)
                .order_by(DeliveryReceiptRow.observed_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    # ------------------------------------------------------------ 对账

    async def _try_reconcile(self, operation_id: str) -> bool:
        # 即时查证归调用者事务所有。定时任务只在认领的短事务内持有这把锁，
        # 提交后由原操作上的到期时间接替，两个入口都不能抢走在途查询。
        return bool(await self._session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"delivery:reconcile:{operation_id}"},
        ))

    async def record_reconcile_error(
        self, operation_id: str, code: str | None, *,
        revision: datetime | None = None, lookup: ReceiptClaim | None = None,
    ) -> str | None:
        """只为仍对应本次认领的失败退避。取消或结算回滚只释放认领。"""
        if lookup is None and not await self._try_reconcile(operation_id):
            return None
        operation = await self._session.get(
            Operation, operation_id, with_for_update={"skip_locked": True}, populate_existing=True,
        )
        if operation is None or operation.kind != "delivery":
            return None
        if lookup is not None:
            if not _release_lookup(operation, lookup):
                return operation.state
            revision = lookup.revision
        if revision is not None and operation.updated_at != revision:
            return operation.state
        now = utcnow()
        if (code is not None and operation.state == OperationState.uncertain.value
                and reconcile_due(operation.payload, now=now)):
            _record_reconcile_attempt(operation, now=now, error=code)
        return operation.state

    async def reconcile(self, connector: ChannelConnector, operation_id: str) -> DeliveryOutcome[DeliveryReceiptRow]:
        """对账不确定投递：查平台真实状态，**不重发**。

        收敛规则（`docs/OUTBOUND-DELIVERY-RESEARCH.md` §5 P0-2）：

        - 查到 → ``succeeded``（delivered）
        - 仍不确定 → **保持** ``uncertain``，累加 `reconcile_attempts`、
          写下一次可重试时间（指数退避）；**绝不因为"查不到"就判失败或重发**
        - 超过 `RECONCILE_MAX_AGE_SECONDS`（或次数上限）仍未收敛 →
          标 ``reconcile_expired``（**状态仍是 uncertain**）。这是"我们永远
          不知道了"，不是"没发出去"：改成 failed 会让上游误判成可重发。
        - 平台给出**两个独立否证**（连接器只在那种情况下给 ``failed``）→
          ``failed``。此时仍然**不重发**（重发由调用方明确决定）。
        """
        lookup = await self.prepare_reconcile(connector, operation_id)
        if isinstance(lookup, DeliveryOutcome):
            return lookup
        return await self.finish_reconcile(connector, lookup, await lookup.fetch(connector))

    async def prepare_reconcile(
        self, connector: ChannelConnector, operation_id: str, *, revision: datetime | None = None,
    ) -> ReceiptLookup | DeliveryOutcome[DeliveryReceiptRow]:
        """定时扫描携带发现时的修订。显式即时查询仍可主动查证已有回执。"""
        if not await self._try_reconcile(operation_id):
            return _skipped_lookup(operation_id)
        operation = await self._session.get(
            Operation, operation_id, populate_existing=True,
            with_for_update={"skip_locked": True} if revision is not None else None,
        )
        if operation is None:
            if revision is not None:
                return _skipped_lookup(operation_id)
            raise KeyError(f"operation 不存在: {operation_id}")
        payload = dict(operation.payload or {})
        if operation.kind != "delivery" or _in_future(payload.get("reconcile_claim_until"), utcnow()):
            return _skipped_lookup(operation_id)
        if revision is not None and (
            operation.updated_at != revision or operation.state != OperationState.uncertain.value
            or not reconcile_due(payload)
        ):
            return _skipped_lookup(operation_id)
        last = await self._latest_receipt(operation_id)
        onebot = connector.connector_id == "onebot" and getattr(connector, "_ling_instance_key", None)
        saved = None
        if onebot:
            from ling.capabilities.onebot_ipc_effects import (
                can_query,
                confirmed_receipt,
                matching_attempt,
            )

            if not can_query(connector, payload):
                # 旧记录可能没有账号摘要。不能跨账号查询，也不能反复占用每一批。
                # 本轮没有平台回执，保留上一次的证据。
                if operation.state == OperationState.uncertain.value:
                    _record_reconcile_attempt(operation, now=datetime.now(UTC))
                    await self._session.flush()
                return DeliveryOutcome(operation.id, OperationState.uncertain, last, "原投递账号或窗口无法核对")
            attempt = await matching_attempt(self._session, operation)
            saved = confirmed_receipt(attempt)
        if payload.get("reconciled") and operation.state in {"succeeded", "failed"}:
            if (last is None or last.channel != connector.connector_id
                    or payload.get("instance") not in (None, getattr(connector, "instance_id", None))):
                return _skipped_lookup(operation_id)
            return DeliveryOutcome(operation_id, OperationState(operation.state), last, "原投递已核对", skipped=True)
        request = ReceiptQuery(
            operation_id=operation_id,
            platform_message_id=last.platform_message_id if last else None,
            # 没有平台 id 时的兜底证据：会话 + 内容摘要 + 发出时间。
            window_ref=payload.get("window_ref"),
            text_digest=payload.get("text_digest"),
            sent_at=operation.created_at,
            # 发往群聊还是私聊：**这里手上有权威数据，不要让它去推断**。
            # 这个值是发送时写进 payload 的（`:217` 正常投递、`:498`
            # 超时续发的 `delivery.pending` 也会写），来自
            # `OutboundMessage.is_group`——是显式的业务语义。
            #
            # 为什么必须传：不传的话连接器只能从 `window_ref` 里找
            # `":group:"` 反推。字符串是拼接出来的约定，不是受约束的
            # 类型，会误判（见 `ports/channel.py:167` 起的契约说明）。
            # 而查历史接口选错就直接查不到 → 那条消息永远停在
            # `uncertain`，用户看到的是"发出去了但一直不确定"。
            #
            # **绝不写成 `bool(payload.get("is_group"))`**：
            # `bool(None)` 是 `False`，会把这个字段上线前发出的旧
            # operation（payload 里没这个 key）全部当成"确认私聊"，
            # 反而把误判方向固定死。`None` 的语义是"调用方不知道，
            # 请连接器退回自己的推断"——这正是旧数据该走的路。
            # 见 `ports/channel.py` 里 `is_group` 的三态说明，以及
            # 该字段下方「为什么不是 `bool = False`」一节。
            is_group=payload.get("is_group"),
        )
        until = None
        if revision is not None:
            until = utcnow() + timedelta(seconds=2 * _QUERY_SECONDS)
            operation.payload = {**payload, "reconcile_claim_until": until.isoformat()}
            await self._session.flush()
        return ReceiptLookup(request, operation.updated_at, last.id if last else None, saved, until)

    async def finish_reconcile(
        self, connector: ChannelConnector, lookup: ReceiptClaim, receipt: DeliveryReceipt,
    ) -> DeliveryOutcome[DeliveryReceiptRow]:
        """在结算事务内重查原操作及上一次凭据。迟到的结果不能覆盖更新的事实。"""
        operation_id = lookup.request.operation_id
        operation = await self._session.get(Operation, operation_id, with_for_update=True, populate_existing=True)
        if operation is None or not _release_lookup(operation, lookup):
            return _skipped_lookup(operation_id)
        if (operation.updated_at != lookup.revision or operation.kind != "delivery"
                or (lookup.claim_until is not None and (
                    utcnow() >= lookup.claim_until or operation.state != OperationState.uncertain.value
                ))):
            return _skipped_lookup(operation_id)
        last = await self._latest_receipt(operation_id)
        if (last.id if last else None) != lookup.previous_id:
            return _skipped_lookup(operation_id)
        if connector.connector_id == "onebot" and getattr(connector, "_ling_instance_key", None):
            from ling.capabilities.onebot_ipc_effects import (
                can_query,
                check_evidence,
                confirmed_receipt,
                matching_attempt,
            )

            if not can_query(connector, operation.payload):
                return _skipped_lookup(operation_id)
            attempt = await matching_attempt(self._session, operation)
            if lookup.saved is not None and confirmed_receipt(attempt) != lookup.saved:
                return _skipped_lookup(operation_id)
            receipt = await check_evidence(
                self._session, operation, receipt, last, attempt=attempt, from_claim=lookup.saved is not None,
            )
        now = datetime.now(UTC)
        if receipt.state in {DeliveryState.sent, DeliveryState.delivered}:
            operation.state = OperationState.succeeded.value
        elif receipt.state is DeliveryState.uncertain:
            operation.state = OperationState.uncertain.value
        else:
            operation.state = OperationState.failed.value
        _record_reconcile_attempt(operation, now=now)
        _record_actions(operation, receipt)
        if operation.state != OperationState.uncertain.value:
            operation.error_code = None if operation.state == OperationState.succeeded.value else receipt.state.value
            operation.detail = receipt.detail
        row = DeliveryReceiptRow(
            id=new_id("rcpt"),
            operation_id=operation_id,
            channel=connector.connector_id,
            state=receipt.state.value,
            platform_message_id=receipt.platform_message_id,
            detail=f"对账: {receipt.detail or ''}".strip(),
            observed_at=now,
        )
        self._session.add(row)
        await self._session.flush()
        diag.record(
            "platform", "reconcile",
            {OperationState.succeeded.value: "recovered", OperationState.uncertain.value: "unknown"}
            .get(operation.state, "failed"),
            stage="receipt", code=receipt.state.value, call_id=operation_id,
            instance_id=getattr(connector, "instance_id", None),
        )
        return DeliveryOutcome(
            operation_id=operation_id,
            state=OperationState(operation.state),
            receipt=row,
            detail=receipt.detail or "",
            reason_code=operation.error_code,
        )

    async def record_pending(
        self,
        *,
        connector_id: str | None,
        actor_id: str,
        subject_id: str | None,
        window_ref: str,
        is_group: bool,
        plan_id: str,
        turn_id: str,
        reason: str,
        detail: str,
    ) -> Operation:
        """记一条"**该发但还没发**"的投递（例如生成超时）。

        为什么必须落库而不是只记日志：进程一重启，内存里"还有话没发出去"
        这件事就没了。DB 里有一条 `kind='delivery.pending'` 的行，周期对账
        任务就能把它捡起来续发（续发靠段级幂等，天然不会重复）。
        """
        return await self.create_operation(
            kind="delivery.pending",
            actor_id=actor_id,
            subject_id=subject_id,
            payload={
                "channel": connector_id,
                "window_ref": window_ref,
                "is_group": is_group,
                "reply_plan": plan_id,
                "turn_id": turn_id,
                "reason": reason,
                "detail": detail[:500],
            },
        )


    async def _unsupported(
        self,
        message: OutboundMessage,
        actor_id: str,
        subject_id: str | None,
        detail: str,
        *,
        error_code: str = ErrorCode.unsupported_capability,
        channel: str = "unknown",
        owner_only: bool = False,
    ) -> DeliveryOutcome[DeliveryReceiptRow]:
        operation = await self.create_operation(
            kind="delivery",
            actor_id=actor_id,
            subject_id=subject_id,
            payload={"window_ref": message.window_ref, "channel": channel, "executed": False},
        )
        operation.state = OperationState.failed.value
        operation.error_code = error_code
        operation.detail = detail
        unsupported = error_code == ErrorCode.unsupported_capability
        row = DeliveryReceiptRow(
            id=new_id("rcpt"),
            operation_id=operation.id,
            channel=channel,
            state=DeliveryState.unsupported.value if unsupported else DeliveryState.failed.value,
            detail=detail,
            observed_at=utcnow(),
        )
        self._session.add(row)
        await self._session.flush()
        diag.record(
            "platform", "manual_send" if owner_only else "delivery", "failed", stage="preflight",
            code=error_code, call_id=operation.id, executed=False, owner_only=owner_only,
        )
        return DeliveryOutcome(
            operation_id=operation.id,
            state=OperationState.failed,
            receipt=row,
            detail=detail,
            reason_code=error_code,
        )


def _skipped_lookup(operation_id: str) -> DeliveryOutcome[DeliveryReceiptRow]:
    return DeliveryOutcome(operation_id, OperationState.uncertain, None, "已有核对者或原投递已变化", skipped=True)


def _release_lookup(operation: Operation, lookup: ReceiptClaim) -> bool:
    if lookup.claim_until is None:
        return True
    payload = dict(operation.payload)
    if payload.pop("reconcile_claim_until", None) != lookup.claim_until.isoformat():
        return False
    operation.payload = payload
    return True


def _record_reconcile_attempt(operation: Operation, *, now: datetime, error: str | None = None) -> None:
    """未核实的投递只推迟或结束查询，始终保留 uncertain，禁止重发。"""
    payload = dict(operation.payload or {})
    attempts = int(payload.get("reconcile_attempts") or 0) + 1
    payload["reconcile_attempts"] = attempts
    payload["reconcile_at"] = now.isoformat()
    if error is None:
        payload.pop("reconcile_error", None)
    else:
        payload["reconcile_error"] = error
    payload.pop("reconcile_next_at", None)
    if operation.state != OperationState.uncertain.value:
        payload["reconciled"] = True
    elif _reconcile_expired(operation.created_at, attempts=attempts):
        payload["reconcile_expired"] = True
    else:
        delay = RECONCILE_BACKOFF_SECONDS[min(attempts - 1, len(RECONCILE_BACKOFF_SECONDS) - 1)]
        payload["reconcile_next_at"] = (now + timedelta(seconds=delay)).isoformat()
    operation.payload = payload


def reconcile_due(payload: dict, *, now: datetime | None = None) -> bool:
    """这条 uncertain operation 现在该不该再对一次账。

    依据 `payload` 里由 :meth:`DeliveryService.reconcile` 写下的
    `reconcile_next_at` / `reconcile_expired` 和在途核对租约，**不另存状态**：
    operations 表没有专门的列，而加列要迁移（迁移不在本次改动范围）。
    """
    moment = now or datetime.now(UTC)
    if payload.get("reconcile_expired"):
        return False
    return not any(_in_future(payload.get(key), moment) for key in ("reconcile_next_at", "reconcile_claim_until"))


def _in_future(value: object, moment: datetime) -> bool:
    if not value:
        return False
    try:
        due = datetime.fromisoformat(str(value))
    except ValueError:
        return False
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    return moment < due


def _reconcile_expired(created_at: datetime | None, *, attempts: int) -> bool:
    if attempts >= RECONCILE_MAX_ATTEMPTS:
        return True
    if created_at is None:
        return False
    moment = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - moment).total_seconds()
    return age >= RECONCILE_MAX_AGE_SECONDS

__all__ = ["PART_SCOPE", "DeliveryOutcome", "DeliveryService", "reconcile_due"]
