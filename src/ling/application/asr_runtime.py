"""Durable file recognition worker and trusted conversation completion."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, or_, select

from ling.application import chat_input
from ling.domains.conversation.service import ConversationService
from ling.domains.media.assets import GeneratedMediaService
from ling.domains.speech.audio_input import prepare_audio
from ling.domains.speech.transcription import (
    TranscriptionError,
    can_auto_transcribe,
    cancel_job,
    lock_scope,
    require_authorized,
)
from ling.infra.asr_jobs import AsrCallReservation, AsrJob
from ling.infra.db import session_scope
from ling.infra.models import Message, Turn
from ling.infra.security import load_signing_root_key
from ling.ops.diagnostics import new_ref, record, scope
from ling.ports.channel import ChannelError
from ling.ports.speech import AsrRequest, SpeechCall, SpeechError
from ling.settings.service import ConfigService, effective_from_payload

if TYPE_CHECKING:
    from ling.ports.channel import ChannelConnector

logger = logging.getLogger(__name__)

_PREPARE_LEASE = timedelta(seconds=180)
_TEXT_FALLBACK_STATES = ("failed", "unknown", "unintelligible", "no_speech", "expired")
_ACCESS_DENIED_CODES = {"forbidden", "cancelled", "unavailable"}


def media_service(session, app) -> GeneratedMediaService:
    return GeneratedMediaService(session, data_dir=app.state.settings.data_dir,
                                 root_key=load_signing_root_key(app.state.settings),
                                 actor_id=app.state.settings.actor_id)


async def check_access(app, session, job: AsrJob) -> str | None:
    window = await require_authorized(session, job)
    if window.actor_id != job.actor_id or job.actor_id != app.state.settings.actor_id:
        raise TranscriptionError("forbidden", "语音不属于当前角色", 403)
    if job.payload.get("envelope"):
        if window.channel == "web" or window.channel != job.payload.get("channel", "onebot"):
            raise TranscriptionError("unavailable", "语音来源渠道已变更")
        from ling.kernel.access import check_access as check_channel
        from ling.kernel.visibility import group_id_from_window_ref
        env = job.payload["envelope"]
        settings = app.state.settings
        group_id = group_id_from_window_ref(env["window_ref"])
        access = check_channel(env.get("account_ref"), mode=settings.access_mode,
                               allow_list=settings.access_list,
                               group_id=group_id,
                               allow_groups=settings.access_groups)
        if not can_auto_transcribe(
            is_group=group_id is not None,
            mentions_actor=env.get("mentions_actor") is True,
            may_reply=access.allowed,
            reply_when_addressed=access.reply_when_addressed,
        ):
            raise TranscriptionError("forbidden", "当前账号已失去渠道访问资格", 403)
        # Only a persisted, account-bound window can identify the receiver. An old
        # envelope may contain the platform's own unverified claim.
        _source_connector(app, job.payload, window.platform_account_ref)
        return window.platform_account_ref
    if (
        window.channel != "web" or window.subject_id != job.subject_id
        or window.onebot_receive_only or window.recovery_owner_subject_id is not None
    ):
        raise TranscriptionError("forbidden", "语音不属于当前网页会话", 403)
    return None


def _source_connector(
    app, payload: dict, receiver: str | None,
) -> tuple[ChannelConnector, tuple[str, str] | None]:
    """按作业入队时的可信身份选择连接器，旧作业沿用命名空间。"""
    from ling.capabilities.channels import connector_for_instance, connector_for_namespace

    channel = payload.get("channel", "onebot")
    envelope = payload.get("envelope") or {}
    namespace = envelope.get("connector_instance", "")
    source = payload.get("trusted_instance")
    trusted_key = None
    if source is not None:
        if (
            not isinstance(source, dict)
            or source.get("scope") != channel
            or not isinstance(source.get("instance_id"), str)
            or not source["instance_id"]
        ):
            raise TranscriptionError("unavailable", "语音来源实例记录无效")
        trusted_key = (source["scope"], source["instance_id"])
        connector = connector_for_instance(app, *trusted_key)
    else:
        connector = connector_for_namespace(app, channel, namespace)
    if connector is None or connector.instance_id != namespace:
        raise TranscriptionError("unavailable", "收到语音的连接器实例当前不可用")
    if receiver and getattr(connector, "configured_account_id", None) != receiver:
        raise TranscriptionError("unavailable", "接收语音的账号已更换")
    return connector, trusted_key


async def _source_for_io(
    app, payload: dict, receiver: str | None,
) -> tuple[ChannelConnector, tuple[str, str] | None]:
    """Recheck outside the database transaction, just before download or dispatch."""
    connector, trusted_key = _source_connector(app, payload, receiver)
    if receiver and payload.get("channel", "onebot") == "onebot":
        verify = getattr(connector, "verified_recovery_receiver", None)
        if callable(verify):
            # The login endpoint is optional. A timeout cannot erase an observed switch.
            with contextlib.suppress(TimeoutError, ChannelError):
                async with asyncio.timeout(2):
                    await verify(refresh=True)
            if getattr(connector, "login_account_mismatch", False):
                raise TranscriptionError("unavailable", "语音来源与当前登录账号不一致")
            if _source_connector(app, payload, receiver)[0] is not connector:
                raise TranscriptionError("unavailable", "语音来源实例已切换")
    return connector, trusted_key


async def _claim(job_id: str | None = None) -> tuple[str, int] | None:
    async with session_scope() as session:
        await lock_scope(session, "asr:workers")
        now = datetime.now(UTC)
        stale = (await session.scalars(select(AsrJob).where(
            AsrJob.state == "running", AsrJob.lease_until <= now
        ).with_for_update())).all()
        for stale_job in stale:
            record("speech", "asr", "unknown", stage="lease", code="lease_expired",
                   operation_id=stale_job.id, attempt=stale_job.attempt, owner_only=True)
            stale_job.state = "unknown"
            stale_job.error_code = "unknown"
            stale_job.error_message = "识别连接中断，调用结果尚未核实，可手动重试"
        active = (await session.scalars(select(AsrJob.window_id).where(
            AsrJob.state == "running", AsrJob.lease_until > now
        ))).all()
        if len(active) >= 2:
            return None
        query = select(AsrJob).where(AsrJob.state == "queued")
        if job_id:
            query = query.where(AsrJob.id == job_id)
        if active:
            query = query.where(AsrJob.window_id.not_in(active))
        row = await session.scalar(query.order_by(AsrJob.queued_at).with_for_update(skip_locked=True).limit(1))
        if row is None:
            return None
        if (now - row.queued_at.replace(tzinfo=UTC)).total_seconds() > 60:
            record("speech", "asr", "failed", stage="queue", code="queue_timeout",
                   operation_id=row.id, called=False, owner_only=True)
            row.state = "expired"
            row.error_code = "expired"
            row.error_message = "语音识别排队超时，请重试"
            return None
        row.state = "running"
        row.attempt += 1
        row.lease_until = now + _PREPARE_LEASE
        return row.id, row.attempt


async def _load_provider_config(app, job_id: str, attempt: int):
    async with session_scope() as session:
        job = await session.get(AsrJob, job_id)
        if job is None or job.state != "running" or job.attempt != attempt:
            return None
        receiver = await check_access(app, session, job)
        payload = dict(job.payload)
        config = effective_from_payload(
            job.config_payload,
            revision=job.config_revision,
            persona_default="",
            log_denials_default=True,
        )
        call = SpeechCall(job.id, f"{job.id}:{attempt}", job.window_id, None, job.config_revision)
        return job, payload, config, call, receiver


async def _process_audio(
    app, *, job_id: str, attempt: int, audio_index: int, item: dict, payload: dict,
    config, binding, call: SpeechCall, settings,
    leases: list[tuple[str, str]], receiver: str | None,
) -> dict[str, Any]:
    # A login probe can wait on the network. Recheck consent and the original
    # evidence after it returns, with no extra network wait before the download.
    checked = await _source_for_io(app, payload, receiver) if receiver and "asset_id" not in item else None
    async with session_scope() as session:
        job = await session.get(AsrJob, job_id, populate_existing=True)
        if job is None or job.state != "running" or job.attempt != attempt:
            raise TranscriptionError("cancelled", "语音识别已取消")
        if await check_access(app, session, job) != receiver:
            raise TranscriptionError("unavailable", "接收语音的账号已更换")
        if "asset_id" in item:
            media = media_service(session, app)
            lease = await media.acquire_lease(
                item["asset_id"], requester_actor=job.actor_id,
                requester_window=job.window_id, ttl_seconds=180,
            )
            leases.append((item["asset_id"], lease))
            raw = await media.read_for_window(
                item["asset_id"], requester_actor=job.actor_id,
                requester_window=job.window_id,
            )
        else:
            from ling.domains.media.service import MediaEvidenceError, MediaEvidenceService

            evidence = MediaEvidenceService(session, actor_id=job.actor_id)
            try:
                await evidence.ensure_description_authorized(item["evidence_id"], window_id=job.window_id)
            except MediaEvidenceError as exc:
                raise TranscriptionError("audio_unavailable", "原语音已过期或无法读取") from exc
            if payload.get("quoted_voice"):
                await check_access(app, session, job)
            raw = None

    if raw is None:
        connector, _ = _source_connector(app, payload, receiver)
        if checked and connector is not checked[0]:
            raise TranscriptionError("unavailable", "语音来源实例已切换")
        try:
            raw = await app.state.download_asr_audio(
                connector, item["ref"], media_root=settings.data_dir / "media",
            )
        except ChannelError as exc:
            raise TranscriptionError("audio_download", "无法下载平台语音") from exc

    prepared = await prepare_audio(raw)
    if prepared.silent:
        return {"text": "", "state": "no_speech", "usage": None}

    async with session_scope() as session:
        job = await session.get(AsrJob, job_id, with_for_update=True)
        if job is None or job.state != "running" or job.attempt != attempt:
            raise TranscriptionError("cancelled", "语音识别已取消")
        await check_access(app, session, job)
        await lock_scope(session, f"asr:budget:{binding.provider_id}")
        if job.lease_until is None or job.lease_until <= datetime.now(UTC):
            raise TranscriptionError("timeout", "语音识别任务已过期")
        provider = config.providers[binding.provider_id]
        daily_limit = float(provider.extra.get("asr_daily_seconds") or 0)
        day = await app.state.quota.current_day(session)
        total = await session.scalar(select(func.sum(AsrCallReservation.seconds)).where(
            AsrCallReservation.provider_id == binding.provider_id, AsrCallReservation.day == day
        )) or 0
        if daily_limit > 0 and total + prepared.duration_seconds > daily_limit:
            raise TranscriptionError("quota", "今天的语音识别额度已用完")
        job.provider_id = binding.provider_id
        session.add(AsrCallReservation(
            job_id=job_id, attempt=attempt, audio_index=audio_index,
            provider_id=binding.provider_id, day=day, seconds=prepared.duration_seconds,
        ))
        job.charged_seconds += prepared.duration_seconds
        # Each clip starts its own provider request. Keep the original preparation
        # window for the next clip if this provider has a very short timeout.
        prepare_next = _PREPARE_LEASE if audio_index + 1 < len(payload["audio"]) else timedelta()
        job.lease_until = datetime.now(UTC) + provider.request_lease() + prepare_next

    # An interrupted request stays charged because the provider may have accepted it.
    with scope(call_id=new_ref(), provider_id=binding.provider_id, model_id=binding.model_id):
        record("speech", "asr", "started", stage="provider", timeout_ms=round(provider.timeout_seconds * 1000))
        async with asyncio.timeout(provider.timeout_seconds):
            result = await binding.provider.transcribe(AsrRequest(binding.model_id, prepared.audio), call=call)
    recognized = result.text.strip()
    if len(recognized) > 8000:
        raise TranscriptionError("too_long", "识别文字过长，请缩短语音后再发送", 422)
    return {
        "text": recognized,
        "language": result.language,
        "confidence": result.confidence,
        "provider_request_id": result.provider_request_id,
        "usage": asdict(result.usage),
    }


async def process_job(app, job_id: str | None = None) -> bool:
    claimed = await _claim(job_id)
    if claimed is None:
        return False
    job_id, attempt = claimed
    with scope(operation_id=job_id, attempt=attempt, owner_only=True):
        return await _run_claimed(app, job_id, attempt)


async def _run_claimed(app, job_id: str, attempt: int) -> bool:
    leases: list[tuple[str, str]] = []
    try:
        initial = await _load_provider_config(app, job_id, attempt)
        if initial is None:
            return True
        job, payload, config, call, receiver = initial
        from ling.domains.speech.asr_providers import build_asr_provider

        async def secret_reader(provider_id: str) -> str | None:
            async with session_scope() as session:
                return await ConfigService(session, app.state.secret_box).read_secret(provider_id)

        binding = await build_asr_provider(config, secret_reader=secret_reader)
        if not binding.ok:
            raise TranscriptionError("not_configured", binding.reason, 422)
        settings = app.state.settings
        results: list[dict[str, Any]] = []
        for audio_index, item in enumerate(payload["audio"]):
            results.append(await _process_audio(
                app, job_id=job_id, attempt=attempt, audio_index=audio_index, item=item, payload=payload,
                config=config, binding=binding, call=call, settings=settings, leases=leases,
                receiver=receiver,
            ))

        async with session_scope() as session:
            job = await session.scalar(select(AsrJob).where(
                AsrJob.id == job_id
            ).with_for_update())
            if job is None or job.state != "running" or job.attempt != attempt:
                return True
            if job.lease_until is None or job.lease_until <= datetime.now(UTC):
                raise TranscriptionError("timeout", "语音识别任务已过期")
            await check_access(app, session, job)
            job.text = "\n".join(item["text"] for item in results if item["text"])
            if len(job.text) > 8000:
                raise TranscriptionError("too_long", "识别文字过长，请缩短语音后再发送", 422)
            job.result = {
                "audio": results,
                "origin": "asr",
                "estimated_audio_seconds": job.charged_seconds,
            }
            job.state = "succeeded" if (job.text or payload.get("text", "").strip()) else "no_speech"
            job.revision += 1
            disposition = job.state
        record("speech", "asr", "succeeded", stage="transcription",
               code="no_speech" if disposition == "no_speech" else "")
        await submit_job(app, job_id, automatic=True)
    except (SpeechError, TranscriptionError, TimeoutError) as exc:
        kind = getattr(exc, "code", getattr(getattr(exc, "kind", None), "value", "timeout"))
        submit_text = False
        async with session_scope() as session:
            job = await session.scalar(select(AsrJob).where(
                AsrJob.id == job_id
            ).with_for_update())
            if job is not None and job.state == "running" and job.attempt == attempt:
                job.error_code = kind
                job.error_message = "语音识别响应超时" if isinstance(exc, TimeoutError) else str(exc)[:300]
                if isinstance(exc, TranscriptionError) and kind in _ACCESS_DENIED_CODES:
                    await cancel_job(session, job)
                else:
                    job.state = (
                        "unknown" if kind in {"timeout", "network", "unavailable"}
                        else "unintelligible" if kind == "unintelligible"
                        else "failed"
                    )
                    job.revision += 1
                    if job.mode == "send" and job.payload.get("text", "").strip():
                        job.text = job.payload["text"].strip()
                        submit_text = True
                record("speech", "asr", "unknown" if job.state == "unknown" else
                       "cancelled" if job.state == "cancelled" else "failed",
                       stage="transcription", code=kind)
        if submit_text:
            record("speech", "asr", "degraded", stage="submission", code="text_fallback")
            await submit_job(app, job_id, automatic=True)
    except Exception:
        logger.error("语音识别任务失败 job=%s", job_id)
        async with session_scope() as session:
            job = await session.get(AsrJob, job_id)
            if job is not None and job.state == "running" and job.attempt == attempt:
                job.state = "unknown" if job.charged_seconds else "failed"
                record("speech", "asr", job.state, stage="transcription", code="internal")
                job.error_code = "internal"
                job.error_message = "语音处理失败，请重试或输入文字"
    finally:
        for _, lease_id in leases:
            async with session_scope() as session:
                await media_service(session, app).release_lease(lease_id)
    return True


async def submit_job(app, job_id: str, *, automatic: bool = False,
                     revision: int | None = None, edited_text: str | None = None) -> None:
    async with session_scope() as session:
        await lock_scope(session, f"asr:submit:{job_id}")
        job = await session.scalar(select(AsrJob).where(AsrJob.id == job_id).with_for_update())
        if job is None:
            return
        if job.submission == "committed":
            return
        if (job.submission == "dispatching" and job.lease_until
                and job.lease_until.replace(tzinfo=UTC) > datetime.now(UTC)):
            return
        if automatic and job.mode == "draft":
            return
        if not _can_submit(job):
            return
        if revision is not None and job.revision != revision:
            raise TranscriptionError("stale_revision", "转写结果已更新，请刷新后再发送")
        receiver = await check_access(app, session, job)
        if edited_text is not None:
            if not edited_text.strip() or len(edited_text) > 8000:
                raise TranscriptionError("invalid_request", "发送文字长度应为 1 到 8000 字符", 422)
            job.edited_text = edited_text.strip()
        body = job.edited_text if job.edited_text is not None else job.text
        input_text = job.payload.get("text", "").strip()
        if job.payload.get("quoted_voice"):
            # The recognition belongs to the quote, not to the current utterance.
            text = input_text
        else:
            text = input_text if body == input_text else "\n".join(x for x in (input_text, body) if x)
        if len(text) > 8000:
            raise TranscriptionError("too_long", "消息文字超过 8000 字符", 422)
        if job.source_message_id is None:
            msg = await ConversationService(session, actor_id=job.actor_id).add_message(
                job.window_id, role="user", text="", sender_subject_id=job.subject_id, handled_as="pending_asr")
            job.source_message_id = msg.message_id
        source = await session.get(Message, job.source_message_id, populate_existing=True, with_for_update=True)
        if (
            source is None or source.window_id != job.window_id or source.retracted_at is not None
            or source.recalled_at is not None or source.memory_hidden_at is not None
        ):
            raise TranscriptionError("cancelled", "原消息已删除或撤回")
        if not job.payload.get("envelope"):
            if source.role != "user" or source.sender_subject_id != job.subject_id:
                raise TranscriptionError("forbidden", "原消息的发件人不匹配", 403)
            if source.turn_id is not None:
                # 旧任务可能已被采用，仅缺提交确认。即使后面已有新消息也不能改写原文。
                prior = await session.get(Turn, source.turn_id)
                if prior is None or prior.window_id != job.window_id or prior.client_turn_id != f"asr:{job_id}":
                    raise TranscriptionError("cancelled", "原消息已由其他轮次处理")
                job.submission = "committed"
                job.submitted_at = datetime.now(UTC)
                return
            if source.handled_as != "pending_asr":
                raise TranscriptionError("cancelled", "原消息已处理")
        later = await session.scalar(select(Message.id).where(
            Message.window_id == job.window_id, Message.sequence > source.sequence).limit(1))
        if later or (job.payload.get("envelope") and not receiver):
            source.text = text
        if later:
            source.handled_as = "ignored"
            source.handled_reason = "语音识别稍后完成，已附回原消息"
            source.attention_state = "unseen"
            job.submission = "committed"
            job.submitted_at = datetime.now(UTC)
            return
        job.submission = "dispatching"
        job.lease_until = datetime.now(UTC) + timedelta(seconds=450)
        payload = dict(job.payload)
        source_id, subject_id, window_id = source.id, job.subject_id, job.window_id
        result_revision = job.revision
    # Do not publish the transcript to the original message while its receiving
    # account is still being checked. No platform request holds a database lock.
    try:
        checked = await _source_for_io(app, payload, receiver) if receiver else None
        async with session_scope() as session:
            job = await session.get(AsrJob, job_id, populate_existing=True)
            if job is None or not _can_submit(job) or job.submission != "dispatching":
                return
            if await check_access(app, session, job) != receiver:
                raise TranscriptionError("unavailable", "接收语音的账号已更换")
            if checked:
                source = await session.get(Message, source_id)
                if source is None or source.window_id != window_id or source.retracted_at is not None:
                    raise TranscriptionError("cancelled", "原消息已删除或撤回")
                source.text = text
    except TranscriptionError as exc:
        await _suppress_submission(job_id, exc)
        raise
    # Reuse normal dialogue entry points after committing the source message.
    if payload.get("envelope"):
        from ling.contracts.v1 import InputPart, InteractionEnvelope, Modality
        from ling.kernel.inbound_intake import process_inbound_payload
        original = InteractionEnvelope.model_validate(payload["envelope"])
        env = original.model_copy(update={
            "parts": [InputPart(modality=Modality.text, text=text)],
            "display_text": None,
        })
        connector, trusted_key = _source_connector(app, payload, receiver)
        if checked and connector is not checked[0]:
            raise TranscriptionError("unavailable", "语音来源实例已切换")
        outcome = await process_inbound_payload(
            app,
            connector,
            {},
            trusted_instance_key=trusted_key,
            _asr_resume=(env, source_id, window_id),
        )
        if not outcome.get("accepted"):
            raise TranscriptionError("dispatch_failed", "转写结果暂时无法进入原会话，请稍后重试", 503)
    else:
        settings = app.state.settings
        try:
            async with session_scope() as session:
                receipt = await chat_input.receive_input(
                    app.state.chat_runtime(settings, app.state.router), window_id=window_id,
                    source=chat_input.TranscribedInput(
                        subject_id=subject_id, job_id=job_id, message_id=source_id,
                        text=text, revision=result_revision,
                    ),
                    conversation=ConversationService(session, actor_id=settings.actor_id),
                    config=ConfigService(session, app.state.secret_box, test_mode_default=settings.test_mode,
                                         log_denials_default=settings.log_access_denials),
                )
        except TranscriptionError as exc:
            await _suppress_submission(job_id, exc)
            raise
        # 已接收和已生成分开。作业提交状态随原消息一起落库，等待期间不占用会话。
        await receipt.wait_finished()
        return
    async with session_scope() as session:
        job = await session.get(AsrJob, job_id)
        if job is None:
            return
        if job.submission == "dispatching":
            job.submission = "committed"
            job.submitted_at = datetime.now(UTC)


def _can_submit(job: AsrJob) -> bool:
    if job.state == "succeeded":
        return True
    has_input_text = bool(job.payload.get("text", "").strip())
    return has_input_text and job.state in _TEXT_FALLBACK_STATES


async def _suppress_submission(job_id: str, exc: TranscriptionError) -> None:
    async with session_scope() as session:
        job = await session.get(AsrJob, job_id, populate_existing=True, with_for_update=True)
        if job is not None and job.submission not in {"committed", "suppressed"}:
            job.submission = "suppressed"
            job.error_code = exc.code
            job.error_message = str(exc)[:300]
            if exc.code in _ACCESS_DENIED_CODES:
                await cancel_job(session, job)
            else:
                job.text = ""
                job.edited_text = None
                job.result = {}


async def worker_loop(app) -> None:
    while True:
        try:
            # Recover durable recognition results whose conversation submission was interrupted.
            async with session_scope() as session:
                pending = (await session.scalars(select(AsrJob.id).where(
                    or_(AsrJob.state == "succeeded", and_(
                        AsrJob.state.in_(_TEXT_FALLBACK_STATES),
                        func.trim(AsrJob.payload["text"].as_string()) != "",
                    )),
                    AsrJob.mode == "send", AsrJob.submission.in_(["pending", "dispatching"]),
                ).order_by(AsrJob.created_at).limit(10))).all()
            for job_id in pending:
                try:
                    await submit_job(app, job_id, automatic=True)
                except TranscriptionError as exc:
                    await _suppress_submission(job_id, exc)
            if not await process_job(app):
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("语音任务轮询失败")
            await asyncio.sleep(2)


async def stop_worker(task: asyncio.Task) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
