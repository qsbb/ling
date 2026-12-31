"""接收 Web 会话的文字和已确认转写。接收、生成和通知分别有自己的完成依据。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ling.audit import audit_event
from ling.config import Settings
from ling.contracts.errors import LingError
from ling.contracts.v1 import ErrorCode, Origin, TurnState
from ling.domains.conversation.service import ConversationService, ReplyReference
from ling.domains.memory.forget_source import FORGET_CLARIFICATION, parse_forget_request
from ling.domains.speech.transcription import TranscriptionError, require_authorized
from ling.infra.asr_jobs import AsrJob
from ling.infra.group_limits import GroupLimit, period
from ling.infra.models import ActorEvent, Message, Turn, User, Window
from ling.kernel.autonomy import ModelStatus, TurnChoice
from ling.kernel.call_delivery import LiveReply
from ling.kernel.decision import GroupBudgetRegistry, TurnDecision
from ling.kernel.forget_source import forget_from_conversation
from ling.kernel.turn import ActorSequencer, TurnCoordinator, TurnStreamEvent
from ling.logging_setup import emit_event
from ling.models.call_evidence import collect_calls
from ling.models.router import ModelRouter
from ling.ports.config import ConfigReader
from ling.settings.service import ConfigService

logger = logging.getLogger("ling.api.chat")


@dataclass(frozen=True, slots=True)
class ChatRuntime:
    """由进程入口装配，接收用例无需访问 HTTP 应用或查找可选状态。"""

    settings: Settings
    router: ModelRouter
    group_budget: GroupBudgetRegistry
    coordinator: Callable[[str | None], TurnCoordinator]
    refresh: Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class WebInput:
    subject_id: str
    user_id: str | None
    client_turn_id: str
    text: str
    recovery_owner: bool = False
    voice_call: bool = False
    reply_to_message_id: str | None = None
    attachment_evidence_ids: tuple[str, ...] = ()
    sticker_id: str | None = None
    verify_device: Callable[[AsyncSession], Awaitable[None]] | None = None
    video_observation_id: str | None = None
    live_reply: LiveReply | None = None


@dataclass(frozen=True, slots=True)
class TranscribedInput:
    subject_id: str
    job_id: str
    message_id: str
    text: str
    revision: int

    @property
    def client_turn_id(self) -> str:
        return f"asr:{self.job_id}"


@dataclass(frozen=True, slots=True)
class AcceptedTurn:
    """有持久化依据的轮次引用。仅订阅者需要读取回复增量。"""

    turn_id: str
    attempt: int
    initial: tuple[TurnStreamEvent, ...]
    updates: asyncio.Queue[TurnStreamEvent | None] | None = None
    completion: asyncio.Task[None] | None = None

    async def events(self) -> AsyncIterator[TurnStreamEvent]:
        for item in self.initial:
            yield item
        if self.updates is not None:
            async for item in turn_events(self.updates):
                yield item

    async def wait_finished(self) -> None:
        if self.completion is not None:
            await asyncio.shield(self.completion)


# 网页断开与转写任务取消均不应撤掉已接收轮次的群预算记账。
_observers: set[asyncio.Task[None]] = set()


def _observe(
    runtime: ChatRuntime, *, turn_id: str, window_id: str, visibility: str,
    source: asyncio.Queue[TurnStreamEvent | None],
    origin: str,
    updates: asyncio.Queue[TurnStreamEvent | None] | None,
) -> asyncio.Task[None]:
    async def consume() -> None:
        produced = False
        started_at = time.perf_counter()
        outcome = "unknown"
        try:
            async for item in turn_events(source):
                if item.event in {"turn.completed", "turn.stopped", "turn.failed"}:
                    outcome = str(item.data["state"])
                elif item.event == "turn.checking":
                    outcome = "checking"
                produced = produced or includes_turn_text(item)
                if updates is not None:
                    updates.put_nowait(item)
            if produced:
                mark_group_turn(runtime, visibility, window_id)
            emit_event(
                logger,
                logging.INFO if produced else logging.WARNING,
                event_name="turn_completed" if outcome == "completed" else f"turn_{outcome}",
                message="轮次流结束",
                attributes={
                    "turn_id": turn_id,
                    "outcome": ("delivered" if produced else "no_text") if outcome == "completed" else outcome,
                    "source": origin,
                    "duration_ms": round((time.perf_counter() - started_at) * 1000, 1),
                },
            )
        finally:
            if updates is not None:
                updates.put_nowait(None)

    observer = asyncio.create_task(consume(), name=f"observe-turn:{turn_id}")
    _observers.add(observer)
    observer.add_done_callback(_observers.discard)
    return observer


async def replay_decision(
    conversation: ConversationService, *, window_id: str, turn_id: str, attempt: int,
) -> dict:
    """只读该窗口、该次生成已经记录的决定和回执，不重新解释消息文本。"""

    payload = await conversation.session.scalar(
        select(ActorEvent.payload).where(
            ActorEvent.type == "turn.completed", ActorEvent.window_id == window_id,
            ActorEvent.causation_id == turn_id, ActorEvent.payload["attempt"].as_integer() == attempt,
        ).order_by(ActorEvent.occurred_at.desc()).limit(1)
    )
    payload = payload or {}
    if isinstance(result := payload.get("recall_result"), dict):
        return {"decision": "recall", "recall_result": result}
    if isinstance(plan := payload.get("deferred"), dict) and plan.get("turn_id") == turn_id:
        return {"deferred": {**plan, "attempt": attempt}}
    if payload.get("decision") == "silence":
        return {"decision": "silence"}
    return {}


def mark_group_turn(runtime: ChatRuntime, window_visibility: str, window_id: str) -> None:
    """只在**真正产出回复**时记账。

    注意：决定回复就记账，会让失败轮次也占掉额度。
    """

    budget = runtime.group_budget
    if window_visibility == "group_scope" and window_id:
        budget.budget(window_id).mark(time.time())


async def group_turn_budget(config: object) -> GroupLimit:
    """群聊发言预算来自已发布配置；读不到就用契约默认值。

    读配置失败不该阻断整轮对话——那属于"设置服务挂了"，
    不应该表现成"群里永远不接话"。
    """
    from ling.kernel.decision import DecisionContext

    default = DecisionContext.group_turn_budget
    try:
        effective = await config.effective()  # type: ignore[attr-defined]
        return effective.dialogue.group_turn_budget
    except Exception:  # noqa: BLE001 - 配置读失败退回默认
        return default


async def _choose_by_autonomy(
    runtime: ChatRuntime,
    ctx: object,
    text: str,
    config: object,
    *,
    config_session: AsyncSession,
    actor_id: str,
    window_id: str,
    subject_id: str,
    persona_id: str | None = None,
    direct_inbound_debug: bool = False,
    combine_private: bool = False,
) -> TurnChoice:
    """Web 路径的「回不回」——与 QQ 用**同一个**选择器。
    """
    from ling.kernel.autonomy import (
        AutonomyTurnService,
        make_persona_reader,
        make_situation_reader,
        scenario_key_for,
    )
    from ling.settings.window_policy import FixedConfigReader

    return await AutonomyTurnService(
        router=runtime.router,
        config_reader=config,
        # At this point the chooser has materialized the persona and situation.
        # No turn, transcript adoption or reply decision has been written yet.
        before_model_call=config_session.commit,
        situation_reader=make_situation_reader(
            config_session,
            actor_id=actor_id,
            window_id=window_id,
            subject_id=subject_id,
            persona_id=persona_id,
            include_activity=True,
            life_policy=config.config.life if isinstance(config, FixedConfigReader) else None,
        ),
        persona_reader=make_persona_reader(
            config_session,
            persona_id=persona_id,
            scenario=scenario_key_for(ctx),  # type: ignore[arg-type]
        ),
    ).choose(
        ctx, text=text, direct_inbound_debug=direct_inbound_debug,  # type: ignore[arg-type]
        combine_private=combine_private,
    )


async def evaluate_turn_decision(
    runtime: ChatRuntime,
    window: object,
    text: str,
    subject_id: str,
    config: object,
    *,
    config_session: AsyncSession,
    actor_id: str,
    persona_id: str | None = None,
    direct_inbound_debug: bool = False,
    combine_private: bool = False,
    quotes_work_invitation: bool = False,
) -> TurnChoice:
    """计算本轮接话决策。

    - 硬规则结论直接采用（模型无权推翻）
    - 弹性区间（hard=False）才交给模型判断；模型不可用时退回确定性默认值
    """
    from ling.kernel.decision import DecisionContext, DecisionEngine, classify_text

    is_group = getattr(window, "visibility", "subject_private") == "group_scope"
    is_question, mentioned, explicitly_asked = classify_text(text)
    recent = 0
    budget_registry = runtime.group_budget
    window_id = getattr(window, "id", "")

    limit = await group_turn_budget(config)
    if window_id:
        recent = budget_registry.budget(window_id).count(time.time(), minutes=period(limit))

    ctx = DecisionContext(
        is_group=is_group,
        mentioned=mentioned,
        explicitly_asked=explicitly_asked,
        is_question=is_question,
        recent_actor_turns=recent,
        has_meaningful_text=DecisionEngine.has_meaningful_text(text),
        group_turn_budget=limit,
        quotes_work_invitation=quotes_work_invitation,
    )
    # 与 QQ 路径共用同一个选择器（kernel/autonomy.py）。
    return await _choose_by_autonomy(
        runtime,
        ctx,
        text,
        config,
        config_session=config_session,
        actor_id=actor_id,
        window_id=window_id,
        subject_id=subject_id,
        persona_id=persona_id,
        direct_inbound_debug=direct_inbound_debug,
        combine_private=combine_private,
    )


async def turn_events(queue: asyncio.Queue[TurnStreamEvent | None]) -> AsyncIterator[TurnStreamEvent]:
    while True:
        item = await queue.get()
        if item is None:
            return
        yield item


def includes_turn_text(item: TurnStreamEvent) -> bool:
    if item.event not in {"turn.completed", "turn.stopped"}:
        return False
    message = item.data.get("message")
    return isinstance(message, dict) and bool(message.get("text"))


async def refresh_config_if_stale(runtime: ChatRuntime) -> None:
    """刷新其他进程发布的配置，暂时不可查时保持进程现有缓存。"""
    try:
        await runtime.refresh()
    except Exception as exc:
        logger.info("配置刷新失败（沿用旧缓存）: %s", type(exc).__name__)


async def _confirm_transcription(
    session: AsyncSession, source: TranscribedInput, *, actor_id: str, window_id: str,
    commit_input: bool = True,
) -> None:
    """慢决策之后按原作业、来源消息与授权复核，和轮次接收一起提交。"""
    job = await session.get(AsrJob, source.job_id, populate_existing=True, with_for_update=True)
    if (
        job is None or job.actor_id != actor_id or job.window_id != window_id
        or job.subject_id != source.subject_id or job.source_message_id != source.message_id
        or job.submission != "dispatching" or job.revision != source.revision
        or job.payload.get("envelope") or job.mode != "send"
    ):
        raise TranscriptionError("unavailable", "转写来源已变更")
    window = await require_authorized(session, job)
    if (
        window.channel != "web" or window.actor_id != actor_id or window.subject_id != source.subject_id
        or window.onebot_receive_only or window.recovery_owner_subject_id is not None
    ):
        raise TranscriptionError("forbidden", "原会话已不可用", 403)
    message = await session.get(Message, source.message_id, populate_existing=True, with_for_update=True)
    if (
        message is None or message.window_id != window_id or message.turn_id is not None
        or message.role != "user" or message.sender_subject_id != source.subject_id
        or message.handled_as != "pending_asr" or message.memory_hidden_at is not None
        or message.recalled_at is not None or message.retracted_at is not None
    ):
        raise TranscriptionError("cancelled", "原消息已变更或撤回")
    if commit_input:
        job.submission = "committed"
        job.submitted_at = datetime.now(UTC)


async def _lock_decision_target(
    session: AsyncSession, window: Window, source: WebInput | TranscribedInput,
) -> None:
    """Keep this turn's settings, but never accept a stale audience or account."""
    target = select(Window.id).where(
        Window.id == window.id, Window.actor_id == window.actor_id,
        Window.subject_id == source.subject_id, Window.channel == "web",
        Window.visibility == window.visibility, Window.archived == window.archived,
        Window.recovery_owner_subject_id.is_(None),
    )
    if isinstance(source, WebInput) and source.user_id is not None:
        target = target.where(select(User.id).where(
            User.id == source.user_id, User.subject_id == source.subject_id, User.disabled.is_(False),
        ).exists())
    if await session.scalar(target.with_for_update()) is None:
        if isinstance(source, TranscribedInput):
            raise TranscriptionError("forbidden", "原会话已变更", 403)
        raise LingError(ErrorCode.conflict, "会话或账号权限已变更，请核对后重试", status_code=409)


