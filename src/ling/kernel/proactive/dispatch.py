"""主动机会的真实投递。

已发布配置允许主动联系时，仍要核对目标、平台能力、免打扰和额度。
显式关闭后保留候选和草稿，配置读取失败也不会发送。

## 目标窗口怎么找

平台侧的 `window_ref`（如 `onebot-e2e:private:20002`）存在
`Window.title` 里——这是 bridge 建窗口时就定下的约定。
投递需要的是它，不是 `Window.id`。

只挑**私聊**窗口（`visibility='subject_private'`）：主动找你时往群里发
一句"在吗"是不可接受的。

## 送达判据

只有 `DeliveryOutcome.delivered` 为真才标 `sent`。`uncertain` 留给对账，
**不盲目重发**——重复发一条"在吗"比没发更糟。

## 异常也要结算（fail-closed）

回执说"失败"是一种情况，**抛异常**是另一种，而且更危险：`deliver` 抛异常
时不会把 operation 交回调用方，而异常完全可能发生在"平台已经收下这条消息"
之后（连接器断流、回执写库报错）。原来这里只把 `failed` 计数加一，机会仍留
在 `candidate`——下一轮会把它当成没发过的机会**再发一遍**，而消息发出去是
撤不回的。

所以失败路径一律**就地结算**，绝不留候选：

- `sent`：拿到真实送达回执（含"回执到了但落库失败"——平台确实收到了）
- `failed`：确定没发出去（没走到平台，或平台明确失败）
- `uncertain`：可能已经发出去了（平台被调用过、但没有回执）——等对账，不重发

每次结算都把本地 operation ID（`operation_id`）记到机会上（能拿到时）。它是
`DeliveryService` 在本机新建的 operation 行 ID，**不是平台侧幂等键**：
onebot/qqbot/qq 的 `connector.send` 只负责把消息发出去，不向平台透传
operation_id，平台也无从按它去重或对账。

## 认领、崩溃与异常边界

发送前会用 `idempotency_keys` 的唯一键认领机会，并单独提交认领状态。并发 worker
只有一个能越过该闸。认领超过 `STALE_CLAIM_SECONDS` 仍未结算时，按
`uncertain` 收敛，**不自动重发**：平台可能已经收下，但本地无法证明。

**未捕获异常的路径上，本地 operation/receipt 行仍不存在**。`deliver` 自己捕获
  `ChannelError` 并写好 `operation` + `delivery_receipts` 后正常返回，这类失败
  （含 `uncertain`）的本地行留得下；只有**逃出 `deliver` 的异常**——connector
  抛出的异常不是 `ChannelError`（没被那层 except 接住），或 `deliver` 建
  operation / 写回执时的数据库错误——才让这次投递的 `operation` /
  `delivery_receipts` 行随 SAVEPOINT 一起回滚。此时机会上的
  `delivery_operation_id` 只是**本地 operation ID 的残留**：本地查不到对应行，
  只能和同一轮那条 `logger.warning`（`operation=<id>`）对上。
  它不能用来向平台去重/对账（连接器本就不把 operation_id 透传给平台），
  也不代表现在有可用的对账：目前没有任务消费它；将来接
  `DeliveryService.reconcile()` 前，需要先把 operation 的持久化边界挪到
  SAVEPOINT 外（属 delivery 域改动，不在本轮范围）。
- **`uncertain` 不计入每日限额**（`sent_at` 只有确认送达才写）。代价是"可能已
  送达但没计数"，最多多出当轮的几次；这是有意的——宁可少算，也不把没确认的
  当成送达。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ling.domains.agenda.original_expression import invitation_need, opportunity_source
from ling.domains.delivery_keys import digest, target_fingerprint
from ling.domains.proactive.service import ShareDecision
from ling.domains.proactive.sources import (
    REASON_SCHEDULE_CONTACT,
    RECONSIDER_AT_DUE,
    optional_contact,
    private_followup,
)
from ling.infra.delivery_ledger import (
    DeliveryLedgerStore,
    PreSendAuthSnapshot,
    verify_pre_send_auth,
)
from ling.infra.models import (
    DeliveryReceiptRow,
    IdempotencyKey,
    Message,
    Operation,
    ProactiveDraftBinding,
    ProactiveOpportunity,
    Window,
    utcnow,
)
from ling.infra.proactive_quota import ProactiveQuotaReservation
from ling.infra.security import new_id
from ling.logging_setup import emit_event
from ling.ports.channel import ChannelConnector, PreSendBlocked

logger = logging.getLogger("ling.kernel.proactive.dispatch")

MAX_PER_ROUND = 3
STALE_CLAIM_SECONDS = 300
PROACTIVE_DISPATCH_SCOPE = "proactive_dispatch"
_DISPATCH_IN_PROGRESS = "v1:in_progress"
_DISPATCH_FINAL_STATES = frozenset({"sent", "rejected", "failed", "uncertain"})


@dataclass(frozen=True)
class ProactivePreSendGuardResult:
    """主动投递发送前授权快照 + 可选幂等账本检查结果。"""

    allowed: bool
    reason: str
    delivery_key: str
    ledger_claimed: bool = False


def guard_proactive_pre_send(
    *,
    opportunity_id: str,
    auth_snapshot: PreSendAuthSnapshot | None = None,
    delivery_ledger: DeliveryLedgerStore | None = None,
    now: datetime | None = None,
) -> ProactivePreSendGuardResult:
    """主动发送前 fail-closed 守卫：校验授权快照并可选认领幂等账本键。"""
    delivery_key = f"proactive:{opportunity_id}"
    try:
        snap = auth_snapshot if auth_snapshot is not None else PreSendAuthSnapshot()
        auth_ok, auth_reason = verify_pre_send_auth(snap)
    except Exception as exc:  # noqa: BLE001 - 校验异常时 fail-closed，阻断过期/未核实发送
        logger.warning(
            "主动发送前授权校验异常，阻断发送 opportunity=%s type=%s",
            opportunity_id,
            type(exc).__name__,
        )
        return ProactivePreSendGuardResult(
            allowed=False,
            reason=f"pre_send_auth_error:{type(exc).__name__}",
            delivery_key=delivery_key,
            ledger_claimed=False,
        )
    if not auth_ok:
        return ProactivePreSendGuardResult(
            allowed=False,
            reason=auth_reason,
            delivery_key=delivery_key,
            ledger_claimed=False,
        )
    if delivery_ledger is not None:
        try:
            claimed, claim_reason = delivery_ledger.begin_attempt(
                delivery_key, kind="proactive", now=now
            )
        except Exception as exc:  # noqa: BLE001 - 账本异常时 fail-closed，防止重复打扰
            logger.warning(
                "主动投递幂等账本异常，阻断发送 opportunity=%s type=%s",
                opportunity_id,
                type(exc).__name__,
            )
            return ProactivePreSendGuardResult(
                allowed=False,
                reason=f"ledger_error:{type(exc).__name__}",
                delivery_key=delivery_key,
                ledger_claimed=False,
            )
        if not claimed:
            return ProactivePreSendGuardResult(
                allowed=False,
                reason=claim_reason,
                delivery_key=delivery_key,
                ledger_claimed=False,
            )
        return ProactivePreSendGuardResult(
            allowed=True,
            reason="ok",
            delivery_key=delivery_key,
            ledger_claimed=True,
        )
    return ProactivePreSendGuardResult(
        allowed=True,
        reason="ok",
        delivery_key=delivery_key,
        ledger_claimed=False,
    )


def settle_proactive_ledger_attempt(
    delivery_ledger: DeliveryLedgerStore | None,
    *,
    opportunity_id: str,
    state: str,
    reason: str = "",
) -> None:
    """按主动投递结算状态同步更新可选幂等账本（fail-safe）。"""
    if delivery_ledger is None:
        return
    delivery_key = f"proactive:{opportunity_id}"
    try:
        if state in {"sent", "delivered"}:
            delivery_ledger.mark_sent(delivery_key)
        elif state == "uncertain":
            delivery_ledger.mark_unknown_timeout(delivery_key, reason)
        else:
            delivery_ledger.mark_failed_retryable(delivery_key, reason)
    except Exception as exc:  # noqa: BLE001 - 账本结算失败不影响数据库结算
        logger.warning(
            "主动投递幂等账本结算失败 opportunity=%s state=%s type=%s",
            opportunity_id,
            state,
            type(exc).__name__,
        )


def _local_quota_day(now: datetime, timezone_name: str | None) -> tuple[date, datetime, datetime]:
    try:
        timezone = ZoneInfo(timezone_name or "UTC")
    except ZoneInfoNotFoundError:
        timezone = ZoneInfo("UTC")
    local_day = now.astimezone(timezone).date()
    start = datetime.combine(local_day, time.min, tzinfo=timezone).astimezone(UTC)
    end = datetime.combine(local_day + timedelta(days=1), time.min, tzinfo=timezone).astimezone(UTC)
    return local_day, start, end


@asynccontextmanager
async def _short_quota_session(session: AsyncSession):
    """Yield a fresh PostgreSQL session so its transaction never spans a send."""
    if session.get_bind().dialect.name != "postgresql":
        raise RuntimeError("主动联系日额度预留需要 PostgreSQL")
    bind = session.bind
    engine = bind if isinstance(bind, AsyncEngine) else bind.engine
    async with (
        engine.connect() as connection,
        AsyncSession(bind=connection, expire_on_commit=False) as short,
        short.begin(),
    ):
        yield short


async def _lock_subject_quota(
    session: AsyncSession, *, actor_id: str, subject_id: str
) -> None:
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": "proactive-daily-quota:" + json.dumps([actor_id, subject_id])},
    )


async def _reserve_daily_quota(
    session: AsyncSession,
    *,
    actor_id: str,
    subject_id: str,
    opportunity_id: str,
    daily_limit: int,
    timezone_name: str | None,
    now: datetime | None,
) -> bool:
    async with _short_quota_session(session) as short:
        await _lock_subject_quota(short, actor_id=actor_id, subject_id=subject_id)
        reserved_at = now or utcnow()
        local_day, start, end = _local_quota_day(reserved_at, timezone_name)
        existing = await short.get(
            ProactiveQuotaReservation, opportunity_id, populate_existing=True
        )
        if existing is not None and existing.state in {"reserved", "sent", "uncertain"}:
            return True
        active_count = await short.scalar(
            select(func.count()).select_from(ProactiveQuotaReservation).where(
                ProactiveQuotaReservation.actor_id == actor_id,
                ProactiveQuotaReservation.subject_id == subject_id,
                ProactiveQuotaReservation.local_day == local_day,
                ProactiveQuotaReservation.state.in_(("reserved", "sent", "uncertain")),
            )
        )
        legacy_sent_count = await short.scalar(
            select(func.count()).select_from(ProactiveOpportunity).where(
                ProactiveOpportunity.actor_id == actor_id,
                ProactiveOpportunity.subject_id == subject_id,
                ProactiveOpportunity.sent_at >= start,
                ProactiveOpportunity.sent_at < end,
                ~select(ProactiveQuotaReservation.opportunity_id)
                .where(ProactiveQuotaReservation.opportunity_id == ProactiveOpportunity.id)
                .exists(),
            )
        )
        if int(active_count or 0) + int(legacy_sent_count or 0) >= max(0, daily_limit):
            return False
        if existing is None:
            existing = ProactiveQuotaReservation(
                opportunity_id=opportunity_id,
                actor_id=actor_id,
                subject_id=subject_id,
                local_day=local_day,
                state="reserved",
                reserved_at=reserved_at,
                updated_at=reserved_at,
            )
            short.add(existing)
        else:
            existing.actor_id = actor_id
            existing.subject_id = subject_id
            existing.local_day = local_day
            existing.state = "reserved"
            existing.reserved_at = reserved_at
            existing.updated_at = reserved_at
        return True


async def _settle_daily_quota(
    session: AsyncSession, *, opportunity_id: str, delivery_state: str
) -> None:
    state = (
        "sent" if delivery_state in {"sent", "delivered"}
        else "uncertain" if delivery_state == "uncertain"
        else "released"
    )
    row = await session.get(ProactiveQuotaReservation, opportunity_id, populate_existing=True)
    if row is not None and row.state not in {"released", "sent"}:
        row.state = state
        row.updated_at = utcnow()


async def _release_daily_quota(session: AsyncSession, *, opportunity_id: str) -> None:
    row = await session.get(ProactiveQuotaReservation, opportunity_id, populate_existing=True)
    if row is not None and row.state == "reserved":
        row.state = "released"
        row.updated_at = utcnow()


def _claim_is_stale(created_at: datetime | None, now: datetime) -> bool:
    if created_at is None:
        return True
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return now - created_at >= timedelta(seconds=STALE_CLAIM_SECONDS)


def _claim_state(result_ref: str | None) -> str:
    parts = str(result_ref or "").split(":", 2)
    if len(parts) >= 2 and parts[0] == "v1" and parts[1] in _DISPATCH_FINAL_STATES:
        return parts[1]
    return "uncertain"


async def _recover_abandoned_claims(
    session: AsyncSession, *, actor_id: str, now: datetime
) -> int:
    """Settle old in-flight sends as uncertain; never return them to the send queue."""
    claimed = (
        await session.execute(
            select(ProactiveOpportunity, IdempotencyKey)
            .join(
                IdempotencyKey,
                and_(
                    IdempotencyKey.scope == PROACTIVE_DISPATCH_SCOPE,
                    IdempotencyKey.key == ProactiveOpportunity.id,
                ),
            )
            .where(
                ProactiveOpportunity.actor_id == actor_id,
                ProactiveOpportunity.state == "dispatching",
                IdempotencyKey.result_ref == _DISPATCH_IN_PROGRESS,
            )
        )
    ).all()
    recovered = confirmed = 0
    for opportunity, claim in claimed:
        if not _claim_is_stale(claim.created_at, now):
            continue
        opportunity.state = "uncertain"
        opportunity.delivery_state = "uncertain"
        opportunity.rejected_reason = "投递认领已超时，平台可能已收到"
        claim.result_ref = "v1:uncertain:abandoned"
        quota = await session.get(
            ProactiveQuotaReservation, opportunity.id, populate_existing=True
        )
        if quota is not None and quota.state == "reserved":
            quota.state = "uncertain"
            quota.updated_at = now
        # A worker can die between the final part commit and settling the
        # opportunity. Inspect its original ledger only, never retry delivery.
        if opportunity.delivery_operation_id:
            op = await session.get(Operation, opportunity.delivery_operation_id)
            if op and op.kind == "delivery" and op.state == "succeeded" and op.payload.get("contact_turn"):
                proof = await session.scalar(select(DeliveryReceiptRow).where(
                    DeliveryReceiptRow.operation_id == op.id,
                    DeliveryReceiptRow.state.in_(("sent", "delivered")),
                    DeliveryReceiptRow.channel == op.payload.get("channel"),
                ))
                if proof:
                    await session.flush()
                    await settle_reconciled_opportunity(session, op, proof)
                    if opportunity.state != "uncertain":
                        confirmed += 1
                        continue
        if opportunity.reason_code == "action_test":
            record = await session.get(Operation, opportunity.id, with_for_update=True)
            if (record and record.kind == "action_test" and record.actor_id == actor_id
                    and record.state == "running"):
                record.state = "unknown"
                record.detail = "投递中断，未确认平台是否收到，请核对原操作，勿重复发送"
        recovered += 1
    if recovered or confirmed:
        await session.commit()
        logger.warning("回收主动投递超时认领，待核对 %d 条，已核对 %d 条", recovered, confirmed)
    return recovered


async def _claim_opportunity(
    session: AsyncSession, opportunity: ProactiveOpportunity, *, now: datetime
) -> str:
    """Atomically reserve one opportunity before any external send begins."""
    key = str(opportunity.id)
    current = await session.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.id == key,
    ).with_for_update().execution_options(populate_existing=True))
    if current is None or current.state not in {"candidate", "bound_candidate", "dispatching"}:
        return "skipped"
    if current.state != "dispatching" and current.draft_text is None and current.reason_code in RECONSIDER_AT_DUE:
        return "skipped"
    if current.state != "dispatching" and current.not_before and current.not_before > now:
        return "skipped"
    opportunity = current
    claim = await session.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.scope == PROACTIVE_DISPATCH_SCOPE,
            IdempotencyKey.key == key,
        )
    )
    if claim is not None:
        if claim.result_ref == _DISPATCH_IN_PROGRESS:
            if not _claim_is_stale(claim.created_at, now):
                return "busy"
            final_state = "uncertain"
            claim.result_ref = "v1:uncertain:abandoned"
        else:
            final_state = _claim_state(claim.result_ref)
            claim.result_ref = f"v1:{final_state}"
        opportunity.state = final_state
        opportunity.delivery_state = final_state
        if final_state == "sent" and opportunity.sent_at is None:
            opportunity.sent_at = now
        if final_state == "uncertain":
            opportunity.rejected_reason = "投递结果不确定，禁止自动重发"
        await session.commit()
        return final_state

    claim = IdempotencyKey(
        id=new_id("idem"),
        scope=PROACTIVE_DISPATCH_SCOPE,
        key=key,
        result_ref=_DISPATCH_IN_PROGRESS,
        created_at=now,
    )
    try:
        async with session.begin_nested():
            session.add(claim)
            await session.flush()
    except IntegrityError:
        # Another dispatcher committed the same key while this one was inserting.
        existing = await session.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.scope == PROACTIVE_DISPATCH_SCOPE,
                IdempotencyKey.key == key,
            )
        )
        if existing is None:
            raise
        return await _claim_opportunity(session, opportunity, now=now)

    opportunity.state = "dispatching"
    await session.commit()
    return "claimed"


async def _set_claim_result(
    session: AsyncSession, *, opportunity_id: str, state: str
) -> None:
    claim = await session.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.scope == PROACTIVE_DISPATCH_SCOPE,
            IdempotencyKey.key == opportunity_id,
        )
    )
    if claim is not None:
        claim.result_ref = f"v1:{state}"
        await session.flush()


async def _target_window(
    session: AsyncSession, *, subject_id: str, channel: str = "onebot"
) -> Window | None:
    """这个人最近活跃的**私聊**窗口。

    `channel` 决定投递到哪个渠道：`onebot` 是平台 ref（发给 QQ），
    `web` 是本地面板（消息落库，用户下次打开就能看到）。
    """
    stmt = (
        select(Window)
        .where(
            Window.subject_id == subject_id,
            Window.channel == channel,
            Window.visibility == "subject_private",
            Window.archived.is_(False),
        )
        .order_by(Window.last_message_at.desc().nulls_last())
        .limit(1)
    )
    return (await session.execute(stmt)).scalars().first()


async def _target_window_ref(
    session: AsyncSession, *, subject_id: str, channel: str = "onebot"
) -> str | None:
    """平台 ref（发给外部渠道用）。"""
    row = await _target_window(session, subject_id=subject_id, channel=channel)
    if row is None:
        return None
    # 群窗口的 title 也是 window_ref，但私聊条件已经挡住了
    return row.platform_reference or None


async def _bound_delivery_target(
    session: AsyncSession,
    *,
    opportunity: ProactiveOpportunity,
    binding: ProactiveDraftBinding,
    config_reader: object,
    deliver_to_web: bool,
    connector_for_window: Callable[..., Awaitable[ChannelConnector | None]] | None,
) -> tuple[Window, ChannelConnector | None] | None:
    """Use the drafted target, or a currently eligible equivalent fallback."""
    from typing import cast

    from ling.contracts.v1 import Modality
    from ling.domains.proactive.binding import (
        equivalent_settings,
        snapshot_metadata,
        target_fingerprint,
    )
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import runtime_window_snapshot

    if (binding.state != "ready" or not binding.target_window_id or not isinstance(binding.snapshot, dict)
            or not isinstance(binding.snapshot.get("target_fingerprint"), str)):
        return None
    windows = list((await session.scalars(select(Window).where(
        Window.actor_id == opportunity.actor_id,
        Window.subject_id == opportunity.subject_id,
        Window.visibility == "subject_private",
        Window.archived.is_(False),
        Window.channel.in_(("onebot", "qqbot", "web")),
    ).order_by(Window.last_message_at.desc().nulls_last(), Window.id))).all())

    async def eligible(window: Window) -> tuple[Window, ChannelConnector | None] | None:
        if window.channel == "web":
            return (window, None) if deliver_to_web else None
        if connector_for_window is None or not window.platform_reference:
            return None
        if window.trusted_instance_key is not None:
            connector = await connector_for_window(
                str(window.channel), window.platform_reference, instance_key=window.trusted_instance_key,
            )
        else:
            connector = await connector_for_window(str(window.channel), window.platform_reference)
        if connector is None:
            return None
        caps = connector.capabilities()
        if not caps.enabled or not caps.supports_private or not caps.supports_proactive:
            return None
        if opportunity.output_modality == "voice" and not caps.media_supported(Modality.audio):
            return None
        return window, connector

    original = next((window for window in windows if window.id == binding.target_window_id), None)
    if original is not None and target_fingerprint(original) == binding.snapshot["target_fingerprint"]:
        selected = await eligible(original)
        if selected is not None:
            return selected
    if opportunity.reason_code == REASON_SCHEDULE_CONTACT:
        return None
    for window in sorted(windows, key=lambda item: item.channel == "web"):
        if window.id == binding.target_window_id:
            continue
        selected = await eligible(window)
        if selected is None:
            continue
        try:
            current = await runtime_window_snapshot(cast(ConfigService, config_reader), window.id)
            if equivalent_settings(binding.snapshot, snapshot_metadata(current)):
                return selected
        except Exception:  # noqa: BLE001 - an unverified fallback must not be used
            logger.info("无法核实主动草稿的候选目标，暂不投递")
    return None


async def bound_delivery_target_allowed(
    session: AsyncSession, *, opportunity_id: str, window_id: str, config_reader: object,
    channel: str, expected_target: str,
) -> bool:
    """Finish the guarded configuration check before the caller can enter send()."""
    async with _short_quota_session(session) as short:
        return await _bound_delivery_target_allowed_in_session(
            short,
            opportunity_id=opportunity_id,
            window_id=window_id,
            config_reader=config_reader,
            channel=channel,
            expected_target=expected_target,
        )


async def _bound_delivery_target_allowed_in_session(
    session: AsyncSession, *, opportunity_id: str, window_id: str, config_reader: object,
    channel: str, expected_target: str,
) -> bool:
    """Recheck a bound delivery under transaction locks before its final write or send."""
    from typing import cast

    from ling.domains.proactive.binding import (
        equivalent_settings,
        snapshot_metadata,
        target_fingerprint,
    )
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import lock_dialogue_config, runtime_window_snapshot_in_session

    await lock_dialogue_config(session)
    opportunity = await session.scalar(
        select(ProactiveOpportunity).where(ProactiveOpportunity.id == opportunity_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    binding = await session.get(ProactiveDraftBinding, opportunity_id, populate_existing=True)
    window = await session.scalar(
        select(Window).where(Window.id == window_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if (
        opportunity is None or opportunity.state != "dispatching" or binding is None
        or binding.state != "ready" or not isinstance(binding.snapshot, dict)
        or window is None or window.archived or window.channel != channel
        or window.visibility != "subject_private" or window.actor_id != opportunity.actor_id
        or window.subject_id != opportunity.subject_id
        or not isinstance(binding.snapshot.get("target_fingerprint"), str)
        or target_fingerprint(window) != expected_target
    ):
        return False
    expires_at = opportunity.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= utcnow() or not opportunity.draft_text:
        return False
    try:
        config = cast(ConfigService, config_reader).with_session(session)
        effective = await config.effective()
        if not effective.dialogue.proactive_delivery_enabled:
            return False
        original = window.id == binding.target_window_id
        if opportunity.reason_code == REASON_SCHEDULE_CONTACT and (
            not original or window.id != opportunity.target_window_id
        ):
            return False
        if binding.snapshot.get("turn_id"):
            if not original or binding.snapshot.get("account_digest") != digest(window.platform_account_ref):
                return False
            if not await draft_turn_current(session, opportunity, window, binding.snapshot):
                if "reader_revision" in binding.snapshot:
                    binding.state = "cancelled"
                    await session.flush()
                return False
        if original and target_fingerprint(window) != binding.snapshot["target_fingerprint"]:
            return False
        current = snapshot_metadata(await runtime_window_snapshot_in_session(session, config, window.id))
        if original:
            # The original route historically allows a draft generated without a
            # resolvable persona. Preserve that case and guard any persona change.
            if current["persona_status"] == "unavailable" and binding.snapshot.get("persona_status") == "resolved":
                return False
            if not same_draft_persona(binding.snapshot, current):
                binding.state = "cancelled"
                return False
            return True
        return equivalent_settings(binding.snapshot, current)
    except Exception:  # noqa: BLE001 - an unverified target must not be used
        logger.info("无法再次核实主动草稿的目标，暂不投递")
        return False


async def web_followup_current(
    session: AsyncSession, *, row: ProactiveOpportunity, window_id: str, config_reader: object, expected_target: str,
    unbound: bool = False,
) -> bool:
    """Serialize a local text or voice write with changes to the source and grant."""
    from ling.kernel.intent_handoff import speech_source_available

    if unbound:
        from ling.settings.window_policy import lock_dialogue_config

        draft = row.draft_text, row.output_modality, row.actor_id, row.subject_id, row.source_event_id
        await lock_dialogue_config(session)
        fresh = await session.get(ProactiveOpportunity, row.id, with_for_update=True, populate_existing=True)
        if (not fresh or fresh.state != "dispatching" or not private_followup(fresh)
                or fresh.target_window_id != window_id or not fresh.draft_text
                or (fresh.draft_text, fresh.output_modality, fresh.actor_id, fresh.subject_id,
                    fresh.source_event_id) != draft
                or await session.get(ProactiveDraftBinding, row.id) is not None):
            return False
        row = fresh
        window = await session.get(Window, window_id, with_for_update=True, populate_existing=True)
        if not window or window.channel != "web":
            return False
    elif not await _bound_delivery_target_allowed_in_session(
        session, opportunity_id=row.id, window_id=window_id, config_reader=config_reader,
        channel="web", expected_target=expected_target,
    ):
        return False
    return await speech_source_available(session, row, now=utcnow(), hold_for_receipt=True)


def same_draft_persona(snapshot: dict, current: dict) -> bool:
    return all(snapshot.get(key) == current[key] for key in (
        "persona_status", "persona_id", "persona_revision", "profile_digest",
    ))


async def draft_turn_current(
    db: AsyncSession, row: ProactiveOpportunity, window: Window, snapshot: dict,
) -> bool:
    from ling.kernel.pending_reply import needs_recheck, projections_current

    # Existing messages and the current actor's own reserved output are not
    # interruptions. A fresh user message without a turn id still interrupts.
    newer = await db.scalar(select(Message.id).where(
        Message.window_id == window.id,
        Message.sequence > (snapshot.get("last_sequence") or 0),
        ~and_(Message.role == "actor", (
            Message.id == snapshot.get("message_id")
        ) | Message.turn_id.is_not_distinct_from(f"proactive_{row.id}")),
    ).limit(1))
    if newer:
        return False
    if "reader_revision" in snapshot:
        from ling.kernel.work.invitation_context import reader_followup

        reader = await reader_followup(db, row, window, snapshot.get("persona_id"), utcnow())
        if not reader or reader.revision != snapshot["reader_revision"]:
            return False
    if "followup_revision" in snapshot:
        from ling.kernel.proactive.followup import revisit

        followup = await revisit(db, row, window, snapshot.get("persona_id"), utcnow())
        if (followup.revision if followup else None) != snapshot["followup_revision"]:
            return False
    sources = snapshot.get("turn_sources", [])
    return not needs_recheck(sources) or await projections_current(
        db, sources=sources, subject_id=row.subject_id, window_id=window.id,
    )


async def _reconsider_contact(session: AsyncSession, row: ProactiveOpportunity) -> None:
    """Caller holds the opportunity lock. No delivery has begun."""
    if row.reason_code not in RECONSIDER_AT_DUE and not private_followup(row):
        return
    if row.state not in {"candidate", "bound_candidate"} or row.delivery_operation_id or row.sent_at:
        return
    binding = await session.get(ProactiveDraftBinding, row.id, populate_existing=True)
    if binding is not None:
        if binding.state != "ready":
            return
        await session.delete(binding)
    row.state = "candidate"
    row.draft_text = None
    row.output_modality = "text"


async def _release_pre_send_claim(
    session: AsyncSession, *, opportunity_id: str, reason: str | None = None,
) -> None:
    """Release a claim only while no external delivery has begun."""
    opportunity = await session.scalar(
        select(ProactiveOpportunity).where(ProactiveOpportunity.id == opportunity_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    claim = await session.scalar(select(IdempotencyKey).where(
        IdempotencyKey.scope == PROACTIVE_DISPATCH_SCOPE,
        IdempotencyKey.key == opportunity_id,
    ).with_for_update())
    if (opportunity is not None and opportunity.state == "dispatching" and claim is not None
            and claim.result_ref == _DISPATCH_IN_PROGRESS):
        await session.delete(claim)
        await _release_daily_quota(session, opportunity_id=opportunity_id)
        binding = await session.get(ProactiveDraftBinding, opportunity_id, populate_existing=True)
        if binding is not None and binding.state == "cancelled":
            opportunity.state = "candidate"
            opportunity.draft_text = None
            opportunity.output_modality = "text"
            reason = ("对话或取阅条件已变化，等待重新评估" if "reader_revision" in (binding.snapshot or {})
                      else "草稿对应的人设已经变化，等待重新评估")
            await session.delete(binding)
        else:
            opportunity.state = "bound_candidate" if binding is not None else "candidate"
            if reason is None:
                reason = "原私聊或联系依据已变化，等待重新评估" if private_followup(opportunity) else "草稿对应的目标暂不可用"
        opportunity.last_gate_allowed = False
        opportunity.last_gate_reasons = [reason]
        opportunity.last_gate_at = utcnow()
        await _reconsider_contact(session, opportunity)
    await session.commit()


class _ShareBlocked(PreSendBlocked):
    def __init__(self, *, reason: str, terminal: bool = False) -> None:
        super().__init__(reason)
        self.terminal = terminal


class _SendProbe:
    """在连接器外面包一层，只为回答两个问题：平台被调用了吗、这次投递的本地
    operation ID 是什么。

    `DeliveryService.deliver` 抛异常时不会把 operation 交回调用方，而异常
    完全可能发生在"平台已经收下这条消息"之后（连接器断流、回执写库失败）。
    没有这一层，失败路径只看得见一个异常类型，判不出消息到底出去没有，
    于是只能在"重发"和"永远留在候选"之间猜——两个都不对。

    只代理 `deliver` 真正用到的两个方法，其余属性（`connector_id` 等）透传。
    """

    def __init__(
        self, inner: object, *, before_send: Callable[[], Awaitable[None]] | None = None,
        require_message_id: bool = False,
    ) -> None:
        self._inner = inner
        self._before_send = before_send
        self._require_message_id = require_message_id
        # 平台是否真的被调用过。进了 send 就算：它可能已经在平台侧生效。
        self.send_attempted = False
        # 平台回执。None = 没拿到回执（不是"拿到了空回执"）。
        self.receipt: object | None = None
        # 这次投递的**本地** operation ID：`deliver` 会把自己新建的
        # operation.id 替进 message，所以这里拿到的是本地行 ID。注意
        # onebot/qqbot/qq 的 send 都不把这个值透传给平台，平台侧看不到它。
        self.operation_id: str | None = None

    def capabilities(self) -> object:
        return self._inner.capabilities()  # type: ignore[attr-defined]

    async def send(self, message: object) -> object:
        if self._before_send is not None:
            await self._before_send()
        self.send_attempted = True
        self.operation_id = getattr(message, "operation_id", None)
        receipt = await self._inner.send(message)  # type: ignore[attr-defined]
        if (self._require_message_id and receipt.state in {"sent", "delivered"}
                and not receipt.platform_message_id):
            from ling.contracts.v1 import DeliveryState

            receipt = receipt.model_copy(update={"state": DeliveryState.uncertain})
        self.receipt = receipt
        return receipt

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


def _settle_exception(probe: _SendProbe, exc: Exception) -> tuple[str, str, str]:
    """把一次投递异常结算成 (机会状态, 投递状态, 给运维看的说明)。

    三种情况必须分开，因为它们对"能不能重发"的回答不同：

    1. 回执拿到了、抛在**写回执**时（数据库异常）→ 送达结果其实是确定的，
       按回执记。这是唯一"平台已经确认"的异常。
    2. 平台被调用过、没拿到回执 → 结果**未知**，记 `uncertain` 等对账。
    3. 根本没走到平台（能力自检、建 operation 就炸）→ 确定没发，记 `failed`。
    """
    name = type(exc).__name__
    receipt = probe.receipt
    if receipt is not None:
        raw = getattr(receipt, "state", None)
        state_value = getattr(raw, "value", None) or str(raw or "")
        if state_value in {"sent", "delivered"}:
            return ("sent", state_value, f"回执已到达但落库失败（{name}），按回执记送达")
        if state_value == "uncertain":
            return (
                "uncertain",
                state_value,
                f"回执不确定且落库失败（{name}），等对账，不重发",
            )
        return ("failed", state_value or "failed", f"平台回执为失败（{name}）")
    if probe.send_attempted:
        return (
            "uncertain",
            "uncertain",
            f"已调用平台但抛异常（{name}），可能已送达：等对账，不重发",
        )
    return ("failed", "failed", f"投递前失败（{name}），消息未发出")


async def dispatch_pending(
    session: AsyncSession,
    *,
    actor_id: str,
    connector: ChannelConnector | None,
    config_reader: object,
    subject_timezone: str | None = None,
    subject_timezones: Mapping[str, str] | None = None,
    now: datetime | None = None,
    limit: int = MAX_PER_ROUND,
    deliver_to_web: bool = False,
    connector_for_window: Callable[..., Awaitable[ChannelConnector | None]] | None = None,
    voice_dispatch: Callable[[ProactiveOpportunity, Window, object | None], Awaitable[str]]
    | None = None,
    review_share: Callable[[ProactiveOpportunity, datetime], Awaitable[ShareDecision | None]] | None = None,
    delivery_ledger: DeliveryLedgerStore | None = None,
    pre_send_auth_provider: Callable[[ProactiveOpportunity, Window | None], PreSendAuthSnapshot] | None = None,
    only_reason: str | None = None,
    only_opportunity_id: str | None = None,
) -> dict[str, int | str]:
    """把有草稿的候选真的发出去。

    `deliver_to_web=True` 时，没有外部连接器也能投递：把草稿落成**会话里的
    一条她的消息**，用户下次打开面板就能看到"她主动发过话"。

    为什么需要这条路：部署实例上 qqbot 平台不给主动推送权限、OneBot 没启用，
    于是"主动联系"这条需求永远只是代码里的空转——她永远不会先开口。
    Web 投递不带推送通知，但"她确实主动过"这件事成立。

    ``subject_timezone`` 是**实例级兜底**；``subject_timezones`` 是逐个
    subject 的偏好（``ling/settings/user_preferences.py::timezone_by_subject``）。
    两者都要：多用户部署里每个人的"今天"和勿扰时段不同，而没设过偏好的
    subject 必须回退到同一个默认值，不能顺手借用别人的时区。

    返回统计，便于 worker 日志与运维观察。
    """
    from ling.capabilities.delivery import DeliveryService
    from ling.contracts.v1 import OperationState
    from ling.domains.proactive.service import ProactivityService
    from ling.ports.channel import OutboundMessage

    moment = now or utcnow()
    await _repair_transcripts(session, actor_id)
    recovered_uncertain = await _recover_abandoned_claims(
        session, actor_id=actor_id, now=moment
    )
    try:
        effective = await config_reader.effective()  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - 读不到配置就不发
        logger.info("主动投递跳过：配置不可用（%s）", type(exc).__name__)
        return {
            "skipped": "config_unavailable",
            "failed": recovered_uncertain,
            "uncertain": recovered_uncertain,
        }

    if not bool(effective.dialogue.proactive_delivery_enabled):
        # 显式关闭时保留候选，并单独记录跳过原因。
        return {
            "skipped": "disabled",
            "failed": recovered_uncertain,
            "uncertain": recovered_uncertain,
        }

    # **必须把已发布的 dialogue 策略传下去**。不传时 `ProactivityService`
    # 会退回 `DialoguePolicy()` 的默认值（日限额 2、勿扰 0-0 → 恒不生效），
    # 于是用户在面板上设的勿扰时段和每日限额对**真实发送**完全无效：
    # 半夜照发、每天固定 2 条。`gate()` 的这两项只从 policy 或显式参数来，
    # 而这里没有显式参数，所以只能把生效快照里的 policy 交下去。
    service = ProactivityService(
        session, actor_id=actor_id, policy=effective.dialogue
    )

    async def settle(
        row: ProactiveOpportunity,
        *,
        state: str,
        reason: str | None = None,
        operation_id: str | None = None,
        delivery_state: str | None = None,
    ) -> None:
        await service.mark(
            row.id,
            state=state,
            reason=reason,
            operation_id=operation_id,
            delivery_state=delivery_state,
        )
        await _settle_daily_quota(
            session,
            opportunity_id=row.id,
            delivery_state=state,
        )
        await _set_claim_result(session, opportunity_id=row.id, state=state)
        await session.commit()

    rows = (
        (
            await session.execute(
                select(ProactiveOpportunity)
                .where(
                    ProactiveOpportunity.actor_id == actor_id,
                    *([ProactiveOpportunity.reason_code == only_reason] if only_reason else []),
                    *([ProactiveOpportunity.id == only_opportunity_id] if only_opportunity_id else
                      [ProactiveOpportunity.reason_code.is_distinct_from("action_test")]),
                    ProactiveOpportunity.state.in_(("candidate", "bound_candidate")),
                    optional_contact(),
                    ProactiveOpportunity.draft_text.is_not(None),
                    (ProactiveOpportunity.not_before.is_(None) | (ProactiveOpportunity.not_before <= moment)),
                    ProactiveOpportunity.expires_at > moment,  # type: ignore[arg-type]
                )
                .order_by(
                    func.coalesce(ProactiveOpportunity.last_gate_at, ProactiveOpportunity.created_at),
                    ProactiveOpportunity.last_gate_at.is_not(None),
                    ProactiveOpportunity.created_at, ProactiveOpportunity.id,
                )
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )

    sent = rejected = 0
    failed = uncertain = recovered_uncertain

    async def continuity_gate(row: ProactiveOpportunity, target: Window | None) -> None:
        checked = now or utcnow()
        if row.not_before and row.not_before > checked:
            raise _ShareBlocked(reason="通知已改期")
        if row.reason_code == REASON_SCHEDULE_CONTACT and not row.target_window_id:
            raise _ShareBlocked(reason="原会话目标已不可用", terminal=True)
        if row.target_window_id is not None:
            from ling.settings.user_preferences import load_user_timezone

            current = await config_reader.effective()  # type: ignore[attr-defined]
            if not current.dialogue.proactive_delivery_enabled:
                raise _ShareBlocked(reason="主动投递已关闭")
            timezone, _source = await load_user_timezone(
                session, subject_id=row.subject_id, env=subject_timezone,
            )
            gate = await ProactivityService(session, actor_id=actor_id, policy=current.dialogue).gate(
                subject_id=row.subject_id, now=checked, subject_timezone=timezone, channel_can_proactive=True,
            )
            if not gate.allowed:
                raise _ShareBlocked(reason="；".join(gate.reasons))
            current_target = await session.get(Window, row.target_window_id, populate_existing=True)
            if target is None or current_target is None:
                raise _ShareBlocked(reason="原会话目标已不可用", terminal=True)
            if row.reason_code == REASON_SCHEDULE_CONTACT and target.id != row.target_window_id:
                raise _ShareBlocked(reason="原会话目标已不可用", terminal=True)
            if current_target.archived or current_target.subject_id != row.subject_id:
                raise _ShareBlocked(reason="原会话目标已不可用", terminal=True)
        if row.expires_at <= checked:
            raise _ShareBlocked(reason="机会已过期（时效性）", terminal=True)
        if review_share is None and row.target_window_id is not None:
            raise _ShareBlocked(reason="共同经历暂时无法复核")
        decision = await review_share(row, checked) if review_share is not None else None
        if decision is not None:
            raise _ShareBlocked(reason=decision.reason, terminal=decision.terminal)

    async def settle_blocked(row: ProactiveOpportunity, block: _ShareBlocked) -> None:
        nonlocal rejected
        if not block.terminal:
            await _release_pre_send_claim(session, opportunity_id=row.id, reason=str(block))
            return
        row.last_gate_allowed = False
        row.last_gate_reasons = [str(block)]
        row.last_gate_at = now or utcnow()
        if row.related_memory_id or row.reason_code in {"intent_due", REASON_SCHEDULE_CONTACT}:
            row.draft_text = None
        await settle(
            row, state="expired" if row.expires_at <= (now or utcnow()) else "rejected", reason=str(block),
        )
        rejected += 1

    async def reserve(row: ProactiveOpportunity) -> bool:
        nonlocal failed, uncertain
        checked_at = now or utcnow()
        claim_state = await _claim_opportunity(session, row, now=checked_at)
        if claim_state == "uncertain":
            failed += 1
            uncertain += 1
        if claim_state != "claimed":
            return False
        reserved = await _reserve_daily_quota(
            session,
            actor_id=actor_id,
            subject_id=row.subject_id,
            opportunity_id=row.id,
            daily_limit=int(effective.dialogue.proactive_daily_limit),
            timezone_name=(
                subject_timezones.get(row.subject_id)
                if subject_timezones is not None
                else None
            ) or subject_timezone,
            now=now,
        )
        if not reserved:
            await _release_pre_send_claim(session, opportunity_id=row.id)
            row.state = "bound_candidate" if await session.get(
                ProactiveDraftBinding, row.id
            ) is not None else "candidate"
            row.last_gate_allowed = False
            row.last_gate_reasons = ["已达到每日主动联系额度"]
            row.last_gate_at = checked_at
            await session.commit()
            return False
        return True

    for row in rows:
        checked_at = now or utcnow()
        # Each candidate receives a fresh gate evaluation. A same-subject cached
        # result would let several opportunities reuse one daily-quota decision.
        gate = await service.gate(
            subject_id=row.subject_id,
            now=checked_at,
            subject_timezone=(
                subject_timezones.get(row.subject_id)
                if subject_timezones is not None
                else None
            ) or subject_timezone,
            channel_can_proactive=True,
        )
        # 记录调度器当时真正执行的检查，不把页面上的当前快照冒充历史决策。
        # 关停发送、缺草稿或尚未扫描到的候选不会经过这里，保持未知。
        row.last_gate_allowed = bool(getattr(gate, "allowed", False))
        row.last_gate_reasons = list(getattr(gate, "reasons", []))
        row.last_gate_at = checked_at
        if not getattr(gate, "allowed", False):
            if row.reason_code in RECONSIDER_AT_DUE or private_followup(row):
                await session.flush([row])
                await session.refresh(row, with_for_update=True)
                await _reconsider_contact(session, row)
                await session.commit()
                continue
            # 门控没过就留着，不标 rejected——它只是"现在还不是时候"
            # 若已起草私聊消息，以 fail-safe 方式记录一条未发草稿（purge_open 判定失败按 True fail-closed）。
            # Source-bound material must not outlive its original authorization in a local file.
            if (not row.target_window_id and row.draft_text
                    and str(row.visibility or "subject_private") == "subject_private"):
                try:
                    from ling.config import get_settings
                    from ling.domains.proactive.service import record_hesitated_unsent_draft
                    from ling.infra.memory_privacy import open_purge_exists

                    try:
                        purge_open = bool(await session.scalar(select(open_purge_exists(row.subject_id))))
                    except Exception:  # noqa: BLE001 - 无法确认遗忘状态时 fail-closed
                        purge_open = True
                    record_hesitated_unsent_draft(
                        data_dir=get_settings().data_dir,
                        subject_id=row.subject_id,
                        is_group=False,
                        text=str(row.draft_text),
                        reason_unsent="；".join(row.last_gate_reasons) or "暂时没发出去",
                        purge_open=purge_open,
                        now=checked_at,
                    )
                except Exception:  # noqa: BLE001 - 草稿记录失败不影响调度循环
                    pass
            continue

        binding = await session.get(ProactiveDraftBinding, row.id)
        if review_share is None and not binding and row.state == "candidate" and private_followup(row):
            # A directly supplied draft has no generation to reconsider. A
            # missing reviewer cannot authorize it or invalidate its wording.
            row.last_gate_allowed = False
            row.last_gate_reasons = ["共同经历暂时无法复核"]
            continue
        bound_web_window: Window | None = None
        selected_target_fingerprint: str | None = None
        selected = connector
        window_ref = None
        selected_window: Window | None = None
        if row.target_window_id is not None:
            target = await session.get(Window, row.target_window_id, populate_existing=True)
            group_link = bool(target and row.kind == "public_link" and target.visibility == "group_scope"
                              and target.platform_reference.split(":")[1:2] == ["group"])
            if target is None or target.archived or (target.visibility != "subject_private" and not group_link):
                if await reserve(row):
                    await settle_blocked(row, _ShareBlocked(reason="原会话目标已不可用", terminal=True))
                continue
            if binding is not None:
                if binding.target_window_id != target.id:
                    continue
                from ling.domains.proactive.binding import target_fingerprint

                selected_target_fingerprint = target_fingerprint(target)
            if target.channel == "web":
                bound_web_window, selected = target, None
            else:
                selected_window = target
                window_ref = target.platform_reference
                instance = target.trusted_instance_key
                if instance is None or not window_ref:
                    continue
                if connector_for_window is not None:
                    selected = await connector_for_window(str(target.channel), window_ref, instance_key=instance)
                if (
                    selected is None or selected.instance_id != window_ref.split(":", 1)[0]
                    or selected.connector_id != instance[0] or getattr(selected, "_ling_instance_key", instance) != instance
                    or not selected.capabilities().supports_proactive
                    or (row.kind == "public_link" and (
                        (target.platform_account_ref and target.platform_account_ref != getattr(selected, "configured_account_id", None))
                        or not selected.capabilities().enabled
                        or "text" not in selected.capabilities().modalities
                        or not (selected.capabilities().supports_group if group_link else selected.capabilities().supports_private)
                    ))
                ):
                    row.last_gate_allowed = False
                    from ling.capabilities.channel_status import delivery_blocker

                    reason = (delivery_blocker(selected, proactive=True, is_group=group_link)
                              if selected is not None else "原会话绑定的连接未就绪，请检查连接状态")
                    row.last_gate_reasons = [reason or "原会话的账号、连接实例或消息类型与当前目标不匹配"]
                    continue
        elif binding is not None:
            bound = await _bound_delivery_target(
                session, opportunity=row, binding=binding, config_reader=config_reader,
                deliver_to_web=deliver_to_web, connector_for_window=connector_for_window,
            )
            if bound is None:
                row.last_gate_allowed = False
                row.last_gate_reasons = ["草稿对应的目标暂不可用"]
                continue
            bound_target, selected = bound
            from ling.domains.proactive.binding import target_fingerprint

            selected_target_fingerprint = target_fingerprint(bound_target)
            if bound_target.channel == "web":
                bound_web_window = bound_target
            else:
                selected_window = bound_target
                window_ref = bound_target.platform_reference
        elif connector_for_window is not None:
            target = await session.scalar(select(Window).where(
                Window.subject_id == row.subject_id,
                Window.channel.in_(("onebot", "qqbot")),
                Window.visibility == "subject_private", Window.archived.is_(False),
            ).order_by(Window.last_message_at.desc().nulls_last()).limit(1))
            if target is not None:
                window_ref = target.platform_reference
                if target.trusted_instance_key is not None:
                    selected = await connector_for_window(
                        str(target.channel), window_ref, instance_key=target.trusted_instance_key,
                    )
                else:
                    selected = await connector_for_window(str(target.channel), window_ref)
                if selected is not None:
                    capabilities = selected.capabilities()
                    supports_voice = True
                    if row.output_modality == "voice":
                        from ling.contracts.v1 import Modality

                        supports_voice = capabilities.media_supported(Modality.audio)
                    if (
                        not capabilities.enabled
                        or not capabilities.supports_proactive
                        or not supports_voice
                    ):
                        selected = None
                    else:
                        selected_window = target
        if selected is None:
            # Web 投递：没有外部渠道时的唯一路径。
            if not deliver_to_web:
                continue
            window = bound_web_window or await _target_window(
                session, subject_id=row.subject_id, channel="web"
            )
            if window is None:
                if await reserve(row):
                    await settle(
                        row, state="rejected", reason="没有可投递的 Web 会话"
                    )
                    rejected += 1
                continue
            emit_event(
                logger,
                logging.INFO,
                event_name="proactive_dispatch_skipped",
                message="没有可用的外部主动推送实例，改投 Web 会话",
                attributes={"reason_code": "no_proactive_channel", "opportunity_id": row.id},
            )
            if row.output_modality == "voice":
                if not await reserve(row):
                    continue
                try:
                    await continuity_gate(row, window)
                    result = (
                        await voice_dispatch(row, window, None)
                        if voice_dispatch
                        else "failed"
                    )
                except _ShareBlocked as block:
                    await settle_blocked(row, block)
                    continue
                except asyncio.CancelledError:
                    await settle(
                        row,
                        state="uncertain",
                        reason="语音投递期间任务取消，结果无法确认",
                        delivery_state="uncertain",
                    )
                    raise
                if result == "target_unavailable" and (binding is not None or private_followup(row)):
                    await _release_pre_send_claim(session, opportunity_id=row.id)
                    continue
                await settle(
                    row,
                    state="sent" if result == "delivered" else result,
                    delivery_state=result,
                )
                sent += result == "delivered"
                failed += result != "delivered"
                uncertain += result == "uncertain"
                continue
            if not await reserve(row):
                continue
            try:
                await continuity_gate(row, window)
            except _ShareBlocked as block:
                await settle_blocked(row, block)
                continue
            if binding is not None and not await bound_delivery_target_allowed(
                session, opportunity_id=row.id, window_id=window.id, config_reader=config_reader,
                channel="web", expected_target=selected_target_fingerprint or "",
            ):
                await _release_pre_send_claim(session, opportunity_id=row.id)
                continue
            try:
                web_auth_snap = (
                    pre_send_auth_provider(row, window)
                    if pre_send_auth_provider is not None
                    else PreSendAuthSnapshot(
                        message_withdrawn=False,
                        connection_alive=True,
                        expected_window_id=row.target_window_id or window.id,
                        current_window_id=window.id,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 授权快照构造失败时 fail-closed
                await _release_pre_send_claim(
                    session,
                    opportunity_id=row.id,
                    reason=f"发送前授权快照不可用（{type(exc).__name__}）",
                )
                continue
            web_guard = guard_proactive_pre_send(
                opportunity_id=row.id,
                auth_snapshot=web_auth_snap,
                delivery_ledger=delivery_ledger,
                now=now or utcnow(),
            )
            if not web_guard.allowed:
                await _release_pre_send_claim(
                    session,
                    opportunity_id=row.id,
                    reason=f"发送前校验未通过：{web_guard.reason}",
                )
                continue
            invitation = invitation_need(opportunity_source(row))
            followup = private_followup(row) or (binding is not None and "reader_revision" in (binding.snapshot or {}))
            if only_opportunity_id is not None or invitation or followup:
                # Recheck the live turn or exact permission at the Web write.
                # A local invitation and its chat receipt commit together.
                try:
                    await continuity_gate(row, window)
                except _ShareBlocked as block:
                    await settle_blocked(row, block)
                    continue
            # The earlier provider and delivery checks used short transactions.
            # Hold the source and edition locks through this local chat receipt.
            if followup and not await web_followup_current(
                session, row=row, window_id=window.id, config_reader=config_reader,
                expected_target=selected_target_fingerprint or "", unbound=binding is None,
            ):
                await _release_pre_send_claim(session, opportunity_id=row.id)
                continue
            saved = await _append_conversation_message(
                session,
                window_id=window.id,
                text=str(row.draft_text),
                opportunity_id=row.id,
            )
            if (invitation or followup) and not saved:
                await settle(row, state="failed", reason="未能在原私聊保存邀请" if invitation else "未能在原私聊保存回复")
                failed += 1
                continue
            await settle(row, state="sent", reason="web")
            settle_proactive_ledger_attempt(
                delivery_ledger, opportunity_id=row.id, state="sent"
            )
            sent += 1
            continue

        if window_ref is None:
            window_ref = await _target_window_ref(session, subject_id=row.subject_id)
        if window_ref is None:
            if await reserve(row):
                await settle(
                    row, state="rejected", reason="没有可投递的私聊会话"
                )
                rejected += 1
            continue

        if row.output_modality == "voice":
            if not await reserve(row):
                continue
            window = selected_window
            if window is None:
                window = await session.scalar(
                    select(Window)
                    .where(
                        Window.subject_id == row.subject_id,
                        func.coalesce(Window.connector_window_ref, Window.title) == window_ref,
                        Window.channel.in_(("onebot", "qqbot")),
                        Window.visibility == "subject_private",
                        Window.archived.is_(False),
                    )
                    .order_by(Window.last_message_at.desc().nulls_last())
                    .limit(1)
                )
            if binding is not None and window is not None and not await bound_delivery_target_allowed(
                session, opportunity_id=row.id, window_id=window.id, config_reader=config_reader,
                channel=str(window.channel), expected_target=selected_target_fingerprint or "",
            ):
                await _release_pre_send_claim(session, opportunity_id=row.id)
                continue
            try:
                await continuity_gate(row, window)
                if getattr(selected, "_ling_runtime_active", True) is False:
                    await _release_pre_send_claim(session, opportunity_id=row.id, reason="渠道已断开")
                    continue
                result = (
                    await voice_dispatch(row, window, selected)
                    if voice_dispatch and window
                    else "failed"
                )
            except _ShareBlocked as block:
                await settle_blocked(row, block)
                continue
            except asyncio.CancelledError:
                await settle(
                    row,
                    state="uncertain",
                    reason="语音投递期间任务取消，结果无法确认",
                    delivery_state="uncertain",
                )
                raise
            if result == "target_unavailable" and binding is not None:
                await _release_pre_send_claim(session, opportunity_id=row.id)
                continue
            await settle(
                row,
                state="sent" if result == "delivered" else result,
                delivery_state=result,
            )
            sent += result == "delivered"
            failed += result != "delivered"
            uncertain += result == "uncertain"
            continue

        if not await reserve(row):
            continue
        if binding is not None and selected_window is not None and (binding.snapshot or {}).get("turn_id"):
            try:
                await continuity_gate(row, selected_window)
            except _ShareBlocked as block:
                await settle_blocked(row, block)
                continue
        if binding is not None and selected_window is not None and not await bound_delivery_target_allowed(
            session, opportunity_id=row.id, window_id=selected_window.id, config_reader=config_reader,
            channel=str(selected_window.channel), expected_target=selected_target_fingerprint or "",
        ):
            await _release_pre_send_claim(session, opportunity_id=row.id)
            continue
        try:
            ext_auth_snap = (
                pre_send_auth_provider(row, selected_window)
                if pre_send_auth_provider is not None
                else PreSendAuthSnapshot(
                    message_withdrawn=False,
                    connection_alive=getattr(selected, "_ling_runtime_active", True) is not False,
                    expected_window_id=(
                        row.target_window_id
                        or (selected_window.id if selected_window is not None else "")
                    ),
                    current_window_id=selected_window.id if selected_window is not None else "",
                )
            )
        except Exception as exc:  # noqa: BLE001 - 授权快照构造失败时 fail-closed
            await _release_pre_send_claim(
                session,
                opportunity_id=row.id,
                reason=f"发送前授权快照不可用（{type(exc).__name__}）",
            )
            continue
        ext_guard = guard_proactive_pre_send(
            opportunity_id=row.id,
            auth_snapshot=ext_auth_snap,
            delivery_ledger=delivery_ledger,
            now=now or utcnow(),
        )
        if not ext_guard.allowed:
            await _release_pre_send_claim(
                session,
                opportunity_id=row.id,
                reason=f"发送前校验未通过：{ext_guard.reason}",
            )
            continue
        if binding is not None and selected_window is not None and (binding.snapshot or {}).get("turn_id"):
            try:
                state, note, op_id, platform_state = await _deliver_conversation(
                    session, row=row, window=selected_window, binding=binding, connector=selected,
                    config_reader=config_reader, continuity_gate=continuity_gate,
                )
            except _ShareBlocked as block:
                settle_proactive_ledger_attempt(
                    delivery_ledger, opportunity_id=row.id, state="failed", reason=str(block),
                )
                await settle_blocked(row, block)
                continue
            await settle(row, state=state, reason=note, operation_id=op_id, delivery_state=platform_state)
            settle_proactive_ledger_attempt(
                delivery_ledger, opportunity_id=row.id, state=state, reason=note or "",
            )
            sent += state == "sent"
            failed += state != "sent"
            uncertain += state == "uncertain"
            continue

        # Pre-existing drafts and approved artifacts (e.g. literal public links)
        # have no conversation turn. Keep their original single-operation identity.
        delivery = DeliveryService(session)

        async def before_send(
            selected_row: ProactiveOpportunity = row, target: Window | None = selected_window,
        ) -> None:
            await continuity_gate(selected_row, target)

        probe = _SendProbe(selected, before_send=before_send, require_message_id=row.kind == "public_link")
        try:
            # 每次投递各自一个 SAVEPOINT。
            #
            # 数据库异常（建 operation 或写回执时）会让**整个事务**进入
            # aborted：之后连 `service.mark` 都会失败，那一轮里已经发出去的
            # 记录也会随整轮回滚——下一轮就重发了。SAVEPOINT 把爆炸范围
            # 限制在这一条投递上，本轮其余部分照常结算。
            async with session.begin_nested():
                outcome = await delivery.deliver(
                    connector=probe,  # type: ignore[arg-type]
                    message=OutboundMessage(
                        operation_id=f"proactive:{row.id}",
                        window_ref=window_ref,
                        text=str(row.draft_text),
                        is_group=bool(selected_window and selected_window.visibility == "group_scope"),
                    ),
                    actor_id=actor_id,
                    subject_id=row.subject_id,
                    require_proactive=True,
                    # 记下"这条 operation 属于哪个机会"。异常路径下 deliver
                    # 不会把 operation 交回来，事后只能靠 payload 反查。
                    payload_extra={
                        "opportunity_id": row.id, "source": "proactive",
                        **({"link_binding": _link_binding(selected_window, row.draft_text)}
                           if selected_window is not None and row.kind == "public_link" else {}),
                        **({"target_window_id": row.target_window_id} if row.target_window_id else {}),
                        **({"target_instance_id": selected_window.trusted_instance_key[1]}
                           if selected_window is not None and selected_window.trusted_instance_key else {}),
                    },
                )
        except _ShareBlocked as block:
            if ext_guard.ledger_claimed and not probe.send_attempted:
                settle_proactive_ledger_attempt(
                    delivery_ledger,
                    opportunity_id=row.id,
                    state="failed",
                    reason=str(block),
                )
            await settle_blocked(row, block)
            continue
        except asyncio.CancelledError:
            await settle(
                row,
                state="uncertain",
                reason="投递期间任务取消，平台可能已收到",
                operation_id=probe.operation_id,
                delivery_state="uncertain",
            )
            settle_proactive_ledger_attempt(
                delivery_ledger,
                opportunity_id=row.id,
                state="uncertain",
                reason="cancelled",
            )
            raise
        except Exception as exc:  # noqa: BLE001 - 一次失败不该中断整轮
            state, delivery_state, note = _settle_exception(probe, exc)
            logger.warning(
                "主动投递异常 %s → %s operation=%s：%s",
                row.id,
                state,
                probe.operation_id or "-",
                note,
            )
            # **就地结算，绝不留 candidate。** 留着它下一轮就会再发一遍，
            # 而发出去的消息撤不回来——宁可少发一条，也不能重复打扰。
            #
            # 这次 `mark` 写在 SAVEPOINT **外面**：回执写库失败时事务已经
            # aborted，只有先让 `begin_nested()` 退出并把 SAVEPOINT 回滚掉，
            # 这条 `mark` 才执行得下去。代价是这次投递的 operation / 回执行
            # 也一起被撤掉——机会上留下的 `delivery_operation_id` 只是本地
            # operation ID 的残留，本地查不到对应行，只能和上面那条 warning
            # 日志对上（见模块文档「已知限制」）。
            await settle(
                row,
                state=state,
                reason=note,
                operation_id=probe.operation_id,
                delivery_state=delivery_state,
            )
            settle_proactive_ledger_attempt(
                delivery_ledger,
                opportunity_id=row.id,
                state=state,
                reason=note,
            )
            if state == "sent":
                sent += 1
            else:
                failed += 1
                uncertain += state == "uncertain"
            continue

        # `delivery_state` 记**平台回执**的词汇（sent/delivered/uncertain/
        # failed/unsupported），与 goals / commitments 两处同名结算字段一致。
        # `outcome.state` 是 operation 的词汇（succeeded/…），混进来会让
        # "送达"在这一列里出现两种拼法，对账和面板都得猜。
        receipt_state = (
            str(outcome.receipt.state) if outcome.receipt is not None else outcome.state.value
        )

        if outcome.delivered:
            if selected_window is not None and _records_message(row):
                await _append_conversation_message(
                    session, window_id=selected_window.id, text=str(row.draft_text), opportunity_id=row.id,
                )
            await settle(
                row,
                state="sent",
                operation_id=outcome.operation_id,
                delivery_state=receipt_state,
            )
            settle_proactive_ledger_attempt(
                delivery_ledger,
                opportunity_id=row.id,
                state="sent",
            )
            sent += 1
        else:
            # 不确定 ≠ 失败：结果未知只能等对账，**不能盲目重发**。
            # 重复发一条"在吗"比没发更糟。
            unknown = outcome.state is OperationState.uncertain
            final_state = "uncertain" if unknown else "failed"
            await settle(
                row,
                state=final_state,
                reason=outcome.detail or "投递未成功",
                operation_id=outcome.operation_id,
                delivery_state=receipt_state,
            )
            settle_proactive_ledger_attempt(
                delivery_ledger,
                opportunity_id=row.id,
                state=final_state,
                reason=outcome.detail or "投递未成功",
            )
            failed += 1
            uncertain += unknown

    return {
        "sent": sent,
        "failed": failed,
        "rejected": rejected,
        # `failed` 仍是"这一轮没送出去"的总数（worker 的聚合事件按它定性，
        # 不改语义）；`uncertain` 是其中一个子集：**可能已经送达**。
        "uncertain": uncertain,
        "considered": len(rows),
    }


async def _deliver_conversation(
    session: AsyncSession, *, row: ProactiveOpportunity, window: Window,
    binding: ProactiveDraftBinding, connector: ChannelConnector, config_reader: object,
    continuity_gate: Callable[[ProactiveOpportunity, Window | None], Awaitable[None]],
) -> tuple[str, str | None, str | None, str | None]:
    from typing import cast

    from ling.capabilities.channel_status import delivery_blocker
    from ling.contracts.v1 import OperationState
    from ling.kernel.bridge import deliver_text
    from ling.ops.diagnostics import reason_text
    from ling.ports.delivery import DeliveryOutcome
    from ling.settings.service import ConfigService
    from ling.settings.window_policy import runtime_window_snapshot

    meta = dict(binding.snapshot or {})
    oid, wid = row.id, window.id
    body = str(row.draft_text)
    target = target_fingerprint(window)
    blocked = ""
    withdrawn: _ShareBlocked | None = None
    total = confirmed = 0

    async def check(*, before_claim: bool = False) -> bool:
        nonlocal blocked, withdrawn
        # Re-read the bound route, account, release permissions and source
        # material after pacing, including immediately before connector.send.
        blocked = delivery_blocker(connector, proactive=True) or ""
        if not blocked and window.platform_account_ref and (
            getattr(connector, "configured_account_id", None) != window.platform_account_ref
        ):
            blocked = "当前登录账号与原会话不匹配"
        if not blocked:
            try:
                await continuity_gate(row, window)
            except _ShareBlocked as exc:
                if before_claim and not confirmed:
                    raise
                if not confirmed and private_followup(row):
                    withdrawn = exc
                blocked = str(exc)
        if not blocked and not await bound_delivery_target_allowed(
            session, opportunity_id=oid, window_id=wid, config_reader=config_reader,
            channel=window.channel, expected_target=target,
        ):
            if not confirmed and private_followup(row):
                withdrawn = _ShareBlocked(reason="原私聊或联系依据已变化，等待重新评估")
                if before_claim:
                    raise withdrawn
            blocked = "无法复核原会话或发言依据，已停止发送，请查看会话和权限设置"
        return not blocked

    async def allowed(_prefix: str) -> bool:
        return await check(before_claim=True)

    async def progress(
        outcome: DeliveryOutcome[DeliveryReceiptRow], ordinal: int, count: int, prefix: str,
    ) -> None:
        nonlocal total, confirmed
        if (withdrawn and ordinal == 1 and outcome.state is OperationState.cancelled
                and not outcome.skipped and not outcome.receipt and not row.sent_at and not row.delivery_operation_id):
            # A local first-part operation was reserved but cancelled before
            # connector.send. A replay of an older operation is not such proof.
            raise withdrawn
        total = count
        row.delivery_operation_id = outcome.operation_id
        if outcome.delivered:
            confirmed = ordinal
            row.sent_at = row.sent_at or utcnow()
            await _settle_daily_quota(session, opportunity_id=oid, delivery_state="sent")
        binding.snapshot = {**(binding.snapshot or meta), "parts_total": total, "parts_confirmed": confirmed}
        if outcome.delivered:
            # The platform receipt must survive a local transcript failure.
            try:
                async with session.begin_nested():
                    await _append_conversation_message(session, window_id=wid, text=prefix, opportunity_id=oid)
                # Each confirmation writes the entire accepted prefix. Only a
                # successful projection supersedes an earlier pending repair.
                if binding.snapshot.get("projection_pending"):
                    binding.snapshot = {**binding.snapshot, "projection_pending": False}
            except Exception as exc:
                binding.snapshot = {**binding.snapshot, "projection_pending": True}
                logger.warning("主动联系待补录 opportunity=%s type=%s", oid, type(exc).__name__)

    snapshot = await runtime_window_snapshot(cast(ConfigService, config_reader), wid)
    try:
        result = await deliver_text(
            session, connector=connector, actor_id=row.actor_id, subject_id=row.subject_id,
            window_ref=window.platform_reference, text=body, turn_id=meta["turn_id"],
            typing_speed=snapshot.persona.typing_chars_per_second, instance_key=window.trusted_instance_key,
            before_send=check, delivery_allowed=allowed, on_part=progress,
            proactive={
                "source": "proactive", "opportunity_id": oid, "target_window_id": wid,
                "target_instance_id": window.trusted_instance_key[1] if window.trusted_instance_key else None,
                "contact_turn": meta["turn_id"], "contact_attempt": meta["turn_attempt"],
                "contact_body": digest(body), "account_digest": meta["account_digest"],
            },
        )
    except _ShareBlocked:
        raise
    except (Exception, asyncio.CancelledError) as exc:
        # Do not roll back earlier, committed parts, or release the opportunity
        # for another send after an indeterminate transport/transaction failure.
        await session.rollback()
        await session.refresh(row)
        await session.refresh(binding)
        if isinstance(exc, asyncio.CancelledError):
            raise
        logger.warning("对话投递中断 opportunity=%s type=%s", oid, type(exc).__name__)
        committed = binding.snapshot or {}
        count = committed.get("parts_confirmed", 0)
        return ("uncertain", f"已确认 {count} 段，后续投递结果待核对，请勿重发",
                row.delivery_operation_id, "uncertain")

    if result.delivered:
        return "sent", None, result.last_operation_id, result.receipt_state or "delivered"
    if result.uncertain:
        note = f"已确认 {result.parts_sent}/{result.parts_total} 段，第 {result.parts_sent + 1} 段回执待核对，请勿重发"
        return "uncertain", note, result.last_operation_id, "uncertain"
    reason = blocked or reason_text(result.reason_code, platform=True) or "平台未接受该段，未提供具体原因"
    note = f"已确认 {result.parts_sent}/{result.parts_total} 段，第 {result.parts_sent + 1} 段未发送成功。{reason}"
    if blocked and not result.parts_sent:
        row.last_gate_allowed = False
        row.last_gate_reasons = [note]
    return "failed", note, result.last_operation_id, "partial" if result.parts_sent else "failed"


def _records_message(row: ProactiveOpportunity) -> bool:
    return (
        row.related_memory_id is not None or row.kind == "public_link"
        or row.reason_code in {REASON_SCHEDULE_CONTACT, "action_test"}
    )


def _link_binding(window: Window, text: str | None) -> str:
    # 同一窗口可能更换账号。原链接只留摘要，供迟到的回执核对。
    return digest([target_fingerprint(window), window.platform_account_ref, text])


def _matches_projection(
    row: ProactiveOpportunity, window: Window, operation: Operation, receipt: DeliveryReceiptRow,
) -> bool:
    if row.kind != "public_link":
        return window.visibility == "subject_private"
    # 平台已确认的事实仍可结算。缺少投递时的绑定依据时，不能给当前受众补写正文。
    return (
        not window.archived
        and receipt.operation_id == operation.id and bool(receipt.platform_message_id)
        and window.visibility in {"subject_private", "group_scope"}
        and operation.payload.get("is_group") is (window.visibility == "group_scope")
        and operation.payload.get("link_binding") == _link_binding(window, row.draft_text)
    )


async def settle_reconciled_opportunity(
    session: AsyncSession, operation: Operation, receipt: DeliveryReceiptRow,
) -> None:
    """Apply a terminal platform receipt to the original opportunity once."""
    from ling.domains.proactive.service import ProactivityService

    data = operation.payload
    row = await session.scalar(select(ProactiveOpportunity).where(
        ProactiveOpportunity.id == data.get("opportunity_id"),
        ProactiveOpportunity.actor_id == operation.actor_id,
        ProactiveOpportunity.subject_id == operation.subject_id,
        ProactiveOpportunity.delivery_operation_id == operation.id,
        ProactiveOpportunity.state == "uncertain",
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        return
    state = "sent" if receipt.state in {"sent", "delivered"} else "failed"
    summary = None
    if data.get("contact_turn"):
        from ling.kernel.proactive.receipts import confirmed_parts, projection_target

        if receipt.operation_id != operation.id or receipt.channel != data.get("channel"):
            return
        binding = await session.get(ProactiveDraftBinding, row.id, populate_existing=True)
        if not binding or binding.state != "ready":
            return
        checked = await confirmed_parts(session, row, binding, operation)
        if not checked:
            return
        prefix, total = checked
        if state == "sent" and len(prefix) != data.get("part_ordinal"):
            return
        binding.snapshot = {**(binding.snapshot or {}), "parts_confirmed": len(prefix)}
        if prefix:
            row.sent_at = row.sent_at or utcnow()
            await _settle_daily_quota(session, opportunity_id=row.id, delivery_state="sent")
            window = await projection_target(session, row, binding, operation)
            if window is not None:
                try:
                    async with session.begin_nested():
                        await _append_conversation_message(
                            session, window_id=window.id, text="\n".join(prefix), opportunity_id=row.id,
                        )
                except Exception as exc:
                    binding.snapshot = {**binding.snapshot, "projection_pending": True}
                    logger.warning("迟到回执待补记 type=%s", type(exc).__name__)
        complete = len(prefix) == total
        state = "sent" if complete else "failed"
        summary = f"平台已确认 {len(prefix)}/{total} 段" + ("" if complete else "，其余未确认，已停止发送")
        row.rejected_reason = None if complete else summary
    elif state == "sent":
        row.rejected_reason = None
        if _records_message(row) and row.draft_text and row.target_window_id == data.get("target_window_id"):
            window = await session.get(
                Window, row.target_window_id, populate_existing=True, with_for_update=row.kind == "public_link",
            ) if row.target_window_id else None
            if (
                window is not None and window.actor_id == row.actor_id and window.subject_id == row.subject_id
                and window.platform_reference == data.get("window_ref") and window.channel == receipt.channel
                and _matches_projection(row, window, operation, receipt)
            ):
                await _append_conversation_message(
                    session, window_id=window.id, text=row.draft_text, opportunity_id=row.id,
                )
    await ProactivityService(session, actor_id=row.actor_id).mark(
        row.id, state=state, reason=(summary or "平台最终确认投递失败") if state == "failed" else None,
        delivery_state="partial" if state == "failed" and row.sent_at else receipt.state,
    )
    if row.reason_code == "action_test":
        record = await session.get(Operation, row.id, with_for_update=True)
        if record and record.kind == "action_test" and record.actor_id == row.actor_id:
            record.state = "ok" if state == "sent" else "failed"
            record.detail = summary or ("平台最终确认投递失败" if state == "failed" else "平台已确认接收")
    await _settle_daily_quota(session, opportunity_id=row.id, delivery_state=state)
    await _set_claim_result(session, opportunity_id=row.id, state=state)


async def _repair_transcripts(session: AsyncSession, actor_id: str) -> None:
    """Project local receipts only. No model, connector or delivery call on recovery."""
    from ling.kernel.proactive.receipts import confirmed_parts, projection_target

    pending = (await session.execute(
        select(ProactiveOpportunity, ProactiveDraftBinding, Operation)
        .join(ProactiveDraftBinding, ProactiveDraftBinding.opportunity_id == ProactiveOpportunity.id)
        .join(Operation, Operation.id == ProactiveOpportunity.delivery_operation_id)
        .where(ProactiveOpportunity.actor_id == actor_id,
               ProactiveDraftBinding.snapshot["projection_pending"].as_boolean().is_(True))
        .order_by(ProactiveDraftBinding.updated_at).limit(MAX_PER_ROUND)
        .with_for_update(skip_locked=True)
    )).all()
    for row, binding, op in pending:
        try:
            async with session.begin_nested():
                parts = await confirmed_parts(session, row, binding, op)
                window = await projection_target(session, row, binding, op)
                if not window or not parts or not parts[0]:
                    continue
                await _append_conversation_message(
                    session, window_id=window.id, text="\n".join(parts[0]), opportunity_id=row.id,
                )
                binding.snapshot = {**binding.snapshot, "projection_pending": False}
                if row.reason_code == "action_test" and len(parts[0]) == parts[1]:
                    record = await session.get(Operation, row.id, with_for_update=True)
                    if record and record.actor_id == actor_id and record.kind == "action_test" and record.state == "ok":
                        record.detail = f"平台已接受 {parts[1]}/{parts[1]} 段"
        except Exception as exc:
            logger.warning("暂时无法补录主动联系 type=%s", type(exc).__name__)
    if pending:
        await session.commit()


async def _append_conversation_message(
    session: AsyncSession, *, window_id: str, text: str, opportunity_id: str
) -> str | None:
    """把主动消息落成会话里的一条她的消息。

    `origin=simulated` 标明这是**模拟生成**的内容（不是真实经历、不是用户的
    话），前端与审计据此区分"她主动说的"和"用户问出来的"。
    """
    from ling.contracts.v1 import Origin
    from ling.domains.conversation.service import ConversationService

    conversation = ConversationService(session)
    binding = await session.get(ProactiveDraftBinding, opportunity_id)
    references: list[str] = []
    window = None
    if binding and binding.target_window_id == window_id:
        context = (binding.snapshot or {}).get("activity_context") or {}
        if context.get("segment") or "turn_sources" in (binding.snapshot or {}):
            from ling.domains.proactive.binding import target_fingerprint

            # A receipt can arrive after the conversation was reassigned.
            window = await session.get(Window, window_id, populate_existing=True, with_for_update=True)
            if not window or target_fingerprint(window) != (binding.snapshot or {}).get("target_fingerprint"):
                return None
        from ling.domains.proactive.binding import dialogue_sources

        references = dialogue_sources(binding.snapshot or {})
    meta = (binding.snapshot or {}) if binding and binding.target_window_id == window_id else {}
    reserved = meta.get("message_id")
    if reserved and meta.get("turn_id"):
        if not window or meta.get("account_digest") != digest(window.platform_account_ref):
            return None
        prior = await session.get(Message, reserved, with_for_update=True, populate_existing=True)
        if prior is not None:
            if (prior.window_id == window_id and prior.turn_id == meta["turn_id"]
                    and prior.attempt == meta["turn_attempt"] and prior.role == "actor"
                    and not (prior.retracted_at or prior.recalled_at or prior.memory_hidden_at)
                    and text.startswith(prior.text + "\n")):
                prior.text = text
            return None
    message = await conversation.add_message(
        window_id, role="actor", text=text, origin=Origin.simulated, context_sources=references,
        turn_id=meta.get("turn_id"), attempt=meta.get("turn_attempt", 1),
        model_label=meta.get("model_label"), _reserved_id=reserved,
    )
    saved = await session.get(Message, message.message_id)
    if saved is not None:
        saved.delivery_confirmed_at = utcnow()
    logger.info(
        "主动消息已落库 window=%s message=%s opportunity=%s",
        window_id,
        message.message_id,
        opportunity_id,
    )
    return message.message_id


__all__ = [
    "MAX_PER_ROUND",
    "ProactivePreSendGuardResult",
    "dispatch_pending",
    "guard_proactive_pre_send",
    "settle_proactive_ledger_attempt",
    "web_followup_current",
]
