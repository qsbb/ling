"""后台视频按请求记录调用和用量，供应商额度由模型路由统一处理。

预留、认领和结清保留独立回执。预估用量只供统计，失败不会阻止后续新任务。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ling.domains import behavior_calls

logger = logging.getLogger("ling.domains.media.budget")

#: 预算表里的 kind。与日程的 outline/refine 分开计，互不挪用。
VIDEO_WATCH_KIND = "video_watch"

#: 单次后台读取的预留上界。
#:
#: 输入按"抽帧 + 提示"估：视频描述拿固定帧数（见 `video.py`），一帧的视觉
#: token 上界乘以帧数再加提示开销。输出是描述文本，比大纲短得多。
#: 这两个数是**预留**不是限额——实际用量由 `actual_tokens` 记录。
VIDEO_RESERVED_INPUT_TOKENS = 4000
VIDEO_RESERVED_OUTPUT_TOKENS = 800

#: 预留的默认恢复时间。调用方根据本次取件和模型时限延长占用。
VIDEO_LEASE_SECONDS = 240.0


@dataclass(frozen=True)
class ReservationResult:
    """预留结果。`call_id` 非空才算拿到。"""

    call_id: str | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.call_id is not None


async def reserve_video_call(
    session: AsyncSession,
    *,
    actor_id: str,
    idempotency_key: str,
    now: datetime | None = None,
    lease_owner: str = "media-worker",
    lease_seconds: float = VIDEO_LEASE_SECONDS,
    plan_day: date | None = None,
) -> ReservationResult:
    """为一次后台视频模型调用登记预留。拿不到返回 `reason`（人话）。

    调用方负责提交事务。
    """
    moment = now or datetime.now(UTC)
    day = plan_day or moment.date()
    reservation = await behavior_calls.reserve(
        session, actor_id=actor_id,
        kind=VIDEO_WATCH_KIND,
        plan_day=day,
        idempotency_key=idempotency_key,
        now=moment,
        lease_owner=lease_owner,
        max_calls=None,
        daily_token_budget=None,
        reserved_input_tokens=VIDEO_RESERVED_INPUT_TOKENS,
        reserved_output_tokens=VIDEO_RESERVED_OUTPUT_TOKENS,
        lease_seconds=max(VIDEO_LEASE_SECONDS, lease_seconds),
    )
    if reservation is None:
        logger.info("后台视频预留冲突 actor=%s key=%s", actor_id, idempotency_key)
        return ReservationResult(reason="视频读取任务正在处理，请稍后重试")

    return ReservationResult(call_id=reservation.call_id)


async def finish_video_call(
    session: AsyncSession,
    *,
    call_id: str,
    state: str,
    actual_tokens: int | None = None,
    error_code: str | None = None,
) -> None:
    """记录实际状态和可核实的用量，未知用量保持为空。"""
    await behavior_calls.finish(
        session,
        call_id=call_id,
        state=state,
        actual_tokens=actual_tokens,
        error_code=error_code,
    )


__all__ = [
    "VIDEO_LEASE_SECONDS",
    "VIDEO_RESERVED_INPUT_TOKENS",
    "VIDEO_RESERVED_OUTPUT_TOKENS",
    "VIDEO_WATCH_KIND",
    "ReservationResult",
    "finish_video_call",
    "reserve_video_call",
]