async def receive_input(
    runtime: ChatRuntime,
    *,
    window_id: str,
    source: WebInput | TranscribedInput,
    conversation: ConversationService,
    config: ConfigService,
    evaluate: Callable[..., Awaitable[TurnChoice]] | None = None,
    refresh: Callable[[ChatRuntime], Awaitable[None]] = refresh_config_if_stale,
    load_media: Callable[..., Any] | None = None,
    media_type: Callable[[str], str | None] | None = None,
) -> AcceptedTurn:
    """只接收当前主体的 Web 会话输入。持久化完成后才启动独立的生成任务。"""
    settings = runtime.settings
    subject_id = source.subject_id
    voice = source if isinstance(source, TranscribedInput) else None
    source_message_id = voice.message_id if voice else None
    body = source if isinstance(source, WebInput) else WebInput(
        subject_id, None, source.client_turn_id, source.text,
    )
    window = await conversation.get_window(
        window_id, subject_id=subject_id, recovery_owner=body.recovery_owner,
    )
    if window.actor_id != settings.actor_id:
        raise LingError(ErrorCode.not_found, "会话不存在", status_code=404)
    if window.onebot_receive_only:
        raise LingError(ErrorCode.conflict, "QQ 收信恢复会话只读，不会回复", status_code=409)
    if window.channel != "web":
        raise LingError(ErrorCode.conflict, "平台会话使用渠道发送，不能启动网页对话轮次", status_code=409)

    if body.live_reply is not None:
        if not body.voice_call or not body.verify_device or not body.client_turn_id.startswith("call:"):
            raise LingError(ErrorCode.invalid_request, "通话输入需要绑定有效连接", status_code=422)
        await body.verify_device(conversation.session)
    elif body.client_turn_id.startswith("call:"):
        raise LingError(ErrorCode.invalid_request, "通话请求只能由原接听端提交", status_code=422)
    if not body.verify_device and body.client_turn_id.startswith("device:"):
        raise LingError(ErrorCode.invalid_request, "设备请求需要独立的输入许可", status_code=422)
    if not voice and body.client_turn_id.startswith("asr:"):
        raise LingError(ErrorCode.conflict, "语音任务标识不能用于网页发送", status_code=409)

    async def replay_existing(existing: Turn) -> AcceptedTurn:
        if body.live_reply is not None:
            return AcceptedTurn(existing.id, int(existing.attempt), ())
        if voice:
            source_row = await conversation.session.get(Message, voice.message_id, populate_existing=True)
            if source_row is None or source_row.turn_id != existing.id:
                raise TranscriptionError("unavailable", "原消息与已有轮次不一致")
            return AcceptedTurn(existing.id, int(existing.attempt), ())
        view = await conversation.turn_view(existing)
        from ling.infra.models import ConversationAttemptSnapshot

        attempt = int(existing.attempt or 1)
        snapshot_record = await conversation.session.get(
            ConversationAttemptSnapshot, (existing.id, attempt)
        )
        actor_msg = await conversation.session.scalar(
            select(Message)
            .where(
                Message.turn_id == existing.id,
                Message.attempt == attempt,
                Message.role == "actor",
            )
            .order_by(Message.sequence.desc())
            .limit(1)
        )
        actor_message = (
            await conversation.get_message(
                window.id, actor_msg.id, viewer_subject_id=subject_id
            )
            if actor_msg is not None
            else None
        )
        if actor_message is None and actor_msg is not None:
            actor_message = conversation._to_view(actor_msg)
        replay_test_mode = None if snapshot_record is None else snapshot_record.test_mode
        decision_info = await replay_decision(
            conversation, window_id=window.id, turn_id=existing.id, attempt=attempt,
        ) if actor_msg is None and view.state is TurnState.completed else {}

        def replay() -> Iterator[TurnStreamEvent]:
            yield TurnStreamEvent(
                "turn.started",
                {
                    "turn_id": existing.id,
                    "attempt": attempt,
                    "state": view.state.value,
                    "replayed": True,
                    "test_mode": replay_test_mode,
                },
            )
            if view.state is TurnState.completed:
                if plan := decision_info.pop("deferred", None):
                    yield TurnStreamEvent("turn.deferred", plan)
                yield TurnStreamEvent(
                    "turn.completed",
                    {
                        "turn_id": existing.id,
                        "attempt": attempt,
                        "state": view.state.value,
                        "model_label": actor_message.model_label if actor_message is not None else None,
                        "message": (
                            actor_message.to_contract().model_dump(mode="json")
                            if actor_message is not None else None
                        ),
                        "replayed": True,
                        **decision_info,
                    },
                )
            elif view.state in {TurnState.pending, TurnState.streaming, TurnState.stopping}:
                yield TurnStreamEvent("turn.resumed", {
                    "turn_id": existing.id, "attempt": attempt, "state": view.state.value,
                    "replayed": True, "complete": False, "from": 0,
                })
            else:
                yield TurnStreamEvent(
                    "turn.stopped" if view.state is TurnState.stopped else "turn.failed",
                    {
                        "turn_id": existing.id,
                        "attempt": attempt,
                        "state": view.state.value,
                        "text": actor_message.to_contract().text if actor_message else "",
                        "error": {
                            "code": (view.error_code or ErrorCode.cancelled).value,
                            "message": "该轮次此前未完成，可点击重试" if view.retriable
                            else "外部操作可能已执行，请先核对结果",
                            "retriable": view.retriable,
                        },
                    },
                )

        return AcceptedTurn(existing.id, attempt, tuple(replay()))

    existing = await conversation.find_turn(window.id, body.client_turn_id)
    if existing is not None:
        return await replay_existing(existing)

    reply_reference: ReplyReference | None = None
    if body.reply_to_message_id is not None:
        reply_row = await conversation.session.scalar(
            select(Message).where(
                Message.id == body.reply_to_message_id,
                Message.window_id == window.id,
            )
        )
        if reply_row is None:
            raise LingError(ErrorCode.not_found, "被引用的消息不存在", status_code=404)
        if (
            reply_row.retracted_at is None
            and reply_row.recalled_at is None
            and reply_row.memory_hidden_at is None
        ):
            reply_view = await conversation.get_message(
                window.id, reply_row.id, viewer_subject_id=subject_id
            )
            if reply_view is not None:
                reply_reference = ReplyReference(
                    platform_id=reply_row.id,
                    message=reply_view,
                )

    attachments_json: list[dict[str, object]] = []
    media_inputs: list[tuple[str, str]] = []
    if body.attachment_evidence_ids:
        from ling.domains.media.service import MediaEvidenceService

        media_service = MediaEvidenceService(
            conversation.session, actor_id=settings.actor_id
        )
        for evidence_id in dict.fromkeys(body.attachment_evidence_ids):
            evidence = await media_service.get(evidence_id, window_id=window.id)
            if evidence is None:
                raise LingError(ErrorCode.not_found, "附件不存在", status_code=404)
            if evidence.kind not in {"image", "video"} or (evidence.kind == "video" and window.channel != "web"):
                raise LingError(
                    ErrorCode.invalid_request,
                    "此会话不支持这种附件",
                    status_code=422,
                )
            mime = media_type(evidence.media_ref) if media_type else None
            entry: dict[str, object] = {
                "kind": evidence.kind,
                "evidence_id": evidence.evidence_id,
                "label": "视频" if evidence.kind == "video" else "图片",
            }
            if mime is not None:
                entry["mime"] = mime
            attachments_json.append(entry)
            media_inputs.append((evidence.evidence_id, evidence.kind))

    sticker_label: str | None = None
    if body.sticker_id is not None:
        from ling.domains.media.stickers import StickerStore

        store = StickerStore(settings.data_dir / "stickers.json")
        sticker = next(
            (item for item in store.list_records() if item.sticker_id == body.sticker_id),
            None,
        )
        if sticker is None:
            raise LingError(ErrorCode.not_found, "表情包不存在", status_code=404)
        sticker_label = sticker.label
        attachments_json.append(
            {
                "kind": "sticker",
                "sticker_id": sticker.sticker_id,
                "label": sticker.label,
                "preview_url": sticker.image_url,
                "mime": sticker.mime_type,
            }
        )

    text = body.text.strip()
    if not text:
        fallback_parts = [f"[{kind}]" for _, kind in media_inputs]
        if sticker_label is not None:
            fallback_parts.append(f"[表情包:{sticker_label}]")
        text = " ".join(fallback_parts).strip()
    if not text:
        raise LingError(ErrorCode.invalid_request, "消息不能为空", status_code=422)

    await refresh(runtime)
    from ling.settings.window_policy import (
        FixedConfigReader,
        record_conversation_attempt_snapshot,
        runtime_window_snapshot,
    )

    snapshot = await runtime_window_snapshot(config, window.id)
    if body.voice_call and (
        window.visibility not in {"subject_private", "window_private"} or source_message_id
        or attachments_json or reply_reference is not None
    ):
        raise LingError(ErrorCode.invalid_request, "网页通话仅支持私聊中的实时转写", status_code=422)
    effective = snapshot.config.for_speech("realtime:web" if body.voice_call else "message:web")
    persona_id = snapshot.persona
    decision_config: ConfigReader = FixedConfigReader(snapshot.config)

    # --- 接话决策：确定性硬规则优先，模型只在弹性区间参与 ---
    forget = parse_forget_request(text) if window.visibility in {"subject_private", "window_private"} else None
    review = None
    if body.video_observation_id:
        from ling.domains.media.library import ShelfChanged
        from ling.kernel.video_review import excerpt

        if voice or body.verify_device or body.voice_call or forget is not None or not body.text.strip():
            raise LingError(ErrorCode.invalid_request, "请用网页私聊的文字消息回顾视频", status_code=422)
        try:
            review = await excerpt(
                conversation.session, window=window, subject=subject_id, persona=str(persona_id),
                observation_id=body.video_observation_id, watch=settings.bili_watch_enabled,
            )
        except ShelfChanged as exc:
            raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
    if body.verify_device and (forget is not None or text.lstrip().startswith("/")):
        raise LingError(
            ErrorCode.forbidden,
            "设备输入仅用于对话",
            status_code=403,
            detail="private_chat_required" if body.live_reply is not None else None,
        )
    quotes_work_invitation = False
    if forget is None:
        from ling.domains.presence.availability import rest
        from ling.domains.work.service import serialize
        from ling.kernel.private_interaction import can_share_dialogue
        from ling.kernel.sleep_interrupt import interrupt_sleep

        # 网页和已授权的设备对话需要本人现在参与。控制请求、重放和失效转写不会走到这里。
        db = conversation.session
        woke = None
        if (await rest(db, settings.actor_id, datetime.now(UTC))).mode == "sleep":
            await serialize(db, settings.actor_id)
            await _lock_decision_target(db, window, source)
            if body.verify_device:
                await body.verify_device(db)
            if voice:
                await _confirm_transcription(
                    db, voice, actor_id=settings.actor_id, window_id=window.id, commit_input=False,
                )
            existing = await conversation.find_turn(window.id, body.client_turn_id)
            if existing is not None:
                return await replay_existing(existing)
            now = datetime.now(UTC)
            state = await rest(db, settings.actor_id, now)
            if state.mode == "sleep":
                woke = await interrupt_sleep(
                    db, actor=settings.actor_id, cfg=await config.effective(), now=now,
                    generation=state.generation, reason="immediate",
                )
                if not woke:
                    raise LingError(ErrorCode.conflict, "当前睡眠状态已变化，请重试", status_code=409)
            # 不持角色锁等待模型。只有这份输入后续被接收时才产生已读证据。
            await db.commit()

        # The chooser may run on a separate profile. Give it the fact of
        # the reply, never the old message, excerpt or any reading data.
        if reply_reference:
            from ling.kernel.work.invitation import quoted_invitation

            quotes_work_invitation = await quoted_invitation(
                conversation.session, window, subject_id, persona_id, reply_reference.message,
            )
        with collect_calls("decision", effective.speech_endpoint) as calls:
            decide = evaluate or evaluate_turn_decision
            decision = await decide(
                runtime,
                window,
                text,
                subject_id,
                decision_config,
                config_session=conversation.session,
                actor_id=settings.actor_id,
                persona_id=persona_id,
                direct_inbound_debug=effective.dialogue.direct_inbound_debug,
                quotes_work_invitation=quotes_work_invitation,
                combine_private=(
                    window.channel == "web" and window.visibility in {"subject_private", "window_private"}
                    and not attachments_json and reply_reference is None and can_share_dialogue(snapshot, text, effective)
                ),
            )
        if decision.model_status is not ModelStatus.not_asked:
            await _lock_decision_target(conversation.session, window, source)
        if woke:
            await woke.finish_choice(db)
    else:
        decision = TurnChoice(respond=True, reason="处理定向遗忘请求")

    if body.verify_device:
        await body.verify_device(conversation.session)
    try:
        async with conversation.session.begin_nested():
            turn = await conversation.create_turn(
                window.id, client_turn_id=body.client_turn_id, config_revision=effective.revision
            )
    except IntegrityError:
        # Another request may have committed the same id since our initial read.
        existing = await conversation.find_turn(window.id, body.client_turn_id)
        if existing is None:
            raise
        return await replay_existing(existing)
    if voice:
        await _confirm_transcription(
            conversation.session, voice, actor_id=settings.actor_id, window_id=window.id,
        )
    if review and body.video_observation_id:
        from ling.infra.video_library import VideoReview

        try:
            fresh = await excerpt(
                conversation.session, window=window, subject=subject_id, persona=str(persona_id),
                observation_id=body.video_observation_id, watch=settings.bili_watch_enabled, lock=True,
            )
        except ShelfChanged as exc:
            raise LingError(ErrorCode.conflict, str(exc), status_code=409) from exc
        if review != fresh:
            raise LingError(ErrorCode.conflict, "这段记录已更新，请重新选择", status_code=409)
        conversation.session.add(VideoReview(
            turn_id=turn.id, observation_id=body.video_observation_id, subject_id=subject_id, stamp=review.stamp,
        ))
    turn.speech_endpoint = effective.speech_endpoint
    if body.live_reply is not None:
        await body.live_reply.attach(conversation.session, turn.id, int(turn.attempt))
    if forget is None:
        await calls.save(turn.id, attempt=turn.attempt)
    user_msg = await conversation.adopt_input(
        source_message_id, window.id,
        role="user",
        text=text,
        turn_id=turn.id,
        # 处置结果与"回了什么"分开记：沉默时这条消息仍然在库里，
        # 她仍然算"看见过"。没有这个字段，两种情况在外面完全一样。
        handled_as=None if decision.choose_in_reply else "replied" if decision.respond else "ignored",
        handled_reason=decision.reason,
        sender_subject_id=subject_id,
        reply_to_message_id=body.reply_to_message_id,
        attachments_json=attachments_json or None,
    )

    if forget is not None:
        forgotten = await forget_from_conversation(
            conversation.session, request=forget, subject_id=subject_id,
            window_id=window.id, turn_id=turn.id,
        )
        reply = await conversation.add_message(
            window.id, role="actor", turn_id=turn.id,
            text="已遗忘这句发言衍生的记忆。" if forgotten else FORGET_CLARIFICATION,
        )
        await conversation.set_turn_state(turn.id, TurnState.completed)
        await record_conversation_attempt_snapshot(
            conversation.session, turn_id=turn.id, attempt=int(turn.attempt or 1), snapshot=snapshot,
        )
        await conversation.session.commit()
        if forgotten:
            audit_event(
                "memory_source_forgotten", actor=body.user_id or subject_id,
                target_type="message", target_id=forgotten,
            )

        def forget_response() -> Iterator[TurnStreamEvent]:
            yield TurnStreamEvent("turn.started", {
                "turn_id": turn.id, "attempt": turn.attempt, "state": TurnState.streaming.value,
                "user_message": user_msg.to_contract().model_dump(mode="json"),
                "test_mode": effective.test_mode, "decision": "reply",
                "config_revision": effective.revision,
            })
            yield TurnStreamEvent("turn.completed", {
                "turn_id": turn.id, "attempt": turn.attempt, "state": TurnState.completed.value,
                "model_label": None, "decision": "reply",
                "message": reply.to_contract().model_dump(mode="json"),
            })

        return AcceptedTurn(turn.id, turn.attempt, tuple(forget_response()))

    # 她说"稍后再提"时落一条意图；来源固定为这条消息。
    reader_followup_recorded = False
    if getattr(decision, "followup", None) is not None:
        from ling.kernel.intent_handoff import record_chat_followup

        registered = await record_chat_followup(
            conversation.session,
            actor_id=settings.actor_id,
            decision=decision,
            subject_id=subject_id,
            window_id=window.id,
            source_ref=f"msg:{user_msg.message_id}",
        )
        # Only the fact of registration belongs to the current reply.
        reader_followup_recorded = quotes_work_invitation and registered is not None

    origin_name = "voice_call" if body.live_reply else "universal" if body.verify_device else "web"
    emit_event(
        logger,
        logging.INFO,
        event_name="turn_started",
        message="轮次开始",
        attributes={
            "turn_id": turn.id,
            "window_id": window.id,
            "is_group": getattr(window, "visibility", "") == "group_scope",
            "source": origin_name,
            "config_revision": effective.revision,
        },
    )

    # 「她为什么没回」的唯一权威记录（Web 路径）。
    # 与连接器入站路径用同一个事件名与同一套受控 skip_code，
    # 这样"为什么没回"在两个入口的日志里是同一个查询。
    emit_event(
        logger,
        logging.INFO,
        event_name="reply_decision_pending" if decision.choose_in_reply else "reply_decision_made",
        message=decision.reason if decision.choose_in_reply else "决定回应" if decision.respond else "决定不回应",
        attributes={
            "decision": "pending" if decision.choose_in_reply else "reply" if decision.respond else "silence",
            # 机器可读的「为什么」，与日志里的同一套枚举
            "skip_code": decision.skip_code,
            "hard_rule": decision.hard,
            "source": origin_name,
            # 与连接器路径字段对齐：同一个查询要看得出群聊还是私聊
            "is_group": getattr(window, "visibility", "") == "group_scope",
            "model_status": getattr(decision.model_status, "value", ""),
            "reason": decision.reason,
        },
    )

    if not decision.respond:
        # 沉默不是丢弃：消息已落库，只是不产生 actor 回复。
        # 前端需要知道"角色选择了不说话"，而不是永远等一个不会来的回复。
        await conversation.set_turn_state(turn.id, TurnState.completed)
        # This branch bypasses the coordinator. Persist the choice alongside
        # the completed turn even when optional reflection is disabled or fails.
        sequencer = ActorSequencer(conversation.session, actor_id=settings.actor_id, persona_id=persona_id)
        await sequencer.commit_event(
            type="turn.completed", subject_id=subject_id,
            window_id=window.id, causation_id=turn.id,
            origin=Origin.model_inference if decision.model_status is ModelStatus.ok else Origin.verified_source,
            payload={
                "turn_id": turn.id, "window_id": window.id, "attempt": turn.attempt,
                "decision": TurnDecision.silence.value, "decision_hard": decision.hard,
                "model_status": decision.model_status.value,
                "chars": 0, "message_id": None, "staged": False, "suppressed": False,
            },
        )
        if (decision.model_participated and effective.model_routing.reflection_daily_limit
                and not attachments_json and reply_reference is None and window.channel == "web"):
            from ling.kernel.exchange_reflection import offer_silence

            try:
                async with conversation.session.begin_nested():
                    await record_conversation_attempt_snapshot(
                        conversation.session, turn_id=turn.id, attempt=int(turn.attempt or 1), snapshot=snapshot,
                    )
                    await offer_silence(
                        conversation.session, settings, turn_id=turn.id, window_id=window.id,
                        subject_id=subject_id, user_text=text, generation=None,
                        observed_setting=decision.observed_setting,
                    )
            except Exception as exc:
                logger.warning("沉默回顾未登记 type=%s", type(exc).__name__)
        # 提前沉默不进入协调器。只按原私聊消息登记收信，跳过引用和代写的附件描述。
        from ling.kernel.living_effects import flush_effects, queue_incoming

        incoming = None
        if window.visibility == "subject_private" and body.reply_to_message_id is None and not attachments_json:
            incoming = await queue_incoming(
                conversation.session, window_id=window.id, subject_id=subject_id, message_id=user_msg.message_id,
            )
        await conversation.session.commit()
        if incoming is not None:
            await flush_effects(incoming, data_dir=settings.data_dir)

        def silent() -> Iterator[TurnStreamEvent]:
            yield TurnStreamEvent(
                "turn.started",
                {
                    "turn_id": turn.id,
                    "attempt": turn.attempt,
                    "state": TurnState.streaming.value,
                    "user_message": user_msg.to_contract().model_dump(mode="json"),
                    "test_mode": effective.test_mode,
                    "config_revision": effective.revision,
                    # 沉默也是一个**决定**，要说清是谁决定的。
                    # 少了这个字段，"她选择不回"和"她根本没看见"在外面看
                    # 一模一样——那正是上一版模型从未被调用却没人发现的原因。
                    "decision": TurnDecision.silence.value,
                    "decision_reason": decision.reason,
                    "decision_hard": decision.hard,
                    "model_status": decision.model_status.value,
                    "silent_ack": decision.silent_ack,
                },
            )
            yield TurnStreamEvent(
                "turn.completed",
                {
                    "turn_id": turn.id,
                    "attempt": turn.attempt,
                    "state": TurnState.completed.value,
                    "model_label": None,
                    "decision": TurnDecision.silence.value,
                    "decision_reason": decision.reason,
                    "decision_hard": decision.hard,
                    "model_status": decision.model_status.value,
                    "silent_ack": decision.silent_ack,
                    "message": None,
                },
            )

        return AcceptedTurn(turn.id, turn.attempt, tuple(silent()))
    await record_conversation_attempt_snapshot(
        conversation.session,
        turn_id=turn.id,
        attempt=int(turn.attempt or 1),
        snapshot=snapshot,
    )
    # 轮次任务使用自己的数据库会话：必须先提交请求会话，否则后台看不到 turn 行
    await conversation.session.commit()
    coordinator = runtime.coordinator(persona_id)
    media_loader = load_media(
        config=effective, actor_id=settings.actor_id, subject_id=subject_id,
        window_id=window.id, turn_id=turn.id, media_root=settings.data_dir / "media",
        attachments=media_inputs,
    ) if load_media else None
    queue = await coordinator.run_turn(
        dialogue_media=media_loader,
        window_id=window.id,
        subject_id=subject_id,
        turn_id=turn.id,
        user_text=text,
        config=effective,
        persona_id=persona_id,
        # Web 面板**没有外部连接器**：这条路径上"落库即送达"，没有平台可调，
        # 所以没有渠道能力可声明。显式传 None（不是忘了传）——提示词据此
        # 不列 `[poke:…]` 这类渠道动作，因为它们在 Web 上无处执行。
        channel_capabilities=None,
        reply_reference=reply_reference,
        reader_followup_recorded=reader_followup_recorded,
        direct_inbound_debug=effective.dialogue.direct_inbound_debug,
        choose_in_reply=decision.choose_in_reply,
        live_reply=body.live_reply,
    )
    started = TurnStreamEvent(
        "turn.started",
        {
            "turn_id": turn.id,
            "attempt": turn.attempt,
            "state": TurnState.streaming.value,
            "typing_chars_per_second": snapshot.persona.typing_chars_per_second,
            "user_message": user_msg.to_contract().model_dump(mode="json"),
            "test_mode": effective.test_mode,
            "config_revision": effective.revision,
            "decision": "pending" if decision.choose_in_reply else "reply" if decision.respond else "silence",
            "decision_reason": decision.reason,
            # 机器可读的「为什么」，与日志里同一套受控枚举
            "skip_code": decision.skip_code,
            "decision_hard": decision.hard,
            "model_status": decision.model_status.value,
        },
    )

    updates: asyncio.Queue[TurnStreamEvent | None] | None = asyncio.Queue() if not voice else None
    completion = _observe(
        runtime, turn_id=turn.id, window_id=window.id, visibility=window.visibility,
        source=queue, updates=updates,
        origin=origin_name,
    )
    return AcceptedTurn(turn.id, turn.attempt, (started,), updates, completion)
