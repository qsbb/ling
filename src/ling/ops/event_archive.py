"""Non-blocking, bounded console event projection shared by API and worker."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, insert, select, text

from ling.api.observability import _ROUTE_ACTIONS
from ling.audit import _AUDIT_MESSAGES, _SECURITY_MESSAGES
from ling.infra.db import independent_session_scope, session_scope
from ling.infra.models import ConsoleEvent
from ling.logging_setup import ContextFilter
from ling.ops import diagnostics as diag

RETENTION = 20000
BATCH = 256


# A persistent record is built entirely from controlled labels and typed fields.
# Never call getMessage() here. Even correctly redacted in-memory behavior entries
# may include nicknames, conversations, or exception details.
_LABELS = {
    **{f"audit_{key}": value for key, value in _AUDIT_MESSAGES.items()},
    **{f"security_{key}": value for key, value in _SECURITY_MESSAGES.items()},
    "http_request_completed": "请求已处理",
    "http_request_failed": "请求处理异常",
    "attention_watch": "群聊查看记录",
    "attention_tick_completed": "群聊轮询已完成",
    "attention_tick_skipped": "群聊轮询已跳过",
    "attention_window_polled": "已检查群聊窗口",
    "inbound_received": "已接收消息",
    "followup_record_failed": "后续处理记录失败",
    "identity_auto_registered": "已自动登记身份",
    "life_plan_retired": "生活计划已结束",
    "life_plan_skipped": "已跳过生活计划",
    "life_plans_proposed": "已提出生活计划",
    "media_evidence_record_failed": "媒体登记失败",
    "proactive_draft_skipped": "已跳过主动联系草稿",
    "quote_degraded": "引用已降级",
    "replan_notice": "日程调整通知",
    "schedule_seam_checked": "日程衔接已检查",
    "shared_video_observation": "共享视频观察",
    "turn_light_interactions": "本轮轻互动",
    "video_quota_exhausted": "视频额度已用完",
    "video_watch_skipped": "已跳过视频",
    "video_watched": "已查看视频",
    "bound_group_intake_paused": "OneBot 群消息接收已暂停，未入库。请核对已绑定实例的群消息恢复配置。",
    "inbound_ticketed": "消息进入待看队列",
    "group_interest_decided": "已判断群聊参与意愿",
    "turn_started": "轮次开始",
    "context_compiled": "上下文已装配",
    "turn_completed": "轮次结束",
    "reply_decision_made": "已决定如何回复",
    "reply_decision_pending": "待决定如何回复",
    "reply_deferred": "已延后回复",
    "reply_defer_rejected": "延后回复未获准",
    "private_reply_interrupted": "私聊回复被打断",
    "delivery_aborted": "投递中止",
    "delivery_failed": "投递未确认",
    "delivery_reconciled": "已对账",
    "delivery_uncertain_skipped": "前次投递结果未知，已跳过",
    "direct_inbound_first_part_confirmed": "首段获渠道确认",
    "direct_inbound_generation_started": "开始生成",
    "platform_message_id_record_failed": "平台消息编号记录失败",
    "worker_provider_unreachable": "模型服务不可达",
    "memory_extract_degraded": "记忆提炼已降级",
    "memory_archive_import_timing": "记忆导入耗时",
    "dashboard_sections_read": "总览分区读取完成",
    "upstream_fallback": "已切换备用服务",
    "sticker_not_delivered": "表情未确认送达",
    "sticker_skipped": "表情发送已跳过",
    "speech_reply": "语音回复记录",
    "proactive_dispatched": "主动联系投递",
    "proactive_dispatch_skipped": "主动联系已跳过",
    "message_retracted_after_seen": "消息在已读后撤回",
    "message_retracted_unseen": "未读消息已撤回",
}
_KINDS = {
    "behavior": "行为记录",
    "security": "安全记录",
    "audit": "审计记录",
    "runtime": "运行记录",
}
_OUTCOMES = {
    "delivered": "已送达",
    "silence": "未接话",
    "partial_delivery": "部分送达",
    "reply_not_delivered": "未送达",
    "reply_delivery_uncertain": "未确认送达",
    "deferred_attention": "待查看",
    "defer_and_watch": "稍后合并查看",
    "rejected": "未受理",
    "media_recorded": "已记录媒体",
    "light_react": "轻互动",
    "failed": "失败",
    "denied": "被拒绝",
}
_SOURCES = frozenset(
    [
        "api.access",
        "api.chat",
        "api.dashboard",
        "api.health",
        "api.media",
        "api.onebot",
        "api.qqbot",
        "api.version",
        "app",
        "audit",
        "behavior",
        "capabilities.speech_delivery",
        "capabilities.voice_reply",
        "conversation",
        "domains.agenda",
        "domains.attention",
        "domains.conversation",
        "domains.fallback",
        "domains.identity",
        "domains.media",
        "domains.memory",
        "domains.persona",
        "domains.proactive",
        "domains.speech",
        "domains.world",
        "kernel.access",
        "kernel.attention_tickets",
        "kernel.autonomy",
        "kernel.bridge",
        "kernel.connector_runtime",
        "kernel.context",
        "kernel.inbound",
        "kernel.living_hooks",
        "kernel.onebot_recovery",
        "kernel.outbox",
        "kernel.quotes",
        "kernel.turn",
        "logging",
        "models.quota",
        "models.router",
        "security",
        "settings",
        "worker",
    ]
)
_IDS = {
    "trace_id": re.compile(r"[0-9a-fA-F]{8,64}"),
    "turn_id": re.compile(r"turn_[0-9a-f]{24}"),
    "session_id": re.compile(r"(?:win|sess)_[0-9a-f]{24}"),
}
_METRICS = ("duration_ms", "elapsed_ms", "status_code", "count", "parts_total", "parts_sent")


def _source(name: str) -> str:
    # Keep a known namespace even when its suffix is a dynamically chosen identifier.
    source = name.removeprefix("ling.")
    while source:
        if source in _SOURCES:
            return f"ling.{source}"
        source = source.rpartition(".")[0]
    return "ling"


def _project(record: logging.LogRecord, process: str) -> dict[str, Any]:
    raw = getattr(record, "attributes", None)
    attrs = raw if isinstance(raw, dict) else {}
    kind = attrs.get("log_kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        kind = "runtime"
    event = getattr(record, "event_name", None)
    if not isinstance(event, str):
        event = ""
    level = (
        "error"
        if record.levelno >= logging.ERROR
        else ("warning" if record.levelno >= logging.WARNING else "info")
    )
    message = _LABELS.get(event, _KINDS[kind])
    if event in ("http_request_completed", "http_request_failed"):
        action = _ROUTE_ACTIONS.get(
            (attrs.get("http.request.method", ""), attrs.get("http.route", ""))
        )
        if action:
            message = action
        code = attrs.get("http.response.status_code")
        if type(code) is int and 100 <= code <= 599:
            message += f" · {code}"
    elif event in ("turn_completed", "inbound_received"):
        outcome = _OUTCOMES.get(attrs.get("outcome", ""))
        if outcome:
            message += f" · {outcome}"
    elif record.name == "ling.worker" and record.msg == "%s异常: %s":
        message = "后台任务执行异常"
    data: dict[str, Any] = {
        "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
        "level": level,
        "logger": _source(record.name),
        "kind": kind,
        "message": message,
        "process": process,
    }
    structured = getattr(record, "diagnostic", None)
    if record.name == "ling.diagnostics" and isinstance(structured, dict):
        data.update(diag.projection(**structured), event_name="diagnostic", logger=record.name)
        return data
    context = diag.current()
    if context.get("owner_only"):
        data["owner_only"] = True
    if event in _LABELS:
        data["event_name"] = event
    for key, pattern in _IDS.items():
        value = getattr(record, key, None) or attrs.get(key)
        if key == "session_id" and not value:
            value = attrs.get("window_id")
        if isinstance(value, str) and pattern.fullmatch(value):
            data[key] = value
    metrics = {}
    for key in _METRICS:
        value = attrs.get(key)
        if key == "status_code" and value is None:
            value = attrs.get("http.response.status_code")
        if (type(value) is int or type(value) is float) and 0 <= value <= 2**53 - 1:
            metrics[key] = value
    if metrics:
        data["attributes"] = metrics
    if event in ("http_request_completed", "http_request_failed"):
        status = metrics.get("status_code")
        summary = diag.projection(
            "api", "http", "failed" if level != "info" else "succeeded",
            stage="response", code="http_error" if level != "info" else "",
            http_status=status, duration_ms=metrics.get("duration_ms"),
            operation_id=context.get("operation_id"), owner_only=context.get("owner_only", False),
        )
        data.update(summary)
        # Only known route templates participate. Never hash an unmatched private URL.
        method, template = attrs.get("http.request.method"), attrs.get("http.route")
        if (method, template) in _ROUTE_ACTIONS:
            data["route_id"] = diag.digest_ref(f"{method} {template}")
        data["message"] = message
    elif event in _LABELS or level != "info":
        # The presence of a log line alone cannot prove success or failure.
        summary = diag.projection(
            "service", "runtime", "observed", stage=data.get("event_name") or kind,
            operation_id=context.get("operation_id"), owner_only=context.get("owner_only", False),
            duration_ms=metrics.get("duration_ms"), count=metrics.get("count"),
        )
        data.update(summary)
        data["message"] = message
    return data


def _prepare(row: dict[str, Any]) -> dict[str, Any]:
    data = row["payload"]
    return {
        **row, "owner_only": data.get("owner_only", False),
        "diag_time": datetime.fromisoformat(data["timestamp"]),
        "diag_operation": data.get("operation_id"),
        "diag_group": diag.fingerprint(data),
    }


async def _trim(session: Any) -> None:
    # Separate ceilings prevent normal traffic from evicting failure evidence.
    now = datetime.now(UTC)
    for condition, days, cap in (
        (ConsoleEvent.diag_group.is_not(None), 30, 100_000),
        (ConsoleEvent.diag_group.is_(None) & ConsoleEvent.diag_operation.is_not(None), 14, 200_000),
        (ConsoleEvent.diag_operation.is_(None) & ConsoleEvent.diag_group.is_(None), 7, RETENTION),
    ):
        expired = ConsoleEvent.diag_time < now - timedelta(days=days)
        boundary = await session.scalar(
            select(ConsoleEvent.cursor).where(condition).order_by(ConsoleEvent.cursor.desc()).offset(cap).limit(1)
        )
        if boundary is not None:
            expired = expired | (ConsoleEvent.cursor <= boundary)
        await session.execute(delete(ConsoleEvent).where(condition, expired))


class ArchiveHandler(logging.Handler):
    def __init__(self, process: str) -> None:
        super().__init__(logging.INFO)
        self.process = process if process in ("api", "worker") else "unknown"
        self.queue: deque[dict[str, Any]] = deque(maxlen=2048)
        self.lost = 0
        self._clean_after = 0.0
        self.addFilter(ContextFilter(archive=True))

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "buffer_exclude", False) or not record.name.startswith("ling."):
            return
        try:
            if (getattr(record, "event_name", None) == "inbound_received"
                    and getattr(record, "attributes", {}).get("attributes", {}).get("diagnosed") is True):
                return
            data = _project(record, self.process)
            if len(self.queue) == self.queue.maxlen:
                self.lost += 1
            self.queue.append({"levelno": record.levelno, "payload": data})
        except Exception:
            self.lost += 1

    async def flush_batch(self) -> None:
        self.acquire()
        try:
            batch = [self.queue.popleft() for _ in range(min(BATCH, len(self.queue)))]
            lost, self.lost = self.lost, 0
        finally:
            self.release()
        if not batch and not lost:
            return
        if lost:
            batch.insert(
                0,
                dict(
                    levelno=30,
                    payload=dict(
                        process=self.process,
                        timestamp=datetime.now(UTC).isoformat(),
                        logger="ling.ops.archive",
                        kind="runtime",
                        level="warning",
                        message=f"归档中断，缺少 {lost} 条事件",
                        event_name="archive_gap",
                    ),
                ),
            )
        try:
            async with asyncio.timeout(3), independent_session_scope() as session:
                # Sequence allocation alone would let a later commit hide an earlier one.
                await session.execute(text("SELECT pg_advisory_xact_lock(710238175291)"))
                await session.execute(insert(ConsoleEvent), [_prepare(row) for row in batch])
        except Exception:
            self.acquire()
            try:
                self.lost += len(batch) + max(0, lost - 1)
            finally:
                self.release()
            return

        # Retention must never roll back a committed batch or occupy the writer's lock.
        loop = asyncio.get_running_loop()
        if loop.time() >= self._clean_after:
            self._clean_after = loop.time() + 60
            try:
                async with asyncio.timeout(3), session_scope() as cleanup:
                    if await cleanup.scalar(text("SELECT pg_try_advisory_xact_lock(710238175292)")):
                        await _trim(cleanup)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "归档清理本轮未完成（%s），已保留新增事件", type(exc).__name__,
                    extra={"buffer_exclude": True},
                )


@asynccontextmanager
async def archive_events(process: str) -> AsyncIterator[None]:
    handler = ArchiveHandler(process)
    root = logging.getLogger()
    root.addHandler(handler)
    stop = asyncio.Event()

    async def write() -> None:
        while not stop.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=1)
            await handler.flush_batch()

    task = asyncio.create_task(write(), name="console-archive")
    try:
        yield
    finally:
        root.removeHandler(handler)
        stop.set()
        await task
        while handler.queue:
            await handler.flush_batch()
