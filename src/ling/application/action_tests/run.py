"""Summaries only in the operation ledger. Model output and audio live in the response."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from time import monotonic

from sqlalchemy import exists, func, select

from ling.application.action_tests.catalog import CHAT, INTENTS, MATERIALS, Target, key, targets
from ling.domains.speech.transcription import lock_scope
from ling.infra.db import session_scope
from ling.infra.models import Operation, ProactiveOpportunity, utcnow
from ling.kernel.private_practice import emergency_stopped

KIND = "action_test"


@dataclass
class Run:
    feature: str
    id: str
    target: Target | None
    steps: list[str] = field(default_factory=list)
    output: list[dict] = field(default_factory=list)
    started: float = field(default_factory=monotonic)
    called: bool = False
    dispatching: bool = False

    def show(self, label, text):
        if text:
            self.output.append({"label": label, "text": str(text)})

    def result(self, status, summary, **extra):
        return dict(
            status=status,
            summary=summary,
            steps=self.steps,
            output=self.output,
            elapsed_ms=round(1000 * (monotonic() - self.started)),
            **extra,
        )

    def block(self, reason):
        return self.result("blocked", reason)


async def perform(app, settings, config, run):
    if emergency_stopped(settings):
        return run.block("紧急停止已开启")
    if run.feature == "tts":
        from .media import synthesize

        return await synthesize(settings, config, run)
    if run.feature in MATERIALS.values():
        from .media import describe

        return await describe(app, settings, config, run)
    if run.feature in CHAT:
        from .dialogue import contact

        return await contact(app, settings, config, run)
    from .life import activity

    return await activity(app, settings, run)


async def outcome(actor, request_id):
    """Only return settlement facts. Never replay a prompt or execute a request here."""
    async with session_scope() as db:
        record = await db.get(Operation, "at_" + key(actor, request_id)[:40])
        if not record or record.kind != KIND or record.actor_id != actor:
            return dict(status="unknown", summary="未查到本次记录，请核对会话或调用记录")
        status = record.state
        if status == "running":
            return dict(status="unknown", summary="仍在处理中，请稍后核对")
        return dict(
            status=status,
            summary=record.detail
            or {
                "ok": "本次处理已完成",
                "blocked": "未通过执行条件",
                "missed": "未触发所选功能",
                "failed": "本次调用失败",
                "unknown": "处理结果仍未确认，请勿重复执行",
            }[status],
        )


async def execute(app, settings, config, feature: str, request_id: str, target_id: str | None):
    actor = settings.actor_id
    run = Run(feature, "at_" + key(actor, request_id)[:40], None)
    if feature not in INTENTS or feature == "image":
        return run.block("该功能没有自主调用入口")
    if feature in CHAT or feature in MATERIALS.values():
        options = (await targets(settings, feature))[feature]
        run.target = next((x for x in options if x.id == target_id), None)
        if not run.target:
            return run.block("目标、材料或授权已变化，请刷新后重新选择")
    elif target_id is not None:
        return run.block("该功能不接受会话目标")
    # Serialize only the reservation. Never hold the actor lock across provider I/O.
    scope = key(
        actor, "contact" if feature in CHAT else feature, run.target.window if run.target else ""
    )
    async with session_scope() as db:
        await lock_scope(db, "action-tests:" + actor)
        previous = await db.get(Operation, run.id)
        if previous is not None:
            return run.result("unknown", "该请求已受理，不重复执行")
        unsettled = exists().where(
            ProactiveOpportunity.id == Operation.id,
            ProactiveOpportunity.actor_id == actor,
            ProactiveOpportunity.state.in_(("dispatching", "uncertain")),
        )
        current = await db.scalar(
            select(Operation.id)
            .where(
                Operation.actor_id == actor,
                Operation.kind == KIND,
                Operation.payload["scope"].as_string() == scope,
                (
                    (Operation.state == "running")
                    & (Operation.updated_at > utcnow() - timedelta(minutes=30))
                )
                | unsettled,
            )
            .limit(1)
        )
        if current:
            return run.block("已有请求处理中或等待回执，请先核对调用记录")
        reservation = dict(
            id=run.id,
            actor_id=actor,
            kind=KIND,
            payload={"feature": feature, "scope": scope},
            created_at=utcnow(),
        )
        db.add(Operation(**reservation, state="running"))
    try:
        result = await perform(app, settings, config, run)
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "功能测试未完成 feature=%s type=%s", feature, type(exc).__name__
        )
        if run.dispatching:
            result = run.result("unknown", "对话处理结果未确认，请核对会话与投递记录")
        elif run.called:
            result = run.result("failed", "调用未完成，请检查模型和工具配置")
        else:
            result = run.block("未能启动，请检查当前配置与授权")
    async with session_scope() as db:
        record = await db.get(Operation, run.id, with_for_update=True)
        if record is None:
            # Restore only the replay guard, without overwriting a concurrent reservation.
            await lock_scope(db, "action-tests:" + actor)
            if await db.get(Operation, run.id) is None:
                db.add(Operation(**reservation, state="unknown"))
            return run.result("unknown", "原测试记录已丢失，请核对会话或调用记录，勿重复执行")
        if (
            record.actor_id != actor
            or record.kind != KIND
            or record.created_at != reservation["created_at"]
            or record.payload != reservation["payload"]
        ):
            return run.result("unknown", "原测试记录已变更，请核对会话或调用记录，勿重复执行")
        if record.state != "running":
            # A late platform receipt may have settled between dispatch and this transaction.
            return run.result(record.state, record.detail or "平台已确认接收")
        record.state = result["status"]
        if record.state == "failed":
            record.detail = result["summary"]
    return result


async def failures(actor):
    from ling.capabilities.tools import MEDIA_WATCH_VIDEO_TOOL_ID
    from ling.domains.media.service import DOWNLOAD_RETRY_DELAYS, VISION_RETRY_DELAYS
    from ling.infra.asr_jobs import AsrJob
    from ling.infra.models import (
        DeliveryReceiptRow,
        MediaEvidenceRow,
        MediaReadJob,
        Message,
        PromptSnapshot,
        SpeechSynthesisJob,
        Turn,
        Window,
    )

    from .catalog import visible_windows
    from .dialogue import TOOLS

    now = utcnow()
    since = now - timedelta(hours=24)
    events = {}

    def add(feature, at, reason, source="日常"):
        if since < at <= now and feature in INTENTS:
            events.setdefault(feature, []).append(dict(at=at, reason=reason, source=source))

    async with session_scope() as db:
        for row in await db.scalars(
            select(Operation).where(
                Operation.actor_id == actor,
                Operation.kind.in_((KIND, "activity_failure")),
                Operation.updated_at > since,
                Operation.state == "failed",
            )
        ):
            add(
                row.payload["feature"],
                row.updated_at,
                row.detail or "执行失败",
                "功能测试" if row.kind == KIND else "日常",
            )
        mapping = {tool: feature for feature, tools in TOOLS.items() for tool in tools}
        mapping[MEDIA_WATCH_VIDEO_TOOL_ID] = "video"
        executed = PromptSnapshot.payload["tool_evidence"]["executed"]
        rows = await db.execute(
            select(Turn.updated_at, executed)
            .join_from(Turn, PromptSnapshot, PromptSnapshot.turn_id == Turn.id)
            .join(Window, Window.id == Turn.window_id)
            .where(
                *visible_windows(actor),
                PromptSnapshot.actor_id == actor,
                Turn.updated_at > since,
                Turn.state.in_(("failed", "completed")),
                ~Turn.id.startswith("turn_at_", autoescape=True),
                executed.is_not(None),
            )
        )
        for at, calls in rows:
            if not isinstance(calls, list):
                continue
            # Provider retries settle within one executed tool call. A web search
            # can switch providers for one query. Other calls are independent.
            web = None
            for call in calls:
                if not isinstance(call, dict) or not (feature := mapping.get(call.get("tool_id"))):
                    continue
                state = call.get("outcome")
                if feature == "web" and call.get("search_state") not in {"open", "unreadable"}:
                    web = state
                elif state in {"failed", "timeout"}:
                    add(feature, at, "工具调用超时" if state == "timeout" else "工具执行失败")
            if web in {"timeout", "failed"}:
                add("web", at, "搜索超时" if web == "timeout" else "搜索失败")
        for row in await db.scalars(
            select(MediaEvidenceRow)
            .join(Window, Window.id == MediaEvidenceRow.window_id)
            .where(
                *visible_windows(actor),
                MediaEvidenceRow.actor_id == actor,
                MediaEvidenceRow.description.is_(None),
                MediaEvidenceRow.updated_at > since,
                MediaEvidenceRow.kind.in_(("image", "video")),
                (
                    MediaEvidenceRow.describe_failed_at.is_not(None)
                    | (MediaEvidenceRow.download_failures > len(DOWNLOAD_RETRY_DELAYS))
                    | (MediaEvidenceRow.vision_failures > len(VISION_RETRY_DELAYS))
                ),
            )
        ):
            add(MATERIALS[row.kind], row.describe_failed_at or row.updated_at, "媒体读取失败")
        for job in await db.scalars(
            select(SpeechSynthesisJob)
            .join(Message, Message.id == SpeechSynthesisJob.message_id)
            .join(Window, Window.id == Message.window_id)
            .where(
                *visible_windows(actor),
                SpeechSynthesisJob.created_at > since,
                SpeechSynthesisJob.state == "failed",
            )
        ):
            add("tts", job.created_at, "会话语音合成失败")
        for job in await db.scalars(
            select(AsrJob)
            .join(Window, Window.id == AsrJob.window_id)
            .where(
                *visible_windows(actor),
                AsrJob.actor_id == actor,
                AsrJob.updated_at > since,
                AsrJob.state == "failed",
                ~exists().where(Operation.kind == KIND, Operation.id == AsrJob.request_key),
            )
        ):
            add("asr", job.updated_at, "语音转写失败")
        for at in await db.scalars(
            select(MediaReadJob.completed_at)
            .join(Window, Window.id == MediaReadJob.window_id)
            .where(
                *visible_windows(actor),
                MediaReadJob.actor_id == actor,
                MediaReadJob.completed_at > since,
                MediaReadJob.state.in_(("failed", "timeout")),
                MediaReadJob.error_code.is_distinct_from("authorization_revoked"),
            )
        ):
            add("video", at, "后台视频理解失败")

        receipt_at = (
            select(func.max(DeliveryReceiptRow.observed_at))
            .where(
                DeliveryReceiptRow.operation_id == ProactiveOpportunity.delivery_operation_id,
            )
            .scalar_subquery()
        )
        failed_at = func.coalesce(receipt_at, ProactiveOpportunity.last_gate_at)
        for at in await db.scalars(
            select(failed_at)
            .select_from(ProactiveOpportunity)
            .where(
                ProactiveOpportunity.actor_id == actor,
                failed_at > since,
                ProactiveOpportunity.state == "failed",
                (
                    ProactiveOpportunity.target_window_id.is_(None)
                    | exists().where(
                        Window.id == ProactiveOpportunity.target_window_id, *visible_windows(actor)
                    )
                ),
                ProactiveOpportunity.reason_code.is_distinct_from(KIND),
            )
        ):
            add("contact", at, "主动投递失败")
    for rows in events.values():
        rows.sort(key=lambda x: x["at"], reverse=True)
    return events
