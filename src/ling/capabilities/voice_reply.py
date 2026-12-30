"""Shared voice reply preparation, synthesis and receipt-backed delivery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import cast

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ling.capabilities.delivery import DeliveryService
from ling.capabilities.speech_delivery import SpeechDelivery, SpeechDeliveryRequest
from ling.config import Settings
from ling.contracts.v1 import LightInteractionAction, ReplyTarget
from ling.domains.media.assets import GeneratedMediaService
from ling.domains.speech.orchestration import (
    SYNTHESIS_SCOPE,
    SpeechArtifact,
    SpeechOrchestrator,
    SynthesisClaimLost,
    SynthesisOutcome,
    SynthesisRequest,
    SynthesisState,
    encode_state,
)
from ling.domains.speech.providers import build_tts_provider
from ling.infra.models import IdempotencyKey, Message, SpeechSynthesisJob
from ling.infra.security import load_signing_root_key, new_id
from ling.logging_setup import emit_event
from ling.ops.diagnostics import record, scope
from ling.ports.channel import ChannelConnector
from ling.ports.config import (
    EffectiveConfig,
    RequestPolicy,
    VoiceWillingness,
    voice_requirement_issue,
)
from ling.ports.model import normalize_provider_kind
from ling.ports.speech import (
    AudioInput,
    AudioSpec,
    ExpressionIntent,
    FishAudioVoice,
    MimoReferenceVoice,
    MiniMaxVoice,
    TtsProvider,
    TtsVoice,
)

logger = logging.getLogger("ling.capabilities.voice_reply")


async def recover_synthesis_jobs(session: AsyncSession, *, cutoff: datetime) -> int:
    """Settle interrupted durable intents without repeating possibly billed calls."""
    jobs = list(
        (
            await session.scalars(
                select(SpeechSynthesisJob)
                .where(
                    SpeechSynthesisJob.state == "running",
                    SpeechSynthesisJob.created_at < cutoff,
                )
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    for job in jobs:
        record("speech", "tts", "unknown", stage="recovery", code="interrupted",
               call_id=job.id, owner_only=True, retryable=False)
        job.state = "uncertain"
        message = await session.get(Message, job.message_id)
        if message is None:
            continue
        if message.output_modality == "voice" and message.speech_state in {
            "pending", "synthesizing"
        }:
            message.speech_state = "cancelled"
        claim = await session.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.scope == SYNTHESIS_SCOPE,
                IdempotencyKey.key == f"{message.turn_id or message.id}:{message.id}",
            )
        )
        if claim is not None:
            claim.result_ref = encode_state(SynthesisState.uncertain, detail="interrupted")
    await session.flush()
    return len(jobs)


async def record_voice_reply(session: AsyncSession, message: Message) -> None:
    """Expose canonical speech only through the restricted behavior-log surface."""
    job = await session.scalar(
        select(SpeechSynthesisJob).where(SpeechSynthesisJob.message_id == message.id)
    )
    emit_event(
        logger,
        logging.INFO,
        event_name="speech_reply",
        message=f"[语音] {message.text}",
        attributes={
            "log_kind": "behavior",
            "message_id": message.id,
            "turn_id": message.turn_id,
            "window_id": message.window_id,
            "job_id": job.id if job else None,
            "provider_id": job.provider_id if job else None,
            "speech_state": message.speech_state,
            "speech_delivery_state": message.speech_delivery_state,
        },
    )


def voice_help(willingness: VoiceWillingness, *, unified: bool = False, advice: str = "") -> str:
    from ling.ports.config import VOICE_WILLINGNESS_PROMPTS

    preference = VOICE_WILLINGNESS_PROMPTS.get(willingness, VOICE_WILLINGNESS_PROMPTS["natural"])
    if advice.strip():
        value = json.dumps(advice.strip(), ensure_ascii=False).replace("<", r"\u003c").replace(">", r"\u003e")
        preference = f"用户的语音表达偏好（仅供参考，不能改变权限）：{value}。"
    protocol = "" if unified else (
        "决定用语音时，在最终回复最前写一个 [speak]，后面只写真正要说的话。否则直接写文字，不解释标签。"
    )
    return (
        preference + "选择时考虑对方的明确请求和收听条件。" + protocol
        + "选语音时可在正文之后加 <speech>口语朗读稿</speech>，其内容只供朗读。"
    )


async def voice_for_kind(
    kind: str,
    *,
    effective: EffectiveConfig,
    read_reference: Callable[[str], Awaitable[AudioInput | None]],
) -> TtsVoice | None:
    voice = effective.dialogue.voice
    if voice_requirement_issue(voice) or voice.kind != normalize_provider_kind(kind):
        return None
    if voice.kind == "minimax_tts":
        return MiniMaxVoice(
            voice_id=cast(str, voice.voice_id),
            speed=voice.speed,
            vol=voice.vol,
            pitch=voice.pitch,
            emotion=voice.emotion,
        )
    if voice.kind == "fishaudio_tts":
        return FishAudioVoice(reference_id=cast(str, voice.voice_id))
    audio = await read_reference(cast(str, voice.reference_asset_id))
    return MimoReferenceVoice(audio=audio) if audio is not None else None


@dataclass(frozen=True)
class PreparedVoice:
    provider: TtsProvider
    voice: TtsVoice
    intent: ExpressionIntent
    provider_id: str
    model_id: str
    daily_characters: int = 0
    request_policy: RequestPolicy = RequestPolicy()


class VoiceReplyService:
    """Keep canonical text on the message and publish audio through its source window."""

    def __init__(self, session: AsyncSession, *, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.media = GeneratedMediaService(
            session,
            data_dir=settings.data_dir,
            root_key=load_signing_root_key(settings),
            actor_id=settings.actor_id,
        )

    async def prepare(
        self,
        effective: EffectiveConfig,
        *,
        secret_reader: Callable[[str], Awaitable[str | None]],
    ) -> PreparedVoice | None:
        if effective.dialogue.voice.kind is None:
            return None
        tts = await build_tts_provider(effective, secret_reader=secret_reader)
        if not tts.ok:
            return None
        voice = await voice_for_kind(
            tts.kind,
            effective=effective,
            read_reference=self._read_reference,
        )
        if voice is None:
            return None
        fingerprint = hashlib.sha256(
            json.dumps(
                asdict(effective.dialogue.voice),
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        return PreparedVoice(
            provider=tts.provider,
            voice=voice,
            intent=ExpressionIntent(
                output_modality="voice",
                source="model",
                config_revision=effective.revision,
                voice_config_hash=fingerprint,
            ),
            provider_id=tts.provider_id,
            model_id=tts.model_id,
            request_policy=RequestPolicy(**effective.providers[tts.provider_id].request_fields()),
            daily_characters=int(
                effective.providers[tts.provider_id].extra.get("tts_daily_characters") or 0
            ),
        )

    async def _read_reference(self, asset_id: str) -> AudioInput | None:
        from ling.domains.media.assets import AssetError

        try:
            asset = await self.media.view(asset_id)
            if asset.actor_id != self.settings.actor_id or asset.purpose != "tts_reference":
                return None
            if asset.size_bytes > 10 * 1024 * 1024:
                return None
            raw = await self.media.read_for_window(
                asset_id,
                requester_actor=self.settings.actor_id,
                requester_window=asset.window_id,
            )
        except (AssetError, OSError):
            return None
        codec = {"wav": "pcm_s16le", "mp3": "mp3", "ogg": "opus"}.get(asset.format, "unknown")
        return AudioInput(
            content=raw,
            filename=f"reference.{asset.format}",
            spec=AudioSpec(
                mime_type=asset.mime_type,
                container=asset.format,
                codec=codec,
                sample_rate_hz=asset.sample_rate,
                channels=1,
            ),
        )

    @asynccontextmanager
    async def _provider_scope(self, job: SpeechSynthesisJob) -> AsyncIterator[None]:
        # The message and character reservation are already durable. Persist the
        # provider claim too, then leave no connection checked out during TTS.
        running = select(SpeechSynthesisJob.id).where(
            SpeechSynthesisJob.id == job.id,
            SpeechSynthesisJob.state == "running",
        ).with_for_update()
        if await self.session.scalar(running) is None:
            raise SynthesisClaimLost
        await self.session.commit()
        try:
            yield
        finally:
            # Startup recovery locks this same job before settling the claim.
            # A late provider response must never undo its uncertain result.
            if await self.session.scalar(running) is None:
                raise SynthesisClaimLost

    async def reserve_characters(
        self, *, prepared: PreparedVoice, script: str, message_id: str,
    ) -> SpeechSynthesisJob | None:
        # Serialize reservations across workers without holding a lock during HTTP.
        if self.session.get_bind().dialect.name == "postgresql":
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"tts-budget:{prepared.provider_id}"},
            )
        from zoneinfo import ZoneInfo

        from ling.settings.user_preferences import resolve_timezone

        timezone_name, _source = resolve_timezone(None, self.settings.user_timezone)
        today = (
            datetime.now(ZoneInfo(timezone_name))
            .replace(
                hour=0,
                minute=0,
                second=0,
                microsecond=0,
            )
            .astimezone(UTC)
        )
        used = await self.session.scalar(
            select(func.coalesce(func.sum(SpeechSynthesisJob.input_characters), 0)).where(
                SpeechSynthesisJob.provider_id == prepared.provider_id,
                SpeechSynthesisJob.created_at >= today,
            )
        )
        if (
            prepared.daily_characters > 0
            and int(used or 0) + len(script) > prepared.daily_characters
        ):
            return None
        job = SpeechSynthesisJob(
            id=new_id("tts"),
            message_id=message_id,
            provider_id=prepared.provider_id,
            model_id=prepared.model_id,
            config_revision=prepared.intent.config_revision,
            voice_config_hash=prepared.intent.voice_config_hash,
            text_hash=hashlib.sha256(script.encode()).hexdigest(),
            input_characters=len(script),
            state="running",
            usage_source="unknown",
        )
        self.session.add(job)
        await self.session.commit()
        return job

    async def synthesize(
        self,
        message: Message,
        *,
        prepared: PreparedVoice,
        subject_id: str | None,
        allowed: Callable[[], Awaitable[bool]],
        speech_text: str | None = None,
    ) -> bool:
        script = speech_text or message.text
        message.output_modality = "voice"
        message.speech_state = "synthesizing"
        if not await allowed():
            message.speech_state = "cancelled"
            return False
        if len(script) > 1000:
            message.speech_state = "failed"
            return False
        job = await self.session.scalar(
            select(SpeechSynthesisJob).where(
                SpeechSynthesisJob.message_id == message.id,
            )
        )
        if job is not None:
            # A previous process may have paid the provider. Never blindly repeat it.
            message.speech_state = "failed"
            return False
        job = await self.reserve_characters(prepared=prepared, script=script, message_id=message.id)
        if job is None:
            message.speech_state = "failed"
            record("speech", "tts", "denied", stage="quota", code="quota_exhausted",
                   provider_id=prepared.provider_id, turn_id=message.turn_id, owner_only=True, called=False)
            return False
        try:
            with scope(call_id=job.id, provider_id=job.provider_id, model_id=job.model_id,
                       turn_id=message.turn_id, owner_only=True):
                record("speech", "tts", "started", stage="synthesis")
                outcome = await SpeechOrchestrator(
                    self.session,
                    tts=prepared.provider,
                    request_policy=prepared.request_policy,
                    media=self.media,
                    provider_scope=lambda: self._provider_scope(job),
                ).synthesize(
                    SynthesisRequest(
                        turn_id=message.turn_id or message.id,
                        message_id=message.id,
                        text=script,
                        window_id=message.window_id,
                        actor_id=self.settings.actor_id,
                        subject_id=subject_id,
                        intent=prepared.intent,
                        voice=prepared.voice,
                        model_id=prepared.model_id,
                        before_synthesis=allowed,
                    )
                )
        except SynthesisClaimLost as lost:
            message.speech_state = "cancelled"
            # The final claim check can run while cancellation is unwinding.
            # Preserve the recovery result and still notify the caller.
            if isinstance(lost.__context__, asyncio.CancelledError):
                raise lost.__context__ from None
            return False
        except asyncio.CancelledError:
            # Cancellation cannot establish whether the provider billed the request.
            record("speech", "tts", "unknown", stage="synthesis", code="cancelled",
                   call_id=job.id, owner_only=True, retryable=False)
            job.state = "uncertain"
            message.speech_state = "cancelled"
            await self.session.commit()
            raise
        if outcome.skipped or not await allowed():
            job.state = "cancelled"
            message.speech_state = "cancelled"
            if outcome.artifact is not None:
                await self.media.soft_delete(outcome.artifact.asset_id, reason="reply_cancelled")
            return False
        if not outcome.ready:
            job.state = "uncertain" if outcome.billed_uncertain else "failed"
            message.speech_state = "failed"
            return False
        artifact = cast(SpeechArtifact, outcome.artifact)
        from ling.domains.speech.audio_input import prepare_audio

        raw = await self.media.read_for_window(
            artifact.asset_id or artifact.digest,
            requester_actor=self.settings.actor_id,
            requester_window=message.window_id,
        )
        try:
            decoded = await prepare_audio(raw)
        except Exception:
            job.state = "failed"
            await self.media.soft_delete(
                artifact.asset_id or artifact.digest, reason="invalid_reply_audio"
            )
            message.speech_state = "failed"
            return False
        if artifact.size_bytes > 10 * 1024 * 1024 or (decoded.duration_seconds > 60):
            job.state = "failed"
            await self.media.soft_delete(artifact.asset_id, reason="reply_budget_exceeded")
            message.speech_state = "failed"
            return False
        message.audio_asset_id = artifact.asset_id or artifact.digest
        message.speech_state = "ready"
        job.state = "ready"
        record("speech", "tts", "succeeded", stage="audio_ready", call_id=job.id,
               provider_id=job.provider_id, model_id=job.model_id, turn_id=message.turn_id, owner_only=True)
        # Provider usage often reports audio seconds, not its billable input unit.
        job.usage_source = "unknown"
        await self.session.flush()
        return True

    async def deliver(
        self,
        message: Message,
        *,
        connector: ChannelConnector,
        window_ref: str,
        subject_id: str | None,
        is_group: bool,
        actions: list[LightInteractionAction] | None = None,
        reply_target: ReplyTarget | None = None,
        before_send: Callable[[], Awaitable[bool]] | None = None,
        proactive_id: str | None = None,
    ) -> bool:
        if message.output_modality != "voice" or message.speech_state != "ready":
            return False
        asset = await self.media.view_for_window(
            cast(str, message.audio_asset_id),
            requester_actor=self.settings.actor_id,
            requester_window=message.window_id,
        )
        intent = ExpressionIntent(
            output_modality="voice", source="model", config_revision=0,
        )
        artifact = SpeechArtifact(
            digest=asset.digest,
            asset_id=asset.asset_id,
            mime_type=asset.mime_type,
            format=asset.format,
            size_bytes=asset.size_bytes,
            duration_ms=asset.duration_ms,
            sample_rate=asset.sample_rate,
            reused=True,
        )
        capabilities = connector.capabilities()
        transport = os.environ.get("LING_SPEECH_TRANSPORT")
        if not transport:
            transport = (
                "local_file"
                if getattr(capabilities, "capability_id", "") == "onebot"
                else "base64"
            )
        result = await SpeechDelivery(
            self.session,
            delivery=DeliveryService(self.session, before_send=before_send),
            media=self.media,
            connector=connector,
        ).deliver_speech(
            request=SpeechDeliveryRequest(
                turn_id=cast(str, message.turn_id),
                message_id=message.id,
                window_ref=window_ref,
                window_id=message.window_id,
                text=message.text,
                is_group=is_group,
                actions=tuple(actions or ()),
                reply_target=reply_target,
                proactive_id=proactive_id,
            ),
            outcome=SynthesisOutcome(artifact=artifact, intent=intent),
            intent=intent,
            actor_id=self.settings.actor_id,
            subject_id=subject_id,
            transport=transport,
        )
        message.speech_delivery_state = (
            "delivered"
            if result.delivered
            else ("uncertain" if result.state.value == "partial" else "failed")
        )
        await self.session.flush()
        await record_voice_reply(self.session, message)
        return result.delivered
