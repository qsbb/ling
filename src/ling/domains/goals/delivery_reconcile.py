"""投递对账与续发：让 `uncertain` 与"该发未发"**真的收敛**。

这一层负责两件事（都由 worker 的 `delivery.reconcile` 周期任务调用）：

1. **对账**：扫 `operations.kind='delivery' AND state='uncertain'`，
   逐条问平台（`get_msg` / `message_sent` 回显 / 历史内容比对）。
2. **续发**：扫 `kind='delivery.pending'`（生成超时之类"有正文但还没发"），
   等正文落库后按段级幂等补发——**已发段不会重发**。

## 三条不能违反的规则

- **对账失败绝不重发**。查不到 ≠ 没发出去（NapCat 的短 id 表是 5000 条
  FIFO，重启/超量/撤回都会"消息不存在"，见调研 §4.2）。所以只有连接器给出
  **两个独立否证**时才记 `failed`，而且 `failed` 也只由调用方明确决定重发。
- **不确定就保持不确定**。超过重试窗口/次数后标 `reconcile_expired`，
  状态**仍是** `uncertain`：那是"我们永远不知道了"，不是"没发出去"。
  改成 failed 会让上游误判成可重发，直接导致重复消息。
- **每次外呼之间要歇一下**。这是外呼 NapCat，一轮几十条会把本机 NapCat 打满；
  每轮有上限（`RECONCILE_BATCH`），条与条之间有间隔。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select

from ling.capabilities.delivery import (
    DeliveryService,
    group_reply_budget,
    reconcile_due,
)
from ling.contracts.v1 import OperationState, Visibility
from ling.infra.db import session_scope
from ling.infra.models import (
    ConversationAttemptSnapshot,
    DeliveryReceiptRow,
    Message,
    Operation,
    Turn,
    Window,
)
from ling.kernel.visibility import is_group_window_ref
from ling.ports.channel import ChannelError, ChannelErrorKind
from ling.ports.delivery import DeliveryOutcome, ReceiptClaim

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ling.infra.security import SecretBox
    from ling.ports.channel import ChannelConnector

    PendingAuthorization = Callable[
        [AsyncSession, str, str, str, tuple[str, ...], ChannelConnector], Awaitable[bool],
    ]

logger = logging.getLogger("ling.domains.goals.delivery_reconcile")

# 一轮最多处理多少条 uncertain（工程初值）。20 条 × 1 次外呼，最坏几十秒。
RECONCILE_BATCH = 20
# 两条对账之间的间隔（秒）。工程初值：NapCat 侧没有频控，这是自我约束。
RECONCILE_PAUSE_SECONDS = 1.0
# pending 投递的宽限期（秒）：生成超时后收尾要一点时间才把正文写进 messages，
# 太早去续发会读到"还没有正文"。工程初值。
PENDING_MIN_AGE_SECONDS = 5.0
# pending 最多等多久（秒）。超过就不再续发，只留一条可查的记录。
PENDING_MAX_AGE_SECONDS = 24 * 3600


@dataclass
class ReconcileReport:
    """这一轮对账/续发做了什么（给日志与测试断言）。"""

    scanned: int = 0
    delivered: int = 0
    still_uncertain: int = 0
    query_errors: int = 0  # 查询异常单独统计，不等同于投递失败。
    settlement_errors: int = 0
    failed: int = 0
    pending_scanned: int = 0
    resumed: int = 0
    # 逐条结果，便于测试/排查（operation_id → 结局）
    details: list[dict[str, object]] = field(default_factory=list)

    @property
    def touched(self) -> int:
        return self.scanned + self.pending_scanned


async def _pause(seconds: float) -> None:
    if seconds > 0:
        await asyncio.sleep(seconds)


async def _due_uncertain(limit: int) -> list[tuple[str, str, str, str | None, datetime]]:
    """取出到期的投递及发送时的渠道定位。"""
    rows: list[tuple[str, str, str, str | None, datetime]] = []
    async with session_scope() as session:
        # 过期投递永久保留 uncertain。按批读取，跳过退避中的记录后再计数，
        # 避免固定长度的队首全是不可查记录，后面的回执永远轮不到。
        result = await session.stream(
            select(Operation.id, Operation.payload, Operation.updated_at)
            .where(
                Operation.kind == "delivery",
                Operation.state == OperationState.uncertain.value,
                Operation.payload["reconcile_expired"].as_string().is_distinct_from("true"),
            )
            .order_by(Operation.created_at, Operation.id)
            .execution_options(yield_per=RECONCILE_BATCH)
        )
        async for operation_id, data, revision in result:
            payload = data or {}
            if not reconcile_due(payload):
                continue
            rows.append(
                (
                    operation_id,
                    str(payload.get("channel") or ""),
                    str(payload.get("window_ref") or payload.get("instance") or ""),
                    payload.get("target_instance_id"),
                    revision,
                )
            )
            if len(rows) >= limit:
                break
    return rows


async def _due_pending(limit: int) -> list[tuple[str, str, str, str, str, str | None, datetime]]:
    """取出这一轮该续发的 pending 投递。

    每项是 `(op_id, turn_id, window_ref, channel, actor_id, subject_id, deadline)`。
    """
    from ling.settings.service import published_group_reply_delivery_enabled

    rows: list[tuple[str, str, str, str, str, str | None, datetime]] = []
    group_enabled = None
    async with session_scope() as session:
        result = await session.execute(
            select(Operation)
            .where(
                Operation.kind == "delivery.pending",
                Operation.state.in_(
                    [OperationState.proposed.value, OperationState.running.value]
                ),
                # A recovered send already crossed its one-time dispatch boundary.
                (Operation.state != "running") | Operation.payload["reason"].as_string().is_distinct_from("turn_checking"),
            )
            # Move scanned entries behind the ones still waiting, including
            # disconnected targets and replies whose text is not ready yet.
            .order_by(Operation.updated_at, Operation.created_at, Operation.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        for operation in result.scalars():
            operation.updated_at = datetime.now(UTC)
            payload = operation.payload or {}
            turn_id = str(payload.get("turn_id") or "")
            window_ref = str(payload.get("window_ref") or "")
            if not turn_id or not window_ref:
                # 没有定位信息就无法续发；标出来，别让它无限被扫。
                operation.state = OperationState.failed.value
                operation.detail = "pending 投递缺少 turn_id/window_ref，无法续发"
                continue
            if is_group_window_ref(window_ref):
                if group_enabled is None:
                    group_enabled = await published_group_reply_delivery_enabled(session)
                if not group_enabled:
                    # 关闭期间就结束这笔计划，不等连接器恢复或正文落库后再补发。
                    operation.state = OperationState.cancelled.value
                    operation.detail = "群聊回复投递已关闭，取消续发"
                    continue
            rows.append(
                (
                    operation.id,
                    turn_id,
                    window_ref,
                    str(payload.get("channel") or ""),
                    str(operation.actor_id),
                    operation.subject_id,
                    operation.created_at + timedelta(seconds=PENDING_MAX_AGE_SECONDS),
                )
            )
    return rows


@dataclass(frozen=True)
class _PendingReply:
    window_id: str
    message_id: str
    attempt: int
    text: str = field(repr=False)
    max_parts: int | None
    sources: tuple[str, ...] = field(repr=False)
    group: bool
    instance: tuple[str, str] | None
    account: str | None = field(repr=False)
    passive: str | None = field(repr=False)
    push_only: bool


class _ChangedReply(Exception):
    """Do not use the pending operation to deliver another draft."""


async def _actor_reply(
    session: AsyncSession, operation_id: str, turn_id: str, box: SecretBox | None,
) -> _PendingReply | None:
    from ling.infra.reply_transcript import original_text

    op = await session.get(Operation, operation_id, populate_existing=True)
    if not op or op.state not in {"proposed", "running"} or op.payload.get("turn_id") != turn_id:
        raise _ChangedReply
    # Old operations predate binding. Only an unambiguous first attempt is compatible.
    expected = op.payload.get("reply_attempt", 1)
    turn = await session.get(Turn, turn_id, populate_existing=True)
    if (type(expected) is not int or expected < 1 or (turn and turn.attempt != expected)
            or (not turn and "reply_attempt" in op.payload)):
        raise _ChangedReply
    if op.payload.get("reason") == "turn_checking":
        from ling.infra.models import ActorEvent

        event_id = op.payload.get("reply_event_id")
        if not turn or turn.state != "completed" or not event_id or not op.payload.get("reply_message_id"):
            raise _ChangedReply
        event = await session.get(ActorEvent, event_id, populate_existing=True)
        if (not event or event.type != "turn.completed" or event.causation_id != turn_id
                or event.actor_id != op.actor_id or event.subject_id != op.subject_id
                or event.window_id != turn.window_id or (event.valid_until and event.valid_until <= datetime.now(UTC))
                or event.payload.get("message_id") != op.payload["reply_message_id"]
                or event.payload.get("attempt") != expected or event.payload.get("suppressed") is not False
                or event.payload.get("staged") is not False):
            raise _ChangedReply
    if turn and turn.state == "failed":
        raise _ChangedReply
    if turn and turn.state not in {"completed", "stopped"}:
        return None
    candidates = (await session.execute(
        select(Message, Window)
        .join(Window, Window.id == Message.window_id)
        .where(Message.turn_id == turn_id, Message.role == "actor", Message.attempt == expected)
        .execution_options(populate_existing=True).limit(2)
    )).all()
    if not candidates:
        return None
    if len(candidates) != 1:
        raise _ChangedReply
    row, window = candidates[0]
    group = window.visibility == Visibility.group_scope.value
    if (not group and window.visibility not in (Visibility.subject_private.value, Visibility.window_private.value)):
        raise _ChangedReply
    if (window.archived or window.contact_unavailable or window.actor_id != op.actor_id
            or (op.payload.get("reason") == "turn_checking"
                and (op.payload.get("instance") != list(window.trusted_instance_key or ())
                     or row.state != "completed" or row.recall_attempted_at))
            or op.payload.get("reply_window_id", window.id) != window.id
            or op.payload.get("reply_message_id", row.id) != row.id
            or op.payload.get("reply_plan") != f"plan_{turn_id}"
            or op.payload.get("is_group", group) is not group
            or group != is_group_window_ref(window.platform_reference)
            or window.platform_reference != op.payload.get("window_ref")
            or window.channel != op.payload.get("channel")
            or (not group and op.subject_id and window.subject_id != op.subject_id)
            or (turn and turn.window_id != window.id)
            or row.retracted_at or row.recalled_at or row.memory_hidden_at or row.recovery_record_only):
        raise _ChangedReply
    if not row.text or row.state not in ("completed", "stopped"):
        return None
    body = original_text(row, box)
    if not body or row.output_modality != "text":
        raise _ChangedReply
    # Standalone pending sends predate reply binding. They have neither an
    # inbound turn nor reply metadata. Never reclassify a lost reply as a push.
    push_only = bool(
        window.channel == "qqbot" and turn
        and op.payload.get("reason") != "turn_checking"
        and not {"reply_attempt", "reply_window_id", "reply_message_id", "passive_reply"}.intersection(op.payload)
        and not await session.scalar(select(Message.id).where(
            Message.window_id == window.id, Message.turn_id == turn_id, Message.role == "user",
        ).limit(1))
    )
    return _PendingReply(
        window.id, row.id, row.attempt, body, window.group_reply_max_parts,
        tuple(row.context_sources or ()), group, window.trusted_instance_key, window.platform_account_ref,
        op.payload.get("passive_reply"), push_only,
    )


def _resume_passive(
    connector: ChannelConnector, reply: _PendingReply, turn_id: str, window_ref: str, box: SecretBox | None,
    now: datetime | None,
) -> tuple[ChannelConnector, str] | None:
    resume = getattr(connector, "resume_reply", None)
    if not box or not reply.passive or not callable(resume):
        return None
    try:
        saved = json.loads(box.decrypt(reply.passive))
        if (saved["window"] != reply.window_id or saved["turn"] != turn_id
                or saved["attempt"] != reply.attempt or (now and now.timestamp() > saved["passive"]["expires"])):
            return None
        return resume(window_ref, reply.group, saved["passive"])
    except Exception:
        # A rotated key or damaged receipt cannot authorize a fresh push.
        return None


async def _still_authorized(
    session: AsyncSession, operation_id: str, turn_id: str, subject_id: str | None,
    reply: _PendingReply, connector: ChannelConnector, verify: PendingAuthorization | None,
    box: SecretBox | None, deadline: datetime, now: datetime | None,
) -> bool:
    if ((reply.instance and reply.instance != getattr(connector, "_ling_instance_key", None))
            or (reply.account and reply.account != getattr(connector, "configured_account_id", None))):
        return False
    try:
        if await _actor_reply(session, operation_id, turn_id, box) != reply:
            return False
    except _ChangedReply:
        return False
    if await session.scalar(select(Message.id).where(
        Message.window_id == reply.window_id, Message.turn_id == turn_id, Message.role == "user",
        (Message.retracted_at.is_not(None) | Message.recalled_at.is_not(None) | Message.memory_hidden_at.is_not(None)),
    ).limit(1)):
        return False
    if reply.sources and (
        verify is None or not subject_id
        or not await verify(session, reply.window_id, reply.message_id, subject_id, reply.sources, connector)
    ):
        return False
    # Resolving the connector, waiting for another segment or revalidating
    # authorization may have consumed the rest of the delivery window.
    return (now or datetime.now(UTC)) < deadline


async def _pending_group_window(
    session: AsyncSession, operation_id: str, turn_id: str, window_ref: str, connector: ChannelConnector,
    *, message_id: str, reserve: bool, authorized: Callable[[AsyncSession, Window, str], Awaitable[bool]] | None,
) -> str | None:
    """Delayed generation is still the original group turn. Recheck before every part."""
    from ling.config import get_settings
    from ling.infra.group_budget import reserve_turn
    from ling.infra.security import SecretBox
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import runtime_window_snapshot

    op = await session.get(Operation, operation_id)
    if not op or op.state not in ("proposed", "running"):
        return None
    pair = (await session.execute(select(Window, Message.attempt).join(
        Message, Message.window_id == Window.id,
    ).where(
        Message.id == message_id, Message.turn_id == turn_id, Message.role == "actor", Window.actor_id == op.actor_id,
        Message.recalled_at.is_(None), Message.retracted_at.is_(None), Message.memory_hidden_at.is_(None),
    ).order_by(Message.sequence.desc()).limit(1))).first()
    if not pair:
        return None
    window, attempt = pair
    if (window.archived or window.contact_unavailable or window.visibility != Visibility.group_scope.value
            or window.platform_reference != window_ref
            or (window.trusted_instance_key and window.trusted_instance_key != getattr(connector, "_ling_instance_key", None))
            or (window.platform_account_ref and window.platform_account_ref != getattr(connector, "configured_account_id", None))):
        return None
    snapshot = await runtime_window_snapshot(ConfigService(session, SecretBox(get_settings())), window.id)
    if not snapshot.config.dialogue.group_reply_delivery_enabled:
        return None
    original = await session.get(ConversationAttemptSnapshot, (turn_id, attempt))
    if original and (original.persona_id != snapshot.resolved.persona_id.value
                     or original.persona_revision != snapshot.persona_revision
                     or original.instance_id != snapshot.instance_id or original.instance_scope != snapshot.instance_scope):
        return None
    sources = list(await session.scalars(select(Message).where(
        Message.turn_id == turn_id, Message.role == "user", Message.window_id == window.id,
    )))
    if not sources and (original or window.trusted_instance_key):
        return None
    for source in sources:
        if (source.retracted_at or source.recalled_at or source.memory_hidden_at or source.recovery_record_only
                or authorized is None or not await authorized(session, window, source.id)):
            return None
    from ling.infra.group_routing import permitted

    if not await permitted(session, window.id, turn_id=turn_id):
        return None
    if reserve and not await reserve_turn(
        session, window.id, turn_id, limit=snapshot.config.dialogue.group_turn_budget,
        exempt=op.payload.get("group_addressed") is True, resume_plan=True,
    ):
        return None
    return window.id


async def _settle_pending(
    operation_id: str, *, ok: bool, detail: str, retry: bool = False
) -> None:
    """给 pending 投递定结局。

    ``retry=True`` 表示"这次没发全，但还值得再试一轮"——状态退回
    ``proposed``，下一轮继续（已发段由段级幂等跳过，不会重复）。
    """
    async with session_scope() as session:
        operation = await session.get(Operation, operation_id, with_for_update=True)
        if not operation or operation.state not in ("proposed", "running"):
            return
        if operation.payload.get("reason") == "turn_checking":
            if retry:
                # Do not repeat a send whose transaction may have lost its acknowledgement.
                operation.detail = detail[:500]
                return
            info = operation.payload
            turn = await session.get(Turn, info["turn_id"], with_for_update=True)
            source = await session.get(Message, info["source_id"], with_for_update=True)
            if (turn and turn.attempt == info["reply_attempt"] and turn.window_id == info["reply_window_id"]
                    and source and source.window_id == turn.window_id and source.turn_id == turn.id
                    and source.role == "user" and source.handled_as == "pending"
                    and source.handled_reason == "turn_checking" and not source.retracted_at):
                source.handled_as = "replied" if ok else "failed"
                source.handled_reason = "turn_reconciled"
        if retry:
            operation.state = OperationState.proposed.value
        else:
            operation.state = (
                OperationState.succeeded.value if ok else OperationState.failed.value
            )
        operation.detail = detail[:500]


async def _end_lookup(
    operation_id: str, revision: datetime, lookup: ReceiptClaim | None, code: str | None,
) -> str | None:
    """失败、取消或结算回滚后独立释放。数据库暂不可用时由租约到期兜底。"""
    try:
        async with session_scope() as session:
            return await DeliveryService(session).record_reconcile_error(
                operation_id, code, revision=revision, lookup=lookup,
            )
    except Exception as exc:
        logger.error("回执核对收尾失败 op=%s %s", operation_id, type(exc).__name__)
        return None


async def reconcile_deliveries(
    *,
    # 值的真实契约：一个渠道连接器（`DeliveryService.reconcile/deliver` 要的
    # 就是 `ChannelConnector`），同步返回或协程返回都可以，拿不到给 None。
    # 原来写成 `object`，等于把"它到底是什么"丢给了调用处。
    connector_for: Callable[[str], Awaitable[ChannelConnector] | ChannelConnector | None],
    connector_for_window: Callable[[str, str], Awaitable[ChannelConnector | None]] | None = None,
    connector_for_target: Callable[[str, str, str], Awaitable[ChannelConnector | None]] | None = None,
    settle_outcome: Callable[[AsyncSession, Operation, DeliveryReceiptRow], Awaitable[None]] | None = None,
    group_authorized: Callable[[AsyncSession, Window, str], Awaitable[bool]] | None = None,
    pending_authorized: PendingAuthorization | None = None,
    on_confirmed: Callable[[AsyncSession, Message], Awaitable[None]] | None = None,
    reply_box: SecretBox | None = None,
    limit: int = RECONCILE_BATCH,
    pause: Callable[[float], Awaitable[None]] | None = None,
    now: datetime | None = None,
    phase: Literal["all", "receipts", "pending"] = "all",
) -> ReconcileReport:
    """对账 + 续发各跑一轮。**任何一条失败都不影响其它条**。

    ``connector_for(channel)`` 由调用方给（worker 里按渠道构造连接器）。
    连接器不可用时保留未知状态并延后核对，不凭查询错误判定投递失败。
    """
    from ling.capabilities.chunking import plan_parts
    from ling.ports.channel import OutboundMessage

    report = ReconcileReport()
    if limit <= 0:
        return report
    sleeper = pause or _pause

    # ---------------------------------------------------------------- 1) 对账
    due = await _due_uncertain(limit) if phase != "pending" else []
    for operation_id, channel, window_ref, instance_id, revision in due:
        report.scanned += 1
        lookup_complete = False
        lookup: ReceiptClaim | None = None
        try:
            if instance_id is not None and connector_for_target is not None:
                connector = await connector_for_target(channel, window_ref, instance_id)
            else:
                connector = await _resolve(connector_for, channel, connector_for_window, window_ref)
            if connector is None:
                raise ChannelError(ChannelErrorKind.unreachable, "投递连接器暂不可用")
            async with session_scope() as session:
                plan = await DeliveryService(session).prepare_reconcile(connector, operation_id, revision=revision)
            if isinstance(plan, DeliveryOutcome):
                outcome = plan
            else:
                lookup = plan
                receipt = await plan.fetch(connector)
                lookup_complete = True
                async with session_scope() as session:
                    outcome = await DeliveryService(session).finish_reconcile(connector, lookup, receipt)
                    if (settle_outcome is not None and outcome.receipt is not None
                            and outcome.state in {OperationState.succeeded, OperationState.failed}):
                        operation = await session.get(Operation, operation_id)
                        if operation is not None:
                            await settle_outcome(session, operation, outcome.receipt)
            if outcome.skipped:
                if lookup is not None:
                    await sleeper(RECONCILE_PAUSE_SECONDS)
                continue
        except asyncio.CancelledError:
            if lookup is not None:
                await _end_lookup(operation_id, revision, lookup, None)
            raise
        except Exception as exc:  # noqa: BLE001 - 单条失败不能吞掉整轮
            if lookup_complete:
                # 已取得回执，后续业务结算或提交失败。原事务已回滚，留待下轮重新核实。
                # 此时扣掉最后一次查询额度会让真实回执永久失去落库机会。
                await _end_lookup(operation_id, revision, lookup, None)
                report.settlement_errors += 1
                report.still_uncertain += 1
                logger.error("回执结算未完成 op=%s %s", operation_id, type(exc).__name__)
                report.details.append({
                    "operation_id": operation_id, "state": OperationState.uncertain.value,
                    "error": type(exc).__name__, "code": "settlement_error",
                })
                await sleeper(RECONCILE_PAUSE_SECONDS)
                continue
            report.query_errors += 1
            code = exc.kind.value if isinstance(exc, ChannelError) else "reconcile_error"
            state = await _end_lookup(operation_id, revision, lookup, code)
            if state == OperationState.succeeded.value:
                report.delivered += 1
            elif state == OperationState.failed.value:
                report.failed += 1
            else:
                report.still_uncertain += 1
            logger.warning("回执查询异常 op=%s %s kind=%s", operation_id, type(exc).__name__, code)
            report.details.append(
                {"operation_id": operation_id, "state": state, "error": type(exc).__name__, "code": code}
            )
            await sleeper(RECONCILE_PAUSE_SECONDS)
            continue
        if outcome.state is OperationState.succeeded:
            report.delivered += 1
        elif outcome.state is OperationState.failed:
            # 连接器只在"两个独立否证"时给 failed；**仍然不重发**。
            report.failed += 1
        else:
            report.still_uncertain += 1
        report.details.append(
            {
                "operation_id": operation_id,
                "state": str(outcome.state),
                "detail": (outcome.detail or "")[:200],
            }
        )
        logger.info(
            "投递对账 op=%s → %s（%s）",
            operation_id,
            outcome.state,
            (outcome.detail or "")[:120],
        )
        await sleeper(RECONCILE_PAUSE_SECONDS)

    if phase == "receipts":
        return report

    # ---------------------------------------------------------------- 2) 续发
    for (
        operation_id,
        turn_id,
        window_ref,
        channel,
        actor_id,
        subject_id,
        deadline,
    ) in await _due_pending(limit):
        report.pending_scanned += 1
        if (now or datetime.now(UTC)) >= deadline:
            await _settle_pending(operation_id, ok=False, detail="已超过原回复的续发期限，不再投递")
            continue
        try:
            async with session_scope() as session:
                reply = await _actor_reply(session, operation_id, turn_id, reply_box)
        except _ChangedReply:
            await _settle_pending(operation_id, ok=False, detail="原回复或发送目标已变化，取消续发")
            continue
        if reply is None:
            continue
        text, group_max_parts = reply.text, reply.max_parts
        try:
            if reply.instance and connector_for_target is not None:
                connector = await connector_for_target(channel, window_ref, reply.instance[1])
            else:
                connector = await _resolve(connector_for, channel, connector_for_window, window_ref)
        except Exception as exc:
            logger.warning("续发连接暂不可用：op=%s %s", operation_id, type(exc).__name__)
            continue
        if connector is None:
            continue
        reply_to = None
        if reply.push_only:
            push = getattr(connector, "push_only", None)
            if not callable(push):
                await _settle_pending(operation_id, ok=False, detail="当前连接不支持独立推送")
                continue
            connector = push()
        elif channel == "qqbot":
            resumed = _resume_passive(connector, reply, turn_id, window_ref, reply_box, now)
            if not resumed:
                await _settle_pending(operation_id, ok=False, detail="原消息的被动回复窗口不可用，不再续发")
                continue
            connector, reply_to = resumed
        is_group = reply.group
        caps = getattr(connector, "capabilities", None)
        part_limit = None
        if callable(caps):
            with contextlib.suppress(Exception):
                part_limit = int(caps().max_text_length) or None
        plan_id = f"plan_{turn_id}"
        legacy_group_plan = False
        saved_budget = None
        private_budget = None
        async with session_scope() as session:
            planner = DeliveryService(session)
            if is_group:
                legacy_group_plan, saved_budget = await planner.original_group_plan(plan_id)
            else:
                private_budget = await planner.private_reply_budget(connector, window_ref, plan_id)
        budget = saved_budget or group_reply_budget(connector, window_ref, group_max_parts)
        parts = plan_parts(
            text, is_group=is_group, max_part_chars=part_limit, max_group_parts=budget,
            legacy_group_plan=legacy_group_plan, max_private_parts=private_budget,
        )
        async with session_scope() as session:
            marker = await session.get(Operation, operation_id, with_for_update=True)
            if not marker or marker.state not in ("proposed", "running"):
                continue
            if marker.payload.get("reason") == "turn_checking":
                if marker.state != "proposed":
                    continue
                marker.state = "running"
        sent = 0
        ok = bool(parts)
        cancelled = False
        refused = False
        sendable = parts[:budget] if is_group and not legacy_group_plan else parts
        reserved_window = None
        uncertain = False
        for index, part in enumerate(sendable, 1):
            try:
                async with session_scope() as session:
                    guard = partial(
                        _still_authorized, session, operation_id, turn_id, subject_id,
                        reply, connector, pending_authorized, reply_box, deadline, now,
                    )
                    if not await guard():
                        ok, cancelled = False, True
                        break
                    if is_group:
                        verified = await _pending_group_window(
                            session, operation_id, turn_id, window_ref, connector,
                            message_id=reply.message_id, reserve=index == 1, authorized=group_authorized,
                        )
                        if not verified or (reserved_window and verified != reserved_window):
                            ok, cancelled = False, True
                            break
                        reserved_window = verified
                    service = DeliveryService(session, before_send=guard)
                    outcome = await service.deliver(
                        connector=connector,
                        message=OutboundMessage(
                            operation_id=f"op_resume_{index}",
                            reply_to=reply_to,
                            window_ref=window_ref,
                            text=part,
                            is_group=is_group,
                        ),
                        actor_id=actor_id,
                        subject_id=subject_id,
                        payload_extra={
                            "reply_plan": plan_id,
                            "part_ordinal": index,
                            "parts_total": len(parts),
                            "group_paragraphs": is_group and not legacy_group_plan,
                            "group_max_parts": budget if is_group and not legacy_group_plan else None,
                            **({"private_max_parts": private_budget} if private_budget is not None else {}),
                            ("group_part_max_chars" if is_group else "private_part_max_chars"): part_limit,
                            "source": "delivery.reconcile",
                            "reply_message_id": reply.message_id,
                            "reply_attempt": reply.attempt,
                        },
                        plan_id=plan_id,
                        part_ordinal=index,
                    )
                    refused = await service.final_refusal(outcome) or (
                        channel == "qqbot" and outcome.reason_code in {"reply_missing", "reply_expired", "reply_exhausted"}
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "续发失败：op=%s 第 %d 段 %s", operation_id, index, type(exc).__name__
                )
                ok, uncertain = False, True
                break
            if outcome.delivered:
                # skipped 且已送达 = 这一段早就发出去了（段级幂等命中）
                sent += 1
                # 续发也要有节奏：连发 5 段同样是刷屏（与 bridge 同一个理由，
                # 只是这里不需要抖动——它本来就不是"她正在说"）。
                await sleeper(RECONCILE_PAUSE_SECONDS)
                continue
            ok = False
            cancelled = outcome.state is OperationState.cancelled
            uncertain = outcome.state is OperationState.uncertain
            break
        if reserved_window:
            from ling.infra.group_budget import settle_turn

            async with session_scope() as session:
                await settle_turn(session, reserved_window, turn_id, confirmed=sent, uncertain=uncertain)
        if sent:
            from ling.infra.reply_transcript import retain_text

            async with session_scope() as session:
                turn = await session.get(Turn, turn_id, with_for_update=True)
                if not turn or (turn.window_id == reply.window_id and turn.attempt == reply.attempt):
                    row = await session.scalar(select(Message).where(
                        Message.id == reply.message_id, Message.attempt == reply.attempt,
                        Message.window_id == reply.window_id, Message.turn_id == turn_id,
                    ).with_for_update())
                    if row and tuple(row.context_sources or ()) == reply.sources:
                        retain_text(
                            row, original=reply.text, confirmed="\n".join(parts[:sent]),
                            complete=sent == len(parts), box=reply_box,
                        )
                        if on_confirmed is not None:
                            await on_confirmed(session, row)
        if cancelled:
            await _settle_pending(
                operation_id, ok=False, detail=f"已取消续发，已确认 {sent}/{len(parts)} 段",
            )
        elif refused:
            # Do not create a new failed delivery every sweep for a permanently
            # occupied claim. A pre-write interruption can still be retried.
            await _settle_pending(
                operation_id, ok=False, detail=f"发送已被拒绝，已确认 {sent}/{len(parts)} 段",
            )
        elif ok and sent == len(parts):
            report.resumed += 1
            await _settle_pending(
                operation_id,
                ok=True,
                detail=f"续发成功：{sent}/{len(parts)} 段（段级幂等跳过已发段）",
            )
        elif ok and sent < len(parts):
            await _settle_pending(
                operation_id, ok=False,
                detail=f"达到群聊回复条数上限，已发 {sent}/{len(parts)} 段",
            )
        else:
            # 没发全：还年轻就再试一轮（已发段会被跳过）；太久了才放弃，
            # 否则这条 pending 会永远在扫、永远发不完。
            await _settle_pending(
                operation_id,
                ok=False,
                detail=f"续发未完成：{sent}/{len(parts)} 段",
                retry=(now or datetime.now(UTC)) < deadline,
            )
        await sleeper(RECONCILE_PAUSE_SECONDS)

    return report


async def _resolve(
    connector_for: Callable[[str], Awaitable[ChannelConnector] | ChannelConnector | None],
    channel: str,
    connector_for_window: Callable[[str, str], Awaitable[ChannelConnector | None]] | None = None,
    window_ref: str = "",
) -> ChannelConnector | None:
    if not channel:
        return None
    with contextlib.suppress(Exception):
        found = (connector_for_window(channel, window_ref)
                 if connector_for_window is not None else connector_for(channel))
        if hasattr(found, "__await__"):
            found = await found  # type: ignore[misc]
        return found
    return None


__all__ = [
    "PENDING_MAX_AGE_SECONDS",
    "PENDING_MIN_AGE_SECONDS",
    "RECONCILE_BATCH",
    "RECONCILE_PAUSE_SECONDS",
    "ReconcileReport",
    "reconcile_deliveries",
]
