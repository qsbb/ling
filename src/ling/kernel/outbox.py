"""outbox 幂等投递的小工具（**无状态、不碰数据库**）。

## 为什么单独成模块

`worker.py` 里一直有一个 `_like_prefix`：把字面量转成 LIKE 前缀模式，
必须转义 ``%`` / ``_`` / ``\\``——否则 ``actor_ling`` 里的下划线会被当成
"任意一个字符"，``actorXling`` 的事件也会被算进同一个作业。

现在**不止 worker** 要用它了：手动生成日程（`domains/agenda/outline_jobs.py`）
也要按"同一天的 outbox 事件"判断是否在途。继续放着就会有人从 worker
import 一个下划线开头的私有函数——跨模块依赖私有名的那天，改它的形状
不会有任何调用点报错。放到这里之后，"幂等键怎么拼"只有一处实现。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from ling.domains.media.stickers import StickerStore, select_sticker_for_channel
from ling.kernel.cadence import (
    DeliveryChunk,
    compute_channel_response_delay_ms,
    plan_delivery_chunks,
)
from ling.kernel.idempotent_delivery import (
    DeliveryLedgerStore,
    PreSendAuthSnapshot,
    verify_pre_send_auth,
)

logger = logging.getLogger("ling.kernel.outbox")

STICKERS_FILENAME = "stickers.json"
DELIVERY_LEDGER_FILENAME = "delivery_ledger.json"

_MOOD_TO_STICKER_EMOTION: dict[str, str] = {
    "happy": "happy",
    "开心": "happy",
    "高兴": "happy",
    "轻快": "happy",
    "愉快": "happy",
    "playful": "playful",
    "调皮": "playful",
    "俏皮": "playful",
    "speechless": "speechless",
    "无语": "speechless",
    "confused": "confused",
    "困惑": "confused",
    "迷茫": "confused",
    "shy": "shy",
    "害羞": "shy",
    "goodnight": "goodnight",
    "晚安": "goodnight",
    "困": "goodnight",
    "疲惫": "goodnight",
    "略疲惫": "goodnight",
    "cheer": "cheer",
    "加油": "cheer",
    "鼓励": "cheer",
}


def like_prefix(value: str) -> str:
    """把字面量变成 LIKE 前缀模式（转义 ``%`` / ``_`` / ``\\``）。"""
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def attach_channel_sticker(
    *,
    data_dir: Path,
    channel: str,
    mood_label: str,
    seed: int = 0,
) -> dict[str, str] | None:
    """按 7 平台能力矩阵与情绪标签安全选择外发表情包（不支持的平台严格返回 None）。"""
    cleaned_mood = (mood_label or "").strip().lower()
    emotion = _MOOD_TO_STICKER_EMOTION.get(cleaned_mood)
    if not emotion:
        return None
    try:
        store = StickerStore(Path(data_dir) / STICKERS_FILENAME)
        record = select_sticker_for_channel(
            store,
            channel=channel,
            emotion=emotion,
            seed=seed,
        )
        return record.to_dict() if record is not None else None
    except Exception as exc:  # noqa: BLE001 - 表情包选择失败静默降级
        logger.debug("外发表情包选择失败 channel=%s type=%s", channel, type(exc).__name__)
        return None


@dataclass(frozen=True)
class ReliableOutboundPlan:
    """出站可靠投递与多气泡节律规划结果。"""

    allowed: bool
    reason: str
    delivery_key: str
    channel_delay_ms: int = 0
    chunks: tuple[DeliveryChunk, ...] = ()
    ledger_claimed: bool = False


def prepare_reliable_outbound_plan(
    *,
    delivery_key: str,
    text: str,
    channel: str,
    kind: str = "reply",
    auth_snapshot: PreSendAuthSnapshot | None = None,
    ledger: DeliveryLedgerStore | None = None,
    mode: Literal["instant", "gentle", "realistic"] = "instant",
    social_battery: float = 0.8,
    arousal: float = 0.4,
    is_busy: bool = False,
    user_urgent: bool = False,
    supports_multi_bubble: bool = True,
    now: datetime | None = None,
) -> ReliableOutboundPlan:
    """在发送前依次校验授权快照、幂等账本认领与通道多气泡节律。

    - 撤回/断连/人格漂移/窗口漂移 → 立即中止（``allowed=False``），不消耗账本键；
    - 账本键已处于 ``sent`` / ``inflight`` / ``unknown_timeout`` / ``interrupted`` →
      绝不重放（``allowed=False, reason=<status>``）；
    - 通过后按渠道计算响应延迟（Web 或 ``instant`` 为 0ms；异步 IM 遵循 ``mode`` 与电量）
      并生成引号/括号安全的多气泡发送计划。
    """
    snap = auth_snapshot if auth_snapshot is not None else PreSendAuthSnapshot()
    auth_ok, auth_reason = verify_pre_send_auth(snap)
    if not auth_ok:
        return ReliableOutboundPlan(
            allowed=False,
            reason=auth_reason,
            delivery_key=delivery_key,
            channel_delay_ms=0,
            chunks=(),
            ledger_claimed=False,
        )

    ledger_claimed = False
    if ledger is not None:
        try:
            claimed, claim_reason = ledger.begin_attempt(
                delivery_key, kind=kind, now=now
            )
        except Exception as exc:  # noqa: BLE001 - 账本不可用时 fail-closed，宁停不重发
            logger.warning(
                "投递账本认领失败，中止发送 key=%s type=%s",
                delivery_key,
                type(exc).__name__,
            )
            return ReliableOutboundPlan(
                allowed=False,
                reason=f"ledger_error:{type(exc).__name__}",
                delivery_key=delivery_key,
                channel_delay_ms=0,
                chunks=(),
                ledger_claimed=False,
            )
        if not claimed:
            return ReliableOutboundPlan(
                allowed=False,
                reason=claim_reason,
                delivery_key=delivery_key,
                channel_delay_ms=0,
                chunks=(),
                ledger_claimed=False,
            )
        ledger_claimed = True

    channel_delay_ms = compute_channel_response_delay_ms(
        channel=channel,
        mode=mode,
        social_battery=social_battery,
        is_busy=is_busy,
        user_urgent=user_urgent,
    )
    chunks = tuple(
        plan_delivery_chunks(
            text,
            social_battery=social_battery,
            arousal=arousal,
            supports_multi_bubble=supports_multi_bubble,
        )
    )
    return ReliableOutboundPlan(
        allowed=True,
        reason="ok",
        delivery_key=delivery_key,
        channel_delay_ms=channel_delay_ms,
        chunks=chunks,
        ledger_claimed=ledger_claimed,
    )


def settle_reliable_outbound_attempt(
    ledger: DeliveryLedgerStore | None,
    *,
    delivery_key: str,
    outcome: Literal["sent", "failed_retryable", "unknown_timeout"],
    reason: str = "",
) -> None:
    """将已认领的出站尝试结算到幂等账本。``unknown_timeout`` 永不可重放。"""
    if ledger is None:
        return
    if outcome == "sent":
        ledger.mark_sent(delivery_key)
    elif outcome == "failed_retryable":
        ledger.mark_failed_retryable(delivery_key, reason or "failed_retryable")
    elif outcome == "unknown_timeout":
        ledger.mark_unknown_timeout(delivery_key, reason or "unknown_timeout")
    else:
        raise ValueError(f"unsupported outbound delivery outcome: {outcome!r}")


__all__ = [
    "DELIVERY_LEDGER_FILENAME",
    "STICKERS_FILENAME",
    "ReliableOutboundPlan",
    "attach_channel_sticker",
    "like_prefix",
    "prepare_reliable_outbound_plan",
    "settle_reliable_outbound_attempt",
]
